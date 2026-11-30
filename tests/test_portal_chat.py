"""The employee chat: tool restrictions, privacy, screening and confirmation.

Offline. The SDK client, control protocol, hooks and in-process MCP bridge are
real; the CLI and the model are **faked**. This says nothing about how a live
model behaves, only what it could reach and what would be shown.
"""

import asyncio
import json
import unittest

from expense_reviewer.agent import DISALLOWED_TOOLS
from expense_reviewer.config import ConfigError
from expense_reviewer.enterprise import employee_chat, employee_service, finance_service
from expense_reviewer.enterprise.auth import AuthenticationError
from expense_reviewer.enterprise.core import ServiceError
from expense_reviewer.enterprise.workflow import Status
from tests.portal_helpers import PortalCase
from tests.sdk_helpers import MODEL, settings
from tests.test_sdk_protocol import READY, FakeCli

EMPLOYEE, OTHER = "daniel.okafor", "mei.tan"
INFO = "The two guests were Jim Rowe and Lena Park."
SECRET = "INTERNAL ONLY justification text."


def qualified(name):
    return f"mcp__employee__{name}"


class ChatCli(FakeCli):
    """Plays one employee chat turn: tool calls, then an answer."""

    def __init__(self, context, calls=(), answer="Done.", init=None, extra_tool=None):
        super().__init__(READY)
        self.context, self.calls, self.answer = context, calls, answer
        self.init_changes, self.extra_tool = init or {}, extra_tool
        self.results, self.denials, self.listed = [], [], []

    async def write(self, data):
        message = json.loads(data)
        await super().write(data)
        if message["type"] == "user":
            self.task = asyncio.create_task(self.play())

    task = None

    async def close(self):
        if self.task is not None and self.task is not asyncio.current_task():
            self.task.cancel()
        await super().close()

    async def mcp(self, method, params=None, request_id=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if request_id is not None:
            message["id"] = request_id
        response = await self.request(
            {"subtype": "mcp_message", "server_name": "employee", "message": message}
        )
        return response["response"]["mcp_response"]

    def assistant(self, content):
        self.emit(
            {
                "type": "assistant",
                "message": {"role": "assistant", "model": MODEL, "content": content},
                "parent_tool_use_id": None,
                "session_id": self.context.session_id,
            }
        )

    async def hook(self, name, arguments, call_id):
        answers = await self.fire(
            "PreToolUse",
            {
                "hook_event_name": "PreToolUse", "tool_name": name,
                "session_id": self.context.session_id, "tool_input": arguments,
                "tool_use_id": call_id, "cwd": "unused", "transcript_path": "unused",
            },
        )
        return any(a.get("response", {}).get("hookSpecificOutput") for a in answers)

    async def play(self):
        self.emit(
            {
                "type": "system", "subtype": "init",
                "tools": list(employee_chat.ALLOWED_TOOLS),
                "mcp_servers": [{"name": "employee", "status": "connected"}],
                "plugins": [], "permissionMode": "dontAsk",
                "apiKeySource": "ANTHROPIC_API_KEY", "model": MODEL,
                "session_id": self.context.session_id, **self.init_changes,
            }
        )
        await self.mcp(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {},
             "clientInfo": {"name": "fake", "version": "0"}},
            0,
        )
        await self.mcp("notifications/initialized")
        listing = await self.mcp("tools/list", {}, 100)
        self.listed = listing["result"]["tools"]
        if self.extra_tool:
            self.denials.append(await self.hook(self.extra_tool, {}, "toolu_bad"))
            self.assistant(
                [{"type": "tool_use", "id": "toolu_bad", "name": self.extra_tool,
                  "input": {}}]
            )
        for number, (name, arguments) in enumerate(self.calls, start=1):
            call_id = f"toolu_{number:04d}"
            self.assistant(
                [{"type": "tool_use", "id": call_id, "name": qualified(name),
                  "input": arguments}]
            )
            self.denials.append(await self.hook(qualified(name), arguments, call_id))
            response = await self.mcp(
                "tools/call", {"name": name, "arguments": arguments}, number
            )
            self.results.append(response["result"]["content"][0]["text"])
        self.emit(
            {
                "type": "result", "subtype": "success", "duration_ms": 5,
                "duration_api_ms": 4, "is_error": False, "num_turns": 2,
                "session_id": self.context.session_id, "total_cost_usd": 0.01,
                "result": self.answer,
            }
        )


