"""A scripted **fake** Claude CLI for the review loop. No process, no request.

``run_review`` and the SDK's client, control protocol, hook dispatch, in-process
MCP bridge and message parser are real. A test script plays the CLI and the
model: which calls happen, in which order, and how the run ends. The ``inbox``
result is built from the server's own payload function without starting it
(``test_sdk_protocol.py`` starts the real one).

Nothing here shows how the real CLI or a model behaves. In particular, the
transcripts it can write are **synthetic**: their shape is this project's
assumption about the CLI's files, so tests that resume from them show the
application's handling of a session, not a live SDK resume.
"""

import asyncio
import itertools
import json
import uuid
from unittest import mock

from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from expense_reviewer.hooks import ALLOWED_TOOLS
from expense_reviewer.inbox_server import claim_payload
from expense_reviewer.review_context import INBOX_READ_TOOL, review_tool
from expense_reviewer.sessions import transcript_path
from tests.gate_helpers import proposal_for
from tests.sdk_helpers import MODEL
from tests.test_sdk_protocol import READY, FakeCli

_END_OF_STREAM = None
USAGE = {"input_tokens": 1200, "output_tokens": 340, "cache_read_input_tokens": 0}


def forbid_real_cli(test):
    """Fail the test, rather than start the bundled CLI, if anything tries to."""
    patcher = mock.patch.object(
        SubprocessCLITransport,
        "connect",
        side_effect=AssertionError("a test tried to start the real CLI"),
    )
    patcher.start()
    test.addCleanup(patcher.stop)


def transcript_entries(session_id, prompt, answer):
    """One synthetic exchange: the user's prompt and a final answer."""
    return [
        {
            "type": role,
            "uuid": str(uuid.uuid4()),
            "sessionId": session_id,
            "message": {"role": role, "content": content},
        }
        for role, content in (
            ("user", prompt),
            ("assistant", [{"type": "text", "text": answer}]),
        )
    ]


def read_transcript(paths, session_id):
    text = transcript_path(paths, session_id).read_text("utf-8")
    return [json.loads(line) for line in text.splitlines()]


