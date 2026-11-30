"""Real SDK protocol code against a *fake* CLI. No process of the CLI, no request.

Real here: ``ClaudeSDKClient`` with the options from ``build_options``, its
control protocol, hook registration and dispatch, its in-process MCP bridge, its
message parser, and the ``inbox`` server as a subprocess over stdio.

Faked: everything the CLI would do. ``FakeCli`` decides which calls happen, what
the hook inputs and messages look like, and how a tool result is shaped in them.
So these tests prove the SDK-side wiring, not the CLI's behaviour.
"""

import asyncio
import itertools
import json
import unittest

from claude_agent_sdk import ClaudeSDKClient, CLIConnectionError, Transport

from expense_reviewer.agent import build_options
from expense_reviewer.review_context import INBOX_READ_TOOL, review_tool
from tests.gate_helpers import proposal_for
from tests.mcp_helpers import inbox_session
from tests.sdk_helpers import MODEL, HookTestCase, settings

_END = object()


class FakeCli(Transport):
    def __init__(self, initialize_response):
        self.initialize_response = initialize_response
        self.hooks = None  # as registered by the SDK in its initialize request
        self.prompts = []
        self._outgoing = asyncio.Queue()
        self._waiting = {}
        self._ids = itertools.count(1)
        self._closed = False

    async def connect(self):
        pass

    async def write(self, data):
        message = json.loads(data)
        if message["type"] == "control_response":
            response = message["response"]
            self._waiting.pop(response["request_id"]).set_result(response)
        elif message["type"] == "control_request":
            assert message["request"]["subtype"] == "initialize"
            self.hooks = message["request"]["hooks"]
            self.emit(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": message["request_id"],
                        "response": self.initialize_response,
                    },
                }
            )
        else:
            self.prompts.append(message)

    async def read_messages(self):
        while (message := await self._outgoing.get()) is not _END:
            yield message

    async def close(self):
        if not self._closed:
            self._closed = True
            self._outgoing.put_nowait(_END)

    def is_ready(self):
        return not self._closed

    async def end_input(self):
        pass

    def emit(self, message):
        self._outgoing.put_nowait(message)

    async def request(self, request):
        """Send a control request and wait for the SDK's answer."""
        request_id = f"cli_{next(self._ids)}"
        answer = self._waiting[request_id] = asyncio.get_running_loop().create_future()
        self.emit(
            {"type": "control_request", "request_id": request_id, "request": request}
        )
        return await asyncio.wait_for(answer, 20)

    async def fire(self, event, hook_input):
        """Run every callback the SDK registered for an event, concurrently."""
        callback_ids = [
            callback_id
            for matcher in self.hooks[event]
            for callback_id in matcher["hookCallbackIds"]
        ]
        return await asyncio.gather(
            *(
                self.request(
                    {
                        "subtype": "hook_callback",
                        "callback_id": callback_id,
                        "input": hook_input,
                        "tool_use_id": hook_input["tool_use_id"],
                    }
                )
                for callback_id in callback_ids
            )
        )

    async def mcp(self, method, params=None, request_id=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if request_id is not None:
            message["id"] = request_id
        response = await self.request(
            {"subtype": "mcp_message", "server_name": "review", "message": message}
        )
        return response["response"]["mcp_response"]


READY = {"hook_on_failure_supported": True, "hooks_applied": True}


class ProtocolCase(HookTestCase):
    def setUp(self):
        super().setUp()
        self.start()
        self.options = build_options(settings(), self.hooks, environ={})


class ConnectionTests(ProtocolCase):
    async def test_the_sdk_registers_every_hook_with_block_on_failure(self):
        cli = FakeCli(READY)
        async with ClaudeSDKClient(self.options, transport=cli):
            self.assertEqual(
                {event: len(matchers) for event, matchers in cli.hooks.items()},
                {"PreToolUse": 2, "PostToolUse": 1, "PostToolUseFailure": 1},
            )
            for matchers in cli.hooks.values():
                for matcher in matchers:
                    self.assertEqual(matcher["onFailure"], "block")
                    self.assertIsNone(matcher["matcher"])

    async def test_a_cli_that_would_ignore_block_on_failure_is_refused(self):
        for response in ({}, {**READY, "hooks_applied": False}):
            with self.subTest(response=response):
                client = ClaudeSDKClient(self.options, transport=FakeCli(response))
                with self.assertRaises(CLIConnectionError):
                    await client.connect()

    async def test_a_raising_hook_is_reported_to_the_cli_as_an_error(self):
        """What lets the CLI apply ``on_failure="block"``."""
        self.paths.audit.parent.mkdir(parents=True, exist_ok=True)
        self.paths.audit.write_text("not a folder", "utf-8")
        cli = FakeCli(READY)
        async with ClaudeSDKClient(self.options, transport=cli):
            data = self.hook_input("PreToolUse", INBOX_READ_TOOL, self.claim_args(), "t1")
            answers = await cli.fire("PreToolUse", data)
        self.assertIn("error", [answer["subtype"] for answer in answers])

    async def test_a_denial_reaches_the_cli_in_its_wire_form(self):
        cli = FakeCli(READY)
        async with ClaudeSDKClient(self.options, transport=cli):
            data = self.hook_input("PreToolUse", "Bash", {"command": "x"}, "t1")
            answers = await cli.fire("PreToolUse", data)
        outputs = [answer["response"] for answer in answers]
        self.assertEqual([o for o in outputs if not o], [{}])
        (denial,) = [o for o in outputs if o]
        self.assertEqual(denial["hookSpecificOutput"]["permissionDecision"], "deny")


class RunThroughTheSdkTests(ProtocolCase):
    async def test_a_whole_review_through_the_sdk(self):
        cli = FakeCli(READY)
        received = []
        errlog = open(self.root / "inbox.log", "w+", encoding="utf-8")
        self.addCleanup(errlog.close)

        async def consume(client):
            async for message in client.receive_response():
                received.append(message)
                self.assertEqual(self.monitor.observe(message), [])

        async with inbox_session(self.paths, self.claim_id, errlog) as (inbox, _):
            async with ClaudeSDKClient(self.options, transport=cli) as client:
                consumer = asyncio.create_task(consume(client))
                await client.query("Review the claim.")
                await self.drive(cli, inbox)
                await asyncio.wait_for(consumer, 20)

        report = self.monitor.verify()
        self.assertEqual(report.problems, ())
        self.assertTrue(report.publishable)
        self.assertIs(cli.prompts[0]["client_composed"], True)  # verbatim prompts
        self.assertEqual(received[0].subtype, "init")
        # Verified, and still nothing in the outbox until the host publishes.
        self.assertFalse(self.paths.outbox.exists())
        self.context.publish(report.verification(MODEL))
        deliverable = json.loads(
            (self.paths.outbox / f"{self.claim_id}.json").read_text("utf-8")
        )
        self.assertEqual(deliverable["decision"], "approve")

    async def drive(self, cli, inbox):
        session = self.context.session_id
        cli.emit({"type": "system", "subtype": "init", **self.init_data()})
        await cli.mcp(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "fake-cli", "version": "0"},
            },
            0,
        )
        await cli.mcp("notifications/initialized")
        listed = await cli.mcp("tools/list", request_id=1)
        served = [review_tool(t["name"]) for t in listed["result"]["tools"]]
        served.append(
            "mcp__inbox__" + (await inbox.list_tools()).tools[0].name
        )
        self.assertEqual(sorted(served), sorted(self.options.allowed_tools))
        numbers = itertools.count(2)

        async def call(name, arguments):
            call_id = f"toolu_{next(numbers)}"
            cli.emit(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "model": MODEL,
                        "content": [
                            {"type": "tool_use", "id": call_id, "name": name,
                             "input": arguments}
                        ],
                    },
                    "parent_tool_use_id": None,
                    "session_id": session,
                }
            )
            answers = await cli.fire(
                "PreToolUse",
                self.hook_input("PreToolUse", name, arguments, call_id),
            )
            self.assertEqual([a["response"] for a in answers], [{}, {}])
            if name == INBOX_READ_TOOL:
                result = await inbox.call_tool("read_claim", arguments)
                content = [{"type": "text", "text": result.content[0].text}]
                is_error = bool(result.is_error)
            else:
                response = await cli.mcp(
                    "tools/call",
                    {"name": name.rsplit("__", 1)[1], "arguments": arguments},
                    int(call_id.split("_")[1]),
                )
                content = response["result"]["content"]
                is_error = bool(response["result"].get("isError"))
            self.assertFalse(is_error, content)
            await cli.fire(
                "PostToolUse",
                self.hook_input(
                    "PostToolUse", name, arguments, call_id, tool_response=content
                ),
            )
            cli.emit(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": call_id,
                             "content": content, "is_error": is_error}
                        ],
                    },
                    "parent_tool_use_id": None,
                }
            )
            return json.loads(content[0]["text"])

        claim = self.claim_args()
        digest = (await call(INBOX_READ_TOOL, claim))["claim_digest"]
        article = review_tool("read_policy_article")
        for article_id in ("EX-200", "EX-201"):
            await call(article, {"article_id": article_id})
        await call(review_tool("get_employee_record"), claim)
        await call(review_tool("find_related_claims"), claim)
        evaluation = (
            await call(review_tool("evaluate_claim"), self.evaluate_args(digest))
        )["evaluation"]
        for article_id in evaluation["policy_refs"]:
            await call(article, {"article_id": article_id})
        await call(
            review_tool("save_decision"),
            proposal_for(
                self.claim_id,
                self.context.latest_evaluation.evaluation,
                self.case.reply,
            ),
        )
        cli.emit(
            {
                "type": "result",
                "subtype": "success",
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": False,
                "num_turns": 9,
                "session_id": session,
                "total_cost_usd": 0.01,
            }
        )


if __name__ == "__main__":
    unittest.main()