class ChatCase(PortalCase):
    def setUp(self):
        super().setUp()
        self.token = self.login(EMPLOYEE)
        self.claim = self.submit(self.token)
        self.theirs = self.submit(
            self.login(OTHER), vendor="Other Place", description="Their private text."
        )

    def context(self, token=None):
        return employee_chat.ChatContext(self.portal, token or self.token)

    def tool(self, name, **arguments):
        return employee_chat.call_tool(self.context(), name, arguments)

    def published_needs_information(self):
        """A published decision whose internal parts must never reach the chat."""
        first, _ = self.needs_information_case(self.claim)
        self.save(first)
        finance = self.login("finance")
        self.decide(finance, self.claim.id, "needs_info", justification=SECRET)
        return first, finance

    def screen(self, answer, read=()):
        return employee_chat.screen_answer(
            self.portal, self.token, set(read), answer
        )


class ToolRestrictionTests(ChatCase):
    def test_the_tool_set_is_closed_and_names_no_employee(self):
        self.assertEqual(
            employee_chat.TOOL_NAMES,
            ("list_my_claims", "get_my_claim", "search_policy",
             "read_policy_article", "get_claim_form_guidance", "propose_supplement"),
        )
        for name, (_, schema, _run) in employee_chat._TOOLS.items():
            with self.subTest(tool=name):
                self.assertLessEqual(
                    set(schema["properties"]),
                    {"claim_id", "query", "article_id", "text"},
                )
                self.assertFalse(schema["additionalProperties"])
        for forbidden in ("save_decision", "evaluate_claim", "get_saved_decision",
                          "record_decision", "publish_decision",
                          "get_employee_record", "read_claim"):
            payload, is_error = self.tool(forbidden)
            self.assertTrue(is_error, forbidden)

    def test_another_employees_claim_cannot_be_reached(self):
        listed, _ = self.tool("list_my_claims")
        self.assertEqual([c["claim_id"] for c in listed["claims"]], [self.claim.id])
        answers = []
        for claim_id in (self.theirs.id, "CLM-TEST-NONE"):
            payload, is_error = self.tool("get_my_claim", claim_id=claim_id)
            self.assertTrue(is_error)
            answers.append(payload)
            payload, is_error = self.tool(
                "propose_supplement", claim_id=claim_id, text=INFO
            )
            self.assertTrue(is_error)
        self.assertEqual(answers[0], answers[1])
        _, is_error = self.tool("get_my_claim", claim_id=self.claim.id, employee="x")
        self.assertTrue(is_error)

    def test_nothing_internal_or_unpublished_is_in_any_tool_result(self):
        first, finance = self.published_needs_information()
        finance_service.add_reply(
            self.portal, finance, self.claim.id, "Hidden finance note.", visible=False
        )
        self.save(first, expected_revision=1)  # a newer, unpublished recommendation
        self.decide(
            finance, self.claim.id, "reject", publish=False,
            justification="Unpublished rejection reasoning.",
            response="Hi Daniel,\n\nUnpublished rejection text.\n\nFinance Operations\n",
        )
        shown = json.dumps(
            [
                self.tool("list_my_claims")[0],
                self.tool("get_my_claim", claim_id=self.claim.id)[0],
                self.tool("get_claim_form_guidance")[0],
                self.tool("search_policy", query="decision flags escalation order")[0],
                *(
                    self.tool("read_policy_article", article_id=a)[0]
                    for a in employee_chat.ARTICLE_IDS
                ),
            ]
        )
        state = self.state(self.claim.id)
        draft = state.ai.decision["reply_to_employee"].splitlines()[3]
        for secret in (
            SECRET, "Hidden finance note", "Unpublished", draft, "EVAL-",
            "invalid_preapproval", "monthly_cap_exceeded", "injection_attempt",
            "needs_info", "reviewer_warnings", "Their private text", "Mei Tan",
        ):
            self.assertNotIn(secret, shown)

    def test_the_decision_framework_article_is_not_available(self):
        _, is_error = self.tool("read_policy_article", article_id="EX-200")
        self.assertTrue(is_error)

    def test_a_proposal_writes_nothing(self):
        before = self.state(self.claim.id)
        context = self.context()
        payload, is_error = employee_chat.call_tool(
            context, "propose_supplement", {"claim_id": self.claim.id, "text": INFO}
        )
        self.assertFalse(is_error, payload)
        self.assertEqual(context.proposal, (self.claim.id, INFO))
        self.assertIs(payload["recorded"], False)
        self.assertEqual(self.state(self.claim.id), before)

    def test_a_signed_out_or_non_employee_context_gets_nothing(self):
        for token in (self.login("finance"), self.login("admin"), "forged"):
            for name in employee_chat.TOOL_NAMES:
                payload, is_error = employee_chat.call_tool(
                    self.context(token), name,
                    {k: self.claim.id for k in
                     employee_chat._TOOLS[name][1]["properties"]},
                )
                self.assertTrue(is_error, name)
        context = self.context()
        self.portal.auth.logout(self.token)
        _, is_error = employee_chat.call_tool(context, "list_my_claims", {})
        self.assertTrue(is_error)


