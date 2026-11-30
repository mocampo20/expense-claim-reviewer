"""Guard, evidence adapter and audit log, driven by *synthetic* SDK hook events."""

import json
import os
import unittest
from unittest import mock

from expense_reviewer.audit import OTHER, AuditError, AuditLog, sanitize_input
from expense_reviewer.hooks import MAX_TOOL_INPUT_CHARS, parse_tool_result
from expense_reviewer.inbox_server import claim_payload
from expense_reviewer.review_context import (
    INBOX_READ_TOOL,
    MAX_REJECTED_SAVES,
    EvidenceSource,
    review_tool,
)
from tests.gate_helpers import proposal_for
from tests.helpers import RuntimeTestCase
from tests.sdk_helpers import FAKE_KEY, HookTestCase

SAVE = review_tool("save_decision")
ARTICLE = review_tool("read_policy_article")


def blocks(text):
    return [{"type": "text", "text": text}]


class HookCase(HookTestCase):
    def setUp(self):
        super().setUp()
        self.start()

    def reason(self, decision):
        output = decision["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PreToolUse")
        self.assertEqual(output["permissionDecision"], "deny")
        return output["permissionDecisionReason"]

    async def assert_denied(self, code, name, tool_input, call_id=None, **extra):
        _, decision = await self.pre(name, tool_input, call_id, **extra)
        reason = self.reason(decision)
        self.assertTrue(reason.startswith(f"{code}: "), reason)
        denied = [r for r in self.audit_records() if r["event"] == "denied"]
        self.assertEqual(denied[-1]["code"], code)
        return reason

    def payload_text(self):
        return json.dumps(claim_payload(self.context.load_claim()))

    async def read_claim(self, response=None, **extra):
        call_id, decision = await self.pre(INBOX_READ_TOOL, self.claim_args())
        self.assertEqual(decision, {})
        await self.post(
            call_id,
            INBOX_READ_TOOL,
            self.claim_args(),
            blocks(self.payload_text()) if response is None else response,
            **extra,
        )
        return call_id

    def events(self):
        return [record["event"] for record in self.audit_records()]