def write_transcript(paths, session_id, entries):
    """Write ``entries`` as that session's file, chained like a conversation."""
    parent, lines = None, []
    for entry in entries:
        entry = {**entry, "sessionId": session_id, "parentUuid": parent}
        parent = entry["uuid"]
        lines.append(json.dumps(entry))
    path = transcript_path(paths, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", "utf-8", newline="\n")


class ScriptedCli(FakeCli):
    """Runs ``script(driver)`` when the SDK sends the prompt."""

    def __init__(
        self,
        context,
        case,
        script,
        *,
        initialize_response=READY,
        answer_interrupt=True,
        result_on_interrupt=None,
        persist=None,
    ):
        """``persist`` makes the fake keep a synthetic transcript when it sends a
        result: ``{"parent": id}`` copies that session's history into this one, as
        a forked resume would; ``{"parent": None}`` starts an empty history."""
        super().__init__(initialize_response)
        self.persist = persist
        self.driver = Driver(context, case, self)
        self.script = script
        self.answer_interrupt = answer_interrupt
        self.result_on_interrupt = result_on_interrupt
        self.interrupts = 0
        self.script_error = None
        self._task = None

    def save_transcript(self, answer):
        if self.persist is None:
            return
        context, parent = self.driver.context, self.persist["parent"]
        history = [] if parent is None else read_transcript(context.paths, parent)
        prompt = self.prompts[0]["message"]["content"]
        exchange = transcript_entries(context.session_id, prompt, answer)
        write_transcript(context.paths, context.session_id, history + exchange)

    @property
    def closed(self):
        return self._closed

    async def write(self, data):
        message = json.loads(data)
        request = message.get("request", {})
        if message["type"] == "control_request" and request.get("subtype") == "interrupt":
            self.interrupts += 1
            if self.answer_interrupt:
                self.emit(
                    {
                        "type": "control_response",
                        "response": {
                            "subtype": "success",
                            "request_id": message["request_id"],
                            "response": {},
                        },
                    }
                )
            if self.result_on_interrupt is not None:
                self.driver.result(**self.result_on_interrupt)
            return
        await super().write(data)
        if message["type"] == "user":
            self._task = asyncio.create_task(self._play())

    async def _play(self):
        try:
            await self.script(self.driver)
        except Exception as error:  # surfaced by the test, not swallowed
            self.script_error = error
            self.end_stream()

    def end_stream(self):
        """The CLI's output ends."""
        self._outgoing.put_nowait(self._end_marker())

    @staticmethod
    def _end_marker():
        from tests import test_sdk_protocol

        return test_sdk_protocol._END

    async def close(self):
        if self._task is not None and self._task is not asyncio.current_task():
            self._task.cancel()
        await super().close()


class Driver:
    """What a script uses to play the CLI and the model."""

    def __init__(self, context, case, cli):
        self.context, self.case, self.cli = context, case, cli
        self._numbers = itertools.count(1)
        self.inbox = None  # an MCP session with the real server, if a test has one

    @property
    def claim(self):
        return {"claim_id": self.context.claim_id}

    # --- Messages -------------------------------------------------------------

    def init_data(self, **changes):
        data = {
            "tools": list(ALLOWED_TOOLS),
            "mcp_servers": [
                {"name": "inbox", "status": "connected"},
                {"name": "review", "status": "connected"},
            ],
            "plugins": [],
            "permissionMode": "dontAsk",
            "apiKeySource": "ANTHROPIC_API_KEY",
            "model": MODEL,
            "session_id": self.context.session_id,
            "cwd": str(self.context.paths.workspace.resolve()),
        }
        data.update(changes)
        return data

    async def init(self, **changes):
        self.cli.emit({"type": "system", "subtype": "init", **self.init_data(**changes)})
        await self.cli.mcp(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "fake-cli", "version": "0"},
            },
            0,
        )
        await self.cli.mcp("notifications/initialized")

    def assistant(self, content, **extra):
        self.cli.emit(
            {
                "type": "assistant",
                "message": {"role": "assistant", "model": MODEL, "content": content},
                "parent_tool_use_id": None,
                "session_id": self.context.session_id,
                **extra,
            }
        )

    def tool_result(self, call_id, content, is_error):
        self.cli.emit(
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

    def result(self, **changes):
        message = {
            "type": "result",
            "subtype": "success",
            "duration_ms": 2100,
            "duration_api_ms": 1800,
            "is_error": False,
            "num_turns": 9,
            "session_id": self.context.session_id,
            "total_cost_usd": 0.0123,
            "usage": USAGE,
        }
        message.update(changes)
        self.cli.save_transcript(str(message.get("result", "done")))
        self.cli.emit({k: v for k, v in message.items() if v is not ...})

    # --- Tool calls -----------------------------------------------------------

    def hook_input(self, event, name, arguments, call_id, **extra):
        return {
            "hook_event_name": event,
            "session_id": self.context.session_id,
            "transcript_path": "unused",
            "cwd": str(self.context.paths.workspace),
            "tool_name": name,
            "tool_input": arguments,
            "tool_use_id": call_id,
            **extra,
        }

    async def call(self, name, arguments, *, post_hook=True, streamed_text=None):
        """One tool call. Returns (payload or text, is_error).

        ``post_hook=False`` and ``streamed_text`` make the SDK accounts disagree.
        """
        number = next(self._numbers)
        call_id = f"toolu_{number:04d}"
        self.assistant(
            [{"type": "tool_use", "id": call_id, "name": name, "input": arguments}]
        )
        answers = await self.cli.fire(
            "PreToolUse", self.hook_input("PreToolUse", name, arguments, call_id)
        )
        for answer in answers:
            denial = answer.get("response", {}).get("hookSpecificOutput")
            if denial:
                reason = denial["permissionDecisionReason"]
                self.tool_result(call_id, reason, True)
                return reason, True
        if name == INBOX_READ_TOOL and self.inbox is not None:
            result = await self.inbox.call_tool("read_claim", arguments)
            text, is_error = result.content[0].text, bool(result.is_error)
        elif name == INBOX_READ_TOOL:
            text = json.dumps(claim_payload(self.context.load_claim()))
            is_error = False
        else:
            response = await self.cli.mcp(
                "tools/call",
                {"name": name.rsplit("__", 1)[1], "arguments": arguments},
                number,
            )
            text = response["result"]["content"][0]["text"]
            is_error = bool(response["result"].get("isError"))
        content = [{"type": "text", "text": text}]
        if is_error:
            await self.cli.fire(
                "PostToolUseFailure",
                self.hook_input(
                    "PostToolUseFailure", name, arguments, call_id, error=text
                ),
            )
        elif post_hook:
            await self.cli.fire(
                "PostToolUse",
                self.hook_input(
                    "PostToolUse", name, arguments, call_id, tool_response=content
                ),
            )
        if streamed_text is not None:
            content = [{"type": "text", "text": streamed_text}]
        self.tool_result(call_id, content, is_error)
        try:
            return json.loads(text), is_error
        except ValueError:
            return text, is_error

    async def ok(self, name, arguments, **options):
        payload, is_error = await self.call(name, arguments, **options)
        assert not is_error, payload
        return payload

    # --- A well-behaved model ---------------------------------------------------

    async def gather(self, articles=("EX-200", "EX-201"), **options):
        digest = (await self.ok(INBOX_READ_TOOL, self.claim))["claim_digest"]
        for article_id in articles:
            await self.ok(
                review_tool("read_policy_article"), {"article_id": article_id}, **options
            )
        await self.ok(review_tool("get_employee_record"), self.claim)
        await self.ok(review_tool("find_related_claims"), self.claim)
        return digest

    async def evaluate_and_propose(self, digest):
        evaluation = (
            await self.ok(
                review_tool("evaluate_claim"),
                {**self.claim, "claim_digest": digest, "facts": self.case.facts},
            )
        )["evaluation"]
        for article_id in evaluation["policy_refs"]:
            await self.ok(
                review_tool("read_policy_article"), {"article_id": article_id}
            )
        return proposal_for(
            self.context.claim_id,
            self.context.latest_evaluation.evaluation,
            self.case.reply,
        )

    async def save(self, **options):
        """Gather, evaluate and have the proposal accepted."""
        proposal = await self.evaluate_and_propose(await self.gather())
        return await self.ok(review_tool("save_decision"), proposal, **options)


# --- Ready-made scripts -------------------------------------------------------


async def good_run(driver):
    await driver.init()
    await driver.save()
    driver.result()


def ending_with(**result_changes):
    """Everything goes well up to and including the proposal; then this result."""

    async def script(driver):
        await driver.init()
        await driver.save()
        driver.result(**result_changes)

    return script


async def no_decision(driver):
    await driver.init()
    await driver.gather()
    driver.result()


async def hang_after_proposal(driver):
    await driver.init()
    await driver.save()
    await asyncio.Event().wait()