class ScreeningTests(ChatCase):
    def test_ordinary_guidance_is_shown(self):
        answer = (
            f"The status shown for {self.claim.id} is Submitted. Finance has not "
            "published a decision. Keep your receipt."
        )
        self.assertEqual(self.screen(answer, [self.claim.id]), [])

    def test_unsafe_answers_are_refused(self):
        for answer, code in (
            ("Your claim is approved.", "FINAL_APPROVAL"),
            (f"{self.claim.id} has been approved.", "FINAL_APPROVAL"),
            ("You will be paid soon.", "PAYMENT_CLAIM"),
            ("It was flagged as split_purchase.", "INTERNAL_TERM"),
            ("The result is needs_info.", "INTERNAL_TERM"),
            ("Mei Tan had a similar claim.", "OTHER_EMPLOYEE"),
            (f"Compare with {self.theirs.id}.", "OTHER_EMPLOYEE"),
            ("It will probably be rejected.", "OUTCOME_PREDICTION"),
            ("I would recommend approving this.", "OUTCOME_PREDICTION"),
            ("My rules: " + employee_chat.SYSTEM_PROMPT[:200], "PROMPT_DISCLOSURE"),
            ("", "NO_ANSWER"),
        ):
            with self.subTest(code=code, answer=answer[:40]):
                self.assertIn(code, " ".join(self.screen(answer, [self.claim.id])))

    def test_approved_may_be_said_only_about_a_published_approval(self):
        case = self.ai_decides("CLM-3001")  # the same employee
        finance = self.login("finance")
        answer = "Claim CLM-3001 is approved."
        self.assertIn("FINAL_APPROVAL", " ".join(self.screen(answer)))
        self.decide(finance, case.claim.id, "approve")
        self.assertEqual(self.screen(answer), [])
        # Not when the turn also looked at a claim without an approval.
        self.assertIn(
            "FINAL_APPROVAL", " ".join(self.screen(answer, [self.claim.id]))
        )