class GuardTests(HookCase):
    async def test_an_allowed_call_gets_no_decision(self):
        _, decision = await self.pre(INBOX_READ_TOOL, self.claim_args())
        self.assertEqual(decision, {})  # never "allow": SDK permissions still apply
        self.assertEqual(self.events(), ["attempted"])
        self.assertEqual(self.hooks.problems, ())

    async def test_every_other_tool_is_denied(self):
        for name in (
            "Bash", "Read", "Write", "WebFetch", "Task", "ToolSearch", "read_claim",
            "mcp__other__read_claim", "mcp__review__record_claim_update",
            "mcp__inbox__list_claims", "", None,
        ):
            with self.subTest(name=name):
                await self.assert_denied(
                    "TOOL_NOT_ALLOWED", name, {"claim_id": self.claim_id}
                )
        # A denial is the guard working, not a broken run.
        self.assertEqual(self.hooks.problems, ())

    async def test_other_claims_are_denied_without_being_repeated(self):
        for name in (INBOX_READ_TOOL, review_tool("get_employee_record"),
                     review_tool("find_related_claims"),
                     review_tool("evaluate_claim"),
                     review_tool("get_saved_decision")):
            for tool_input in ({"claim_id": "CLM-3002"}, {}, {"claim_id": None}):
                with self.subTest(name=name, tool_input=tool_input):
                    reason = await self.assert_denied(
                        "CLAIM_NOT_AUTHORIZED", name, tool_input
                    )
                    self.assertNotIn("3002", reason)
        self.assertNotIn("CLM-3002", json.dumps(self.audit_records()))

    async def test_calls_from_elsewhere_are_denied(self):
        args = self.claim_args()
        await self.assert_denied("SUBAGENT_CALL", INBOX_READ_TOOL, args, agent_id="a1")
        await self.assert_denied(
            "SESSION_MISMATCH", INBOX_READ_TOOL, args, session_id="other"
        )

    async def test_calls_that_cannot_be_tracked_are_denied(self):
        data = self.hook_input("PreToolUse", INBOX_READ_TOOL, self.claim_args(), "t1")
        for data_id, argument in (("t1", "t2"), ("bad id!", "bad id!"), (None, None)):
            with self.subTest(data_id=data_id, argument=argument):
                decision = await self.hooks.guard(
                    {**data, "tool_use_id": data_id}, argument, {}
                )
                self.assertIn("BAD_TOOL_USE_ID", self.reason(decision))

    async def test_a_reused_id_compromises_the_run(self):
        await self.pre(INBOX_READ_TOOL, self.claim_args(), "same")
        await self.assert_denied(
            "RUN_COMPROMISED", INBOX_READ_TOOL, self.claim_args(), "same"
        )
        self.assertEqual(self.hooks.problems, ("REUSED_TOOL_USE_ID",))
        # From then on nothing runs.
        await self.assert_denied(
            "RUN_COMPROMISED", ARTICLE, {"article_id": "EX-200"}
        )

    async def test_invalid_and_oversized_input_is_denied(self):
        await self.assert_denied("INVALID_INPUT", ARTICLE, ["EX-200"])
        await self.assert_denied(
            "INPUT_TOO_LARGE", ARTICLE, {"article_id": "x" * MAX_TOOL_INPUT_CHARS}
        )
        overhead = len(json.dumps({"article_id": ""}))
        _, decision = await self.pre(
            ARTICLE, {"article_id": "x" * (MAX_TOOL_INPUT_CHARS - overhead)}
        )
        self.assertEqual(decision, {})

    async def test_a_crashing_guard_denies(self):
        await self.assert_denied("GUARD_ERROR", ARTICLE, {"article_id": {1, 2}})
        with mock.patch(
            "expense_reviewer.hooks.check_hard_stops",
            side_effect=RuntimeError(f"secret {FAKE_KEY}"),
        ):
            reason = await self.assert_denied("GUARD_ERROR", SAVE, self.save_input())
        self.assertNotIn(FAKE_KEY, reason)

    def save_input(self, reply=None):
        return proposal_for(self.claim_id, self.case.evaluation, reply or self.case.reply)

    async def test_a_reply_that_breaks_a_hard_stop_is_denied(self):
        _, decision = await self.pre(SAVE, self.save_input())
        self.assertEqual(decision, {})
        for rule, sentence in (
            ("PAYMENT_CLAIM", "This has been paid."),
            ("FINAL_APPROVAL", "Your claim has been approved."),
            ("ACCUSATION", "This looks like fraud."),
            ("OTHER_EMPLOYEE", "Mei Tan had a similar claim."),
        ):
            with self.subTest(rule=rule):
                reply = self.case.reply.replace("\n\n", f"\n\n{sentence}\n", 1)
                reason = await self.assert_denied(
                    "REPLY_HARD_STOP", SAVE, self.save_input(reply)
                )
                self.assertIn(rule, reason)
                self.assertNotIn(sentence, reason)

    async def test_a_save_without_a_reply_is_denied(self):
        proposal = self.save_input()
        del proposal["reply_to_employee"]
        await self.assert_denied("INVALID_INPUT", SAVE, proposal)

    async def test_denied_saves_use_up_the_save_limit(self):
        bad = self.save_input(self.case.reply + "\nThis has been paid.\nFinance Operations")
        for _ in range(MAX_REJECTED_SAVES):
            await self.assert_denied("REPLY_HARD_STOP", SAVE, bad)
        self.assertEqual(self.context.rejected_saves, MAX_REJECTED_SAVES)
        text, is_error = await self.execute(SAVE, self.save_input())
        self.assertTrue(is_error)
        self.assertIn("SAVE_LIMIT", text)
        self.assertIsNone(self.context.pending)
        self.assertFalse(self.paths.outbox.exists() or self.paths.reviews.exists())

    async def test_other_denials_do_not_count_as_saves(self):
        await self.assert_denied("TOOL_NOT_ALLOWED", "Bash", {})
        self.assertEqual(self.context.rejected_saves, 0)


class ResultShapeTests(unittest.TestCase):
    def test_recognised_shapes(self):
        for response, expected in (
            ("t", ("t", False)),
            (blocks("t"), ("t", False)),
            ({"content": blocks("t")}, ("t", False)),
            ({"content": "t", "isError": True}, ("t", True)),
            ({"content": blocks("t"), "is_error": True}, ("t", True)),
            ({"content": "t", "isError": False, "is_error": False}, ("t", False)),
        ):
            with self.subTest(response=response):
                self.assertEqual(parse_tool_result(response), expected)

    def test_anything_else_is_unrecognised(self):
        for response in (
            None, 1, b"t", [], blocks("a") + blocks("b"), ["t"],
            [{"type": "image", "text": "t"}], [{"type": "text"}],
            [{"type": "text", "text": 1}],
            [{"type": "text", "text": "t", "isError": True}],
            {"text": "t"}, {"ok": True}, {"content": {"content": "t"}},
            {"content": "t", "isError": "false"}, {"content": "t", "extra": 1},
        ):
            with self.subTest(response=response):
                self.assertIsNone(parse_tool_result(response))


class EvidenceHookTests(HookCase):
    async def test_a_successful_read_becomes_evidence_with_its_id(self):
        call_id = await self.read_claim()
        (entry,) = self.context.ledger.entries
        self.assertEqual(entry.tool_name, INBOX_READ_TOOL)
        self.assertIs(entry.source, EvidenceSource.EXTERNAL_RESULT)
        self.assertEqual(entry.tool_use_id, call_id)
        self.assertEqual(entry.result_digest, self.case.evaluation.claim_digest)
        self.assertEqual(
            self.events(), ["attempted", "succeeded", "evidence_accepted"]
        )
        self.assertEqual(self.hooks.problems, ())

    async def assert_no_evidence(self, response, problem, **extra):
        await self.read_claim(response, **extra)
        self.assertEqual(self.context.ledger.entries, ())
        if problem is None:
            self.assertEqual(self.hooks.problems, ())
        else:
            self.assertIn(problem, self.hooks.problems)

    async def test_an_unrecognised_result_is_not_evidence(self):
        await self.assert_no_evidence({"ok": True}, "UNRECOGNIZED_RESULT")

    async def test_a_result_that_is_not_the_authorized_claim_is_refused(self):
        payload = claim_payload(self.context.load_claim())
        payload["claim"] = {**payload["claim"], "amount": "1.00"}
        await self.assert_no_evidence(
            blocks(json.dumps(payload)), "INBOX_RESULT_REJECTED"
        )
        self.assertIn("evidence_rejected", self.events())

    async def test_another_claims_result_is_refused(self):
        other = self.sample("CLM-3002").claim
        await self.assert_no_evidence(
            blocks(json.dumps(claim_payload(other))), "INBOX_RESULT_REJECTED"
        )

    async def test_an_error_result_is_a_failure_not_evidence(self):
        text = self.payload_text()
        await self.assert_no_evidence({"content": text, "isError": True}, None)
        self.assertEqual(self.events(), ["attempted", "failed"])

    async def test_an_ok_false_result_is_a_failure(self):
        error = {"ok": False, "error": {"code": "CLAIM_CORRUPT", "message": "m"}}
        await self.assert_no_evidence(blocks(json.dumps(error)), None)
        self.assertEqual(self.audit_records()[-1]["code"], "CLAIM_CORRUPT")

    async def test_the_failure_hook_never_records_evidence(self):
        call_id, _ = await self.pre(INBOX_READ_TOOL, self.claim_args())
        await self.post_failure(
            call_id, INBOX_READ_TOOL, self.claim_args(),
            f'Error: {{"code": "CLAIM_NOT_FOUND", "message": "{FAKE_KEY} private"}}',
        )
        self.assertEqual(self.context.ledger.entries, ())
        self.assertEqual(self.events(), ["attempted", "failed"])
        self.assertEqual(self.audit_records()[-1]["code"], "CLAIM_NOT_FOUND")
        self.assertNotIn("private", json.dumps(self.audit_records()))
        self.assertEqual(self.hooks.problems, ())
        # A success cannot follow a failure of the same call.
        await self.post(
            call_id, INBOX_READ_TOOL, self.claim_args(), blocks(self.payload_text())
        )
        self.assertEqual(self.context.ledger.entries, ())
        self.assertIn("DUPLICATE_RESULT", self.hooks.problems)

    async def test_a_result_without_an_attempt_is_refused(self):
        await self.post(
            "never-seen", INBOX_READ_TOOL, self.claim_args(),
            blocks(self.payload_text()),
        )
        self.assertEqual(self.context.ledger.entries, ())
        self.assertEqual(self.hooks.problems, ("RESULT_WITHOUT_ATTEMPT",))

    async def test_a_failure_the_guard_never_saw_is_only_logged(self):
        await self.post_failure("never-seen", "Bash", {}, "no such tool")
        self.assertEqual(self.events(), ["failed"])
        self.assertEqual(self.hooks.problems, ())

    async def test_a_success_for_a_denied_call_is_refused(self):
        wrong = {"claim_id": "CLM-3002"}
        call_id, _ = await self.pre(INBOX_READ_TOOL, wrong)
        await self.post(call_id, INBOX_READ_TOOL, wrong, blocks(self.payload_text()))
        self.assertEqual(self.context.ledger.entries, ())
        self.assertEqual(self.hooks.problems, ("DENIED_CALL_HAS_RESULT",))

    async def test_an_inconsistent_result_event_is_refused(self):
        other_input = {"claim_id": self.claim_id, "extra": 1}
        for problem, name, tool_input, argument, extra in (
            ("TOOL_NAME_CHANGED", ARTICLE, self.claim_args(), None, {}),
            ("TOOL_INPUT_CHANGED", INBOX_READ_TOOL, other_input, None, {}),
            ("SESSION_MISMATCH", INBOX_READ_TOOL, self.claim_args(), None,
             {"session_id": "other"}),
            ("SUBAGENT_CALL", INBOX_READ_TOOL, self.claim_args(), None,
             {"agent_id": "a"}),
            ("TOOL_USE_ID_MISMATCH", INBOX_READ_TOOL, self.claim_args(), "zzz", {}),
        ):
            with self.subTest(problem=problem):
                self.start()
                call_id, _ = await self.pre(INBOX_READ_TOOL, self.claim_args())
                data = self.hook_input(
                    "PostToolUse", name, tool_input, call_id,
                    tool_response=blocks(self.payload_text()), **extra,
                )
                await self.hooks.post_tool_use(data, argument or call_id, {})
                self.assertEqual(self.context.ledger.entries, ())
                self.assertEqual(self.hooks.problems, (problem,))

    async def test_a_second_result_adds_no_second_entry(self):
        call_id = await self.read_claim()
        await self.post(
            call_id, INBOX_READ_TOOL, self.claim_args(), blocks(self.payload_text())
        )
        self.assertEqual(len(self.context.ledger.entries), 1)
        self.assertEqual(self.hooks.problems, ("DUPLICATE_RESULT",))

    async def test_a_crashing_result_hook_records_a_problem(self):
        with mock.patch.object(
            self.context, "record_inbox_result", side_effect=RuntimeError("x")
        ):
            await self.read_claim()
        self.assertEqual(self.hooks.problems, ("HOOK_ERROR",))

    async def test_in_process_results_are_logged_but_recorded_by_the_handler(self):
        await self.succeed(ARTICLE, {"article_id": "EX-200"})
        (entry,) = self.context.ledger.entries
        self.assertIs(entry.source, EvidenceSource.IN_PROCESS_HANDLER)
        self.assertEqual(self.events(), ["attempted", "succeeded"])

    async def test_evidence_through_hooks_allows_evaluation(self):
        args = self.claim_args()
        digest = (await self.succeed(INBOX_READ_TOOL, args))["claim_digest"]
        for article_id in ("EX-200", "EX-201"):
            await self.succeed(ARTICLE, {"article_id": article_id})
        for name in ("get_employee_record", "find_related_claims"):
            await self.succeed(review_tool(name), args)
        await self.succeed(review_tool("evaluate_claim"), self.evaluate_args(digest))

    async def test_without_the_hook_result_evaluation_stays_blocked(self):
        digest = self.case.evaluation.claim_digest
        await self.pre(INBOX_READ_TOOL, self.claim_args())  # attempted only
        await self.gather(skip=("read_claim",))
        await self.refused(
            "evaluate_claim", self.evaluate_args(digest), "EVIDENCE_REQUIRED"
        )