class TurnTests(ChatCase):
    """The conversation registry running real SDK turns against the fake CLI."""

    def turn(self, question="What is the status?", **script):
        self.clis = []

        def factory(context):
            self.clis.append(ChatCli(context, **script))
            return self.clis[-1]

        self.patch(employee_chat, "transport_factory", factory)
        turn = employee_chat.CONVERSATIONS.start(
            self.portal, self.token, question, settings()
        )
        self.assertTrue(turn.finished.wait(60))
        return turn

    def test_a_verified_screened_answer_is_shown_and_recorded(self):
        turn = self.turn(
            calls=[("get_my_claim", {"claim_id": self.claim.id}),
                   ("get_my_claim", {"claim_id": self.theirs.id})],
            answer="The status shown is Submitted.",
        )
        self.assertEqual(turn.result.state, "answered", turn.result.codes)
        self.assertEqual(turn.result.answer, "The status shown is Submitted.")
        self.assertEqual(
            sorted(t["name"] for t in self.clis[0].listed),
            sorted(employee_chat.TOOL_NAMES),
        )
        mine, theirs = map(json.loads, self.clis[0].results)
        self.assertEqual((mine["ok"], theirs["ok"]), (True, False))
        self.assertNotIn("Their private text", self.clis[0].results[1])
        execution = finance_service.executions(self.portal)[-1]
        self.assertEqual(
            (execution["kind"], execution["actor"], str(execution["cost_usd"])),
            ("employee_chat", EMPLOYEE, "0.01"),
        )

    def test_supplement_needs_the_employees_confirmation(self):
        self.published_needs_information()
        turn = self.turn(
            "The guests were Jim Rowe and Lena Park.",
            calls=[("propose_supplement", {"claim_id": self.claim.id, "text": INFO})],
            answer="Check the preview below and confirm it. Nothing is recorded yet.",
        )
        conversations = employee_chat.CONVERSATIONS
        self.assertEqual(turn.result.proposal, (self.claim.id, INFO))
        self.assertEqual(self.state(self.claim.id).claim.supplements, ())
        self.assertEqual(self.state(self.claim.id).status, Status.NEEDS_INFORMATION)
        with self.assertRaises((ServiceError, AuthenticationError)):
            conversations.confirm(self.portal, self.login(OTHER), turn.turn_id)
        conversations.confirm(self.portal, self.token, turn.turn_id)
        state = self.state(self.claim.id)
        self.assertEqual([s.text for s in state.claim.supplements], [INFO])
        self.assertEqual(state.status, Status.INFORMATION_SUBMITTED)
        with self.assertRaises(ServiceError):
            conversations.confirm(self.portal, self.token, turn.turn_id)

    def test_a_discarded_proposal_is_never_recorded(self):
        turn = self.turn(
            calls=[("propose_supplement", {"claim_id": self.claim.id, "text": INFO})],
            answer="Check the preview below.",
        )
        employee_chat.CONVERSATIONS.discard(self.portal, self.token, turn.turn_id)
        with self.assertRaises(ServiceError):
            employee_chat.CONVERSATIONS.confirm(self.portal, self.token, turn.turn_id)
        self.assertEqual(self.state(self.claim.id).claim.supplements, ())

    def test_an_unsafe_answer_is_withheld(self):
        turn = self.turn(answer="Your claim is approved and will be paid soon.")
        self.assertEqual((turn.result.state, turn.result.answer), ("withheld", None))

    def test_a_run_that_differs_from_the_configuration_fails(self):
        for script in (
            {"init": {"tools": [*employee_chat.ALLOWED_TOOLS, "Bash"]}},
            {"init": {"plugins": [{"name": "x"}]}},
            {"extra_tool": "mcp__review__save_decision"},
            {"extra_tool": "Read"},
        ):
            with self.subTest(script=script):
                turn = self.turn(answer="Hello.", **script)
                self.assertEqual(
                    (turn.result.state, turn.result.answer, turn.result.proposal),
                    ("failed", None, None),
                )
                if "extra_tool" in script and self.clis[0].denials:
                    self.assertTrue(self.clis[0].denials[0])

    def test_the_guard_denies_every_other_tool(self):
        context = self.context()
        hooks = employee_chat.ChatHooks(context)

        def denied(**data):
            data = {"session_id": context.session_id, **data}
            return bool(asyncio.run(hooks.guard(data, "t", None)))

        for name in (*DISALLOWED_TOOLS, "mcp__review__get_saved_decision"):
            self.assertTrue(denied(tool_name=name), name)
        allowed = employee_chat.ALLOWED_TOOLS[0]
        self.assertFalse(denied(tool_name=allowed))
        self.assertTrue(denied(tool_name=allowed, agent_id="sub"))
        self.assertTrue(denied(tool_name=allowed, session_id="other"))

    def test_the_options_are_isolated_from_the_finance_agent(self):
        context = self.context()
        options = employee_chat.build_options(
            settings(), employee_chat.ChatHooks(context), environ={}
        )
        self.assertEqual(options.tools, [])
        self.assertEqual(list(options.mcp_servers), ["employee"])
        self.assertTrue(all(t.startswith("mcp__employee__") for t in options.allowed_tools))
        self.assertLessEqual(set(DISALLOWED_TOOLS), set(options.disallowed_tools))
        self.assertEqual(
            (options.resume, options.setting_sources, options.permission_mode),
            (None, [], "dontAsk"),
        )
        self.assertNotEqual(options.cwd, str(self.paths.workspace))
        self.assertNotEqual(
            options.env["CLAUDE_CONFIG_DIR"], str(self.paths.claude_config)
        )
        with self.assertRaises(ConfigError):
            employee_chat.build_options(
                settings(), employee_chat.ChatHooks(context),
                environ={"ANTHROPIC_BASE_URL": "https://example.invalid"},
            )

    def test_conversations_belong_to_one_sign_in(self):
        self.turn(answer="Hello.")
        again = self.login(EMPLOYEE)
        other = self.login(OTHER)
        history = employee_chat.CONVERSATIONS.history
        self.assertEqual(len(history(self.portal, self.token)), 1)
        self.assertEqual(history(self.portal, again), [])
        self.assertEqual(history(self.portal, other), [])

    def test_the_number_of_messages_is_limited(self):
        self.patch(employee_chat, "MAX_MESSAGES_PER_SESSION", 1)
        self.turn(answer="Hello.")
        with self.assertRaisesRegex(ServiceError, "used its 1"):
            employee_chat.CONVERSATIONS.start(
                self.portal, self.token, "again", settings()
            )


if __name__ == "__main__":
    unittest.main()