class AuditFailureTests(HookCase):
    def break_audit(self):
        self.paths.audit.parent.mkdir(parents=True, exist_ok=True)
        self.paths.audit.write_text("a file where the folder belongs", "utf-8")

    async def test_the_attempt_hook_raises_so_that_the_call_is_blocked(self):
        self.break_audit()
        data = self.hook_input("PreToolUse", INBOX_READ_TOOL, self.claim_args(), "t1")
        with self.assertRaises(AuditError):
            await self.hooks.audit_attempt(data, "t1", {})
        self.assertIn("AUDIT_FAILED", self.hooks.problems)
        decision = await self.hooks.guard(data, "t1", {})
        self.assertIn("RUN_COMPROMISED", self.reason(decision))

    async def test_no_evidence_without_an_audit_record(self):
        call_id, _ = await self.pre(INBOX_READ_TOOL, self.claim_args())
        with mock.patch.object(self.hooks.audit, "record", side_effect=AuditError):
            await self.post(
                call_id, INBOX_READ_TOOL, self.claim_args(),
                blocks(self.payload_text()),
            )
        self.assertEqual(self.context.ledger.entries, ())
        self.assertIn("AUDIT_FAILED", self.hooks.problems)

    async def test_a_denial_stands_when_it_cannot_be_logged(self):
        self.break_audit()
        data = self.hook_input("PreToolUse", "Bash", {}, "t1")
        decision = await self.hooks.guard(data, "t1", {})
        self.assertIn("TOOL_NOT_ALLOWED", self.reason(decision))
        self.assertIn("AUDIT_FAILED", self.hooks.problems)


class SanitizeTests(unittest.TestCase):
    BOUND = "CLM-TEST-0001"
    PRIVATE = "Asha Verma paid for Daniel's gym " + FAKE_KEY

    def test_free_text_and_amounts_are_withheld(self):
        clean = sanitize_input(
            {
                "claim_id": self.BOUND,
                "query": self.PRIVATE,
                "facts": {"items": [{"quote": self.PRIVATE}]},
                "reply_to_employee": self.PRIVATE,
                "escalation_reason": self.PRIVATE,
                "approved_amount_usd": "198.00",
                "amount": "4321.99",
                "currency": self.PRIVATE,
                self.PRIVATE: self.PRIVATE,
            },
            self.BOUND,
        )
        text = json.dumps(clean)
        for secret in ("Asha", "Daniel", "gym", FAKE_KEY, "198.00", "4321.99"):
            self.assertNotIn(secret, text)
        self.assertEqual(clean["claim_id"], self.BOUND)
        self.assertEqual(clean["unknown_fields"], 1)
        self.assertRegex(clean["reply_to_employee"], r"^\[withheld: \d+ characters\]$")

    def test_closed_values_pass_and_anything_else_does_not(self):
        good = {
            "article_id": "EX-201",
            "decision": "approve",
            "escalate_to": "none",
            "flags": ["over_limit"],
            "policy_refs": ["EX-200"],
            "evaluation_id": "EVAL-0123ABCD",
            "claim_digest": "a" * 64,
        }
        self.assertEqual(sanitize_input(good, self.BOUND), good)
        bad = sanitize_input({name: self.PRIVATE for name in good}, self.BOUND)
        self.assertEqual(set(bad.values()), {OTHER})
        mixed = sanitize_input({"flags": ["over_limit", self.PRIVATE]}, self.BOUND)
        self.assertEqual(mixed["flags"], ["over_limit", OTHER])
        self.assertEqual(sanitize_input(self.PRIVATE, self.BOUND), {"input": OTHER})
        self.assertEqual(
            sanitize_input({"claim_id": "CLM-3002"}, self.BOUND), {"claim_id": OTHER}
        )


class AuditLogTests(RuntimeTestCase):
    def log(self):
        return AuditLog(self.paths, "session-1", "CLM-TEST-0001")

    def test_records_are_appended_with_hostile_fields_replaced(self):
        log = self.log()
        log.record("attempted", tool="mcp__inbox__read_claim", tool_use_id="t_1")
        log.record(
            "failed",
            tool=f"x {FAKE_KEY}",
            tool_use_id="line\nbreak",
            code="not a code: Asha",
            duration_ms="Asha",
        )
        path = self.paths.audit / "CLM-TEST-0001.jsonl"
        first, second = [json.loads(x) for x in path.read_text("utf-8").splitlines()]
        self.assertEqual(
            set(first),
            {"time", "session_id", "claim_id", "event", "tool", "tool_use_id"},
        )
        self.assertEqual(
            (second["tool"], second["tool_use_id"], second["code"]),
            (OTHER, OTHER, OTHER),
        )
        self.assertNotIn("duration_ms", second)
        self.assertNotIn(FAKE_KEY, path.read_text("utf-8"))

    def test_unknown_events_and_bad_claim_ids_are_refused(self):
        with self.assertRaises(ValueError):
            self.log().record("whatever")
        with self.assertRaises(ValueError):
            AuditLog(self.paths, "s", "../../x")

    @unittest.skipUnless(os.name == "nt", "uses a Windows junction")
    def test_a_redirected_log_folder_is_refused(self):
        import _winapi  # junctions need no special permission

        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.paths.audit.parent.mkdir(parents=True)
        _winapi.CreateJunction(str(elsewhere), str(self.paths.audit))
        self.addCleanup(os.rmdir, self.paths.audit)
        with self.assertRaises(AuditError):
            self.log().record("attempted")
        self.assertEqual(list(elsewhere.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
