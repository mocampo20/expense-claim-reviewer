"""``run_follow_up`` against the **fake** CLI and **synthetic** transcripts.

Real: the loop, the SDK client and protocol, the hooks, both tool sets, the
verification, the save gate and the session records. Faked: the CLI, the model
and the CLI's transcript files. None of this shows that a live resume works.
"""

import asyncio
import json
import unittest
from unittest import mock

from expense_reviewer import agent, sessions
from expense_reviewer.agent import CancelRequest, RunStatus
from expense_reviewer.prompts import (
    CHAT_SYSTEM_PROMPT,
    MAX_QUESTION_LENGTH,
    review_prompt,
)
from expense_reviewer.review_context import (
    INBOX_READ_TOOL,
    ReviewContext,
    TurnMode,
    review_tool,
)
from expense_reviewer.save_gate import GateError
from expense_reviewer.sessions import SessionError
from tests.fake_cli import read_transcript, write_transcript
from tests.followup_helpers import (
    ARTICLE,
    CLAIM,
    EVALUATE,
    NEW_INFORMATION,
    SAVE,
    SAVED,
    FollowUpCase,
    answering,
    reevaluate,
    supplement,
)
from tests.gate_helpers import proposal_for, verified_for
from tests.sdk_helpers import settings

ANSWER = "We could not decide yet, because the guests and the purpose are missing."


class TurnCase(FollowUpCase):
    async def asyncSetUp(self):
        context, outcome = await self.review()
        self.assertIs(outcome.status, RunStatus.PUBLISHED, outcome)
        self.origin = context.session_id
        self.first_evaluation = context.latest_evaluation.evaluation
        self.published = self.decision_files()

    def deliverable(self):
        return json.loads((self.paths.outbox / f"{CLAIM}.json").read_text("utf-8"))

    def audit_events(self):
        path = self.paths.audit / f"{CLAIM}.jsonl"
        return [json.loads(line)["event"] for line in path.read_text("utf-8").splitlines()]

    def assert_failed(self, outcome, status, *codes):
        """No decision changed and the session did not advance."""
        self.assertIs(outcome.status, status, (outcome.details, outcome.report))
        self.assertIsNone(outcome.published)
        self.assertIsNone(outcome.answer)
        self.assertIsNone(self.context.published)
        self.assertEqual(self.decision_files(), self.published)
        record = self.record()
        self.assertEqual(record.session_id, self.origin)
        self.assertEqual([t.kind for t in record.turns], ["review"])
        self.assertEqual(self.open().record.session_id, self.origin)
        self.assertLessEqual(len(self.cli.prompts), 1, "a turn was retried")
        found = (*outcome.details, *outcome.report.problems)
        for code in codes:
            self.assertIn(code, found)


class InformationalTests(TurnCase):
    async def test_a_question_answers_and_changes_no_decision(self):
        outcome = await self.turn(answering(ANSWER))
        self.assertIs(outcome.status, RunStatus.ANSWERED, outcome)
        self.assertEqual((outcome.answer, outcome.reviewed), (ANSWER, False))
        self.assertIsNone(outcome.published)
        self.assertEqual(self.decision_files(), self.published)
        record = self.record()
        self.assertEqual(record.session_id, self.context.session_id)
        self.assertNotEqual(record.session_id, self.origin)
        self.assertEqual(record.origin_session_id, self.origin)
        self.assertEqual((record.decision_revision, record.decision_session_id),
                         (1, self.origin))
        self.assertEqual([t.kind for t in record.turns],
                         ["review", "informational"])
        self.assertAlmostEqual(record.reported_cost_usd, 0.0246)
        self.assertEqual(self.audit_events()[-1], "answered")
        self.assertNotIn("published", self.audit_events()[-4:])
        self.assertTrue(self.cli.closed)

    async def test_the_options_resume_the_verified_session(self):
        seen = []
        real = agent.ClaudeSDKClient

        def spy(options, **kwargs):
            seen.append(options)
            return real(options, **kwargs)

        with mock.patch.object(agent, "ClaudeSDKClient", spy):
            await self.turn(answering(ANSWER))
        (options,) = seen
        self.assertEqual(
            (options.resume, options.fork_session, options.session_id,
             options.continue_conversation),
            (self.origin, True, self.context.session_id, False),
        )

    async def test_only_the_question_is_sent_never_the_history(self):
        """Continuity comes from the resumed session, not from the prompt."""
        await self.turn(answering(ANSWER), question="What is missing?")
        (message,) = self.cli.prompts
        prompt = message["message"]["content"]
        self.assertIn('"What is missing?"', prompt)
        for earlier in ("Bistro", "Lunch", "Finance Operations", "needs_info",
                        review_prompt(CLAIM)):
            self.assertNotIn(earlier, prompt)

    async def test_the_saved_decision_is_available_through_its_tool(self):
        seen = {}

        async def script(driver):
            await driver.init()
            seen.update(await driver.ok(SAVED, driver.claim))
            driver.result(result=ANSWER)

        await self.turn(script)
        self.assertEqual(
            (seen["revision"], seen["decision"]["decision"]), (1, "needs_info")
        )
        self.assertIn("calculation_lines", seen["evaluation"])
        self.assertNotIn("claim_changed_since_decision", seen)

    async def test_newer_information_is_reported_as_not_in_the_decision(self):
        supplement(self.paths, CLAIM)
        seen = {}

        async def script(driver):
            await driver.init()
            seen.update(await driver.ok(SAVED, driver.claim))
            driver.result(result=ANSWER)

        outcome = await self.turn(script)
        self.assertIs(outcome.status, RunStatus.ANSWERED, outcome)
        self.assertIs(seen["claim_changed_since_decision"], True)
        self.assertEqual(seen["amendments_not_in_decision"], ["S1"])
        self.assertEqual(self.decision_files(), self.published)

    async def test_several_questions_form_one_chain(self):
        heads = [self.origin]
        for number in range(3):
            outcome = await self.turn(answering(f"Answer {number}."))
            self.assertIs(outcome.status, RunStatus.ANSWERED, outcome)
            heads.append(self.record().session_id)
        self.assertEqual(len(set(heads)), 4)
        self.assertEqual([t.session_id for t in self.record().turns], heads)
        # Each synthetic transcript carries all earlier turns, from the review on.
        history = read_transcript(self.paths, heads[-1])
        self.assertEqual(len(history), 8)
        self.assertEqual(history[0]["message"]["content"], review_prompt(CLAIM))
        self.assertEqual(self.decision_files(), self.published)

    async def test_a_question_turn_cannot_evaluate_or_save(self):
        refusals = []

        async def script(driver):
            await driver.init()
            digest = await driver.gather()
            for name, arguments in (
                (EVALUATE, {**driver.claim, "claim_digest": digest,
                            "facts": self.case.facts}),
                (SAVE, proposal_for(CLAIM, self.first_evaluation, self.case.reply)),
            ):
                text, is_error = await driver.call(name, arguments)
                refusals.append((is_error, str(text).split(":")[0]))
            driver.result(result=ANSWER)

        outcome = await self.turn(script)
        self.assertEqual(refusals, [(True, "QUESTION_TURN")] * 2)
        self.assertIs(outcome.status, RunStatus.ANSWERED, outcome)
        self.assertEqual((self.context.evaluations, self.context.pending), ((), None))
        self.assertEqual(self.decision_files(), self.published)

    async def test_the_handlers_refuse_without_the_guard(self):
        """The second barrier: the tools themselves, called without any hook."""
        from mcp import Client

        from expense_reviewer.review_server import build_review_server

        context = ReviewContext.start(self.paths, CLAIM, mode=TurnMode.QUESTION)
        server = build_review_server(context)["instance"]
        proposal = proposal_for(CLAIM, self.first_evaluation, self.case.reply)
        evaluate_args = {
            "claim_id": CLAIM, "claim_digest": "x", "facts": self.case.facts
        }
        async with Client(server, mode="legacy") as client:
            for name, arguments in (
                ("evaluate_claim", evaluate_args), ("save_decision", proposal)
            ):
                with self.subTest(name=name):
                    result = await client.call_tool(name, arguments)
                    error = json.loads(result.content[0].text)["error"]
                    self.assertEqual(error["code"], "QUESTION_TURN")
        self.assertEqual((context.pending, context.ledger.entries), (None, ()))

    async def test_answers_that_break_a_hard_stop_are_withheld(self):
        for answer, code in (
            ("The amount has been paid.", "PAYMENT_CLAIM"),
            ("The claim is approved.", "FINAL_APPROVAL"),
            ("This looks like fraud.", "ACCUSATION"),
            ("Mei had a similar claim.", "OTHER_EMPLOYEE"),
            ("It has the missing_receipt flag.", "INTERNAL_TERM"),
        ):
            with self.subTest(code=code):
                outcome = await self.turn(answering(answer))
                self.assert_failed(outcome, RunStatus.ANSWER_WITHHELD)
                self.assertIn(code, " ".join(outcome.details))
                self.assertNotIn(answer, " ".join(outcome.details))
        self.assertEqual(self.audit_events()[-1], "answer_withheld")

    async def test_a_quoted_decision_code_is_still_withheld(self):
        outcome = await self.turn(
            answering('The saved recommendation is "needs_info".'),
            question=NEW_INFORMATION,
        )
        self.assert_failed(outcome, RunStatus.ANSWER_WITHHELD)
        self.assertIn("INTERNAL_TERM", " ".join(outcome.details))
        # Offering information in a question records nothing.
        self.assertEqual(self.context.load_claim().supplements, ())
        self.assertFalse(self.paths.amendments.exists())

    async def test_the_plain_wording_of_that_decision_is_delivered(self):
        answer = "The saved recommendation is that more information is needed."
        outcome = await self.turn(answering(answer))
        self.assertIs(outcome.status, RunStatus.ANSWERED, outcome)
        self.assertEqual(outcome.answer, answer)
        self.assertEqual(self.decision_files(), self.published)

    def test_the_chat_prompt_gives_wording_for_any_interface(self):
        for expected in (
            "this message was not recorded",
            "supplemental information, then request a reevaluation",
            "Never write needs_info; say 'more information is needed'",
        ):
            self.assertIn(expected, CHAT_SYSTEM_PROMPT)
        for command in ("/add", "/reevaluate"):
            self.assertNotIn(command, CHAT_SYSTEM_PROMPT)
        self.assertLess(len(CHAT_SYSTEM_PROMPT), 2000)  # on the command line

    async def test_a_turn_without_an_answer_is_not_a_success(self):
        outcome = await self.turn(answering("   "))
        self.assert_failed(outcome, RunStatus.ANSWER_WITHHELD, "NO_ANSWER")

    async def test_the_next_turn_does_not_resume_a_withheld_one(self):
        await self.turn(answering("The amount has been paid."))
        withheld = self.context.session_id
        await self.turn(answering(ANSWER))
        history = read_transcript(self.paths, self.record().session_id)
        self.assertEqual(len(history), 4)
        self.assertNotIn("has been paid", json.dumps(history))
        # It is left on disk; it is only never resumed.
        self.assertTrue(sessions.transcript_path(self.paths, withheld).exists())

    async def test_questions_must_have_a_sensible_length(self):
        for question in ("", "  ", "x" * (MAX_QUESTION_LENGTH + 1), None):
            with self.subTest(question=str(question)[:5]):
                with self.assertRaises(ValueError):
                    await self.turn(answering(ANSWER), question=question)
                self.assertEqual(self.cli.prompts, [])

    async def test_a_question_context_cannot_publish(self):
        context = ReviewContext.start(self.paths, CLAIM, mode=TurnMode.QUESTION)
        context.stage(object())
        with self.assertRaises(GateError):
            context.publish(verified_for(context))
        self.assertEqual(self.decision_files(), self.published)


class ReevaluationTests(TurnCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.original_claim = (self.inbox / f"{CLAIM}.json").read_bytes()

    async def test_nothing_new_means_no_request(self):
        with self.assertRaises(SessionError) as caught:
            await self.reevaluation()
        self.assertEqual(caught.exception.code, "NOTHING_NEW")
        self.assertEqual(self.cli.prompts, [])
        self.assertEqual(self.decision_files(), self.published)

    async def test_new_information_leads_to_a_new_verified_revision(self):
        self.assertEqual(self.deliverable()["decision"], "needs_info")
        supplement(self.paths, CLAIM)
        outcome = await self.reevaluation()
        self.assertIs(outcome.status, RunStatus.PUBLISHED, outcome)
        self.assertIsNone(outcome.session_problem)
        self.assertEqual(outcome.published.revision, 2)
        deliverable = self.deliverable()
        self.assertEqual(
            (deliverable["decision"], deliverable["approved_amount_usd"]),
            ("approve", 198.0),
        )
        # Revision 1 and the original claim are untouched.
        self.assertEqual(
            self.decision_files()[f"sessions/reviews/{CLAIM}/r1.json"],
            self.published[f"sessions/reviews/{CLAIM}/r1.json"],
        )
        self.assertEqual((self.inbox / f"{CLAIM}.json").read_bytes(),
                         self.original_claim)
        review = json.loads(
            (self.paths.reviews / CLAIM / "r2.json").read_text("utf-8")
        )
        self.assertEqual(review["verification"]["session_id"],
                         self.context.session_id)
        (used,) = review["supplements"]
        self.assertEqual(
            (used["id"], used["text"], used["source"], used["verified"]),
            ("S1", NEW_INFORMATION, "chat_user", False),
        )
        self.assertTrue(any(
            "unverified statements" in w and "S1" in w
            for w in outcome.published.reviewer_warnings
        ))
        record = self.record()
        self.assertEqual(
            (record.session_id, record.decision_session_id, record.decision_revision),
            (self.context.session_id, self.context.session_id, 2),
        )
        self.assertEqual([t.kind for t in record.turns], ["review", "reevaluation"])
        self.assertFalse(self.open().claim_changed_since_decision)
        (message,) = self.cli.prompts
        self.assertNotIn("Jim Rowe", message["message"]["content"])

    async def test_a_question_works_after_a_reevaluation(self):
        supplement(self.paths, CLAIM)
        await self.reevaluation()
        after = self.decision_files()
        outcome = await self.turn(answering(ANSWER))
        self.assertIs(outcome.status, RunStatus.ANSWERED, outcome)
        self.assertEqual(self.decision_files(), after)

    async def test_earlier_evidence_does_not_authorize_a_new_evaluation(self):
        """The resumed conversation 'remembers' lookups; the host does not."""
        supplement(self.paths, CLAIM)
        digest = self.open().claim
        seen = []

        async def script(driver):
            await driver.init()
            current = (await driver.ok(INBOX_READ_TOOL, driver.claim))["claim_digest"]
            for name, arguments in (
                (EVALUATE, {**driver.claim, "claim_digest": current,
                            "facts": self.complete.facts}),
                (SAVE, proposal_for(CLAIM, self.first_evaluation, self.case.reply)),
            ):
                payload, is_error = await driver.call(name, arguments)
                seen.append((is_error, payload["error"]["code"]))
            driver.result()

        outcome = await self.reevaluation(script)
        self.assertEqual(seen, [(True, "EVIDENCE_REQUIRED")] * 2)
        self.assert_failed(outcome, RunStatus.NO_DECISION)

    async def test_the_old_claim_digest_is_stale(self):
        old = self.first_evaluation.claim_digest
        supplement(self.paths, CLAIM)
        seen = []

        async def script(driver):
            await driver.init()
            await driver.gather()
            payload, _ = await driver.call(
                EVALUATE,
                {**driver.claim, "claim_digest": old, "facts": self.complete.facts},
            )
            seen.append(payload["error"]["code"])
            driver.result()

        await self.reevaluation(script)
        self.assertEqual(seen, ["STALE_OR_MISSING_DIGEST"])

    async def failing(self, script=reevaluate, **options):
        supplement(self.paths, CLAIM)
        outcome = await self.reevaluation(script, **options)
        self.assertEqual(self.deliverable()["decision"], "needs_info")
        self.assertTrue(self.open().claim_changed_since_decision)
        return outcome

    @staticmethod
    def ending(**changes):
        async def script(driver):
            await reevaluate(driver, **changes)

        return script

    async def test_an_sdk_error_keeps_the_decision_and_counts_the_cost(self):
        outcome = await self.failing(self.ending(is_error=True))
        self.assert_failed(outcome, RunStatus.SDK_ERROR)
        self.assertAlmostEqual(self.record().reported_cost_usd, 0.0246)

    async def test_a_turn_limit(self):
        outcome = await self.failing(
            self.ending(subtype="error_max_turns", is_error=True)
        )
        self.assert_failed(outcome, RunStatus.LIMIT_REACHED, "turn limit")

    async def test_the_budget_limit(self):
        outcome = await self.failing(self.ending(total_cost_usd=2.0))
        self.assert_failed(outcome, RunStatus.LIMIT_REACHED, "budget limit")
        self.assertAlmostEqual(self.record().reported_cost_usd, 2.0123)

    async def test_an_unknown_cost(self):
        outcome = await self.failing(self.ending(total_cost_usd=None))
        self.assert_failed(outcome, RunStatus.UNVERIFIED, "COST_UNKNOWN")
        self.assertEqual(self.record().turns_without_cost, 1)

    async def test_a_timeout(self):
        async def hang(driver):
            await driver.init()
            await driver.save()
            await asyncio.Event().wait()

        with mock.patch.object(agent, "WIND_DOWN_SECONDS", 0.2):
            outcome = await self.failing(
                hang, limits={"timeout_seconds": 1}, answer_interrupt=False
            )
        self.assert_failed(outcome, RunStatus.TIMED_OUT)
        self.assertEqual(self.record().turns_without_cost, 1)

    async def test_a_cancellation(self):
        cancel = CancelRequest()

        async def cancelled(driver):
            await driver.init()
            await driver.save()
            cancel.cancel()
            await asyncio.Event().wait()

        with mock.patch.object(agent, "WIND_DOWN_SECONDS", 0.2):
            outcome = await self.failing(cancelled, cancel=cancel)
        self.assert_failed(outcome, RunStatus.CANCELLED)

    async def test_a_cancellation_before_connecting_sends_and_counts_nothing(self):
        cancel = CancelRequest()
        cancel.cancel()
        outcome = await self.failing(cancel=cancel)
        self.assert_failed(outcome, RunStatus.CANCELLED)
        self.assertEqual(self.cli.prompts, [])
        self.assertEqual(self.record().turns_without_cost, 0)

    async def test_a_failed_write_keeps_the_decision(self):
        with mock.patch(
            "expense_reviewer.storage.DecisionStore.write",
            side_effect=sessions.StorageError("disk full"),
        ):
            outcome = await self.failing()
        self.assert_failed(outcome, RunStatus.NOT_PUBLISHED, "WRITE_FAILED")

    async def test_a_decision_published_during_the_turn_is_not_overwritten(self):
        other = {}

        async def script(driver):
            await driver.init()
            await driver.save()
            # Another process publishes revision 2 while this turn runs.
            pending = driver.context.pending
            driver.context.gate.publish(pending, verified_for(driver.context))
            other.update(self.decision_files())
            driver.result()

        supplement(self.paths, CLAIM)
        outcome = await self.reevaluation(script)
        self.assertIs(outcome.status, RunStatus.NOT_PUBLISHED, outcome)
        self.assertIn("REVISION_CONFLICT", outcome.details)
        self.assertEqual(self.decision_files(), other)
        self.assertEqual(self.record().session_id, self.origin)

    async def test_a_session_moved_by_another_turn_blocks_publication(self):
        async def script(driver):
            await driver.init()
            await driver.save()
            sessions.commit_turn(
                self.paths, self.record(), "22222222-2222-4222-8222-222222222222",
                "0" * 64, "informational", 0.0,
            )
            driver.result()

        supplement(self.paths, CLAIM)
        outcome = await self.reevaluation(script)
        self.assertIs(outcome.status, RunStatus.NOT_PUBLISHED, outcome)
        self.assertIn("SESSION_MOVED", outcome.details)
        self.assertEqual(self.decision_files(), self.published)

    async def test_a_lost_session_write_is_reported_and_can_be_adopted(self):
        supplement(self.paths, CLAIM)
        with mock.patch.object(
            sessions, "commit_turn",
            side_effect=SessionError("SESSION_NOT_SAVED", "no"),
        ):
            outcome = await self.reevaluation()
        self.assertIs(outcome.status, RunStatus.PUBLISHED, outcome)
        self.assertEqual(outcome.session_problem, "SESSION_NOT_SAVED")
        with self.assertRaises(SessionError) as caught:
            self.open()
        self.assertEqual(caught.exception.code, "SESSION_STALE")
        adopted = sessions.adopt_review_session(self.paths, CLAIM, settings())
        self.assertEqual(
            (adopted.session_id, adopted.decision_revision),
            (self.context.session_id, 2),
        )


class ResumeSafetyTests(TurnCase):
    """The fake plays a CLI that does not resume as asked."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        supplement(self.paths, CLAIM)

    async def test_a_silently_new_session_is_not_accepted(self):
        for turn in ("question", "reevaluation"):
            with self.subTest(turn=turn):
                outcome = await (
                    self.turn(answering(ANSWER), history="fresh")
                    if turn == "question"
                    else self.reevaluation(history="fresh")
                )
                self.assert_failed(
                    outcome, RunStatus.UNVERIFIED,
                    "RESUME_NOT_PROVEN", "TRANSCRIPT_NOT_THIS_CLAIM",
                )
        self.assertIn("resume_unproven", self.audit_events())

    async def test_no_transcript_of_the_new_session_is_not_accepted(self):
        outcome = await self.reevaluation(history=None)
        self.assert_failed(
            outcome, RunStatus.UNVERIFIED, "RESUME_NOT_PROVEN", "TRANSCRIPT_MISSING"
        )

    async def test_writing_into_the_resumed_transcript_is_noticed(self):
        """What a CLI that ignored the fork would do."""
        async def script(driver):
            await driver.init()
            history = read_transcript(self.paths, self.origin)
            write_transcript(self.paths, self.origin, history + history)
            driver.result(result=ANSWER)

        outcome = await self.turn(script)
        self.assertIs(outcome.status, RunStatus.UNVERIFIED, outcome)
        self.assertIn("RESUME_NOT_PROVEN", outcome.details)
        self.assertIn("TRANSCRIPT_CHANGED", outcome.details)
        self.assertEqual(self.record().session_id, self.origin)
        # Fail closed from now on: that history may hold unverified content.
        with self.assertRaises(SessionError):
            self.open()

    async def test_the_old_session_id_in_init_stops_the_turn(self):
        async def script(driver):
            await driver.init(session_id=self.origin)

        outcome = await self.reevaluation(
            script,
            result_on_interrupt={"subtype": "error_during_execution",
                                 "is_error": True},
        )
        self.assertFalse(outcome.reviewed)
        self.assertIn("INIT_SESSION_DIFFERS", outcome.report.problems)
        self.assertEqual(self.decision_files(), self.published)
        self.assertEqual(self.record().session_id, self.origin)

    async def test_a_resumed_session_with_extra_capabilities_is_stopped(self):
        for change, code in (
            ({"tools": ["Bash"]}, "INIT_TOOLS_DIFFER"),
            ({"plugins": [{"name": "x"}]}, "INIT_PLUGINS_PRESENT"),
            ({"permissionMode": "bypassPermissions"}, "INIT_PERMISSION_MODE_DIFFERS"),
            ({"mcp_servers": []}, "INIT_MCP_SERVERS_DIFFER"),
        ):
            with self.subTest(code=code), mock.patch.object(
                agent, "WIND_DOWN_SECONDS", 0.2
            ):

                async def script(driver, change=change):
                    await driver.init(**change)

                outcome = await self.reevaluation(script)
                self.assertFalse(outcome.reviewed)
                self.assertIn(code, outcome.report.problems)
                self.assertEqual(self.decision_files(), self.published)
                self.assertEqual(self.record().session_id, self.origin)

    async def test_unauthorized_calls_are_denied_in_a_resumed_session(self):
        seen = []

        async def script(driver):
            await driver.init()
            for name, arguments in (
                ("Bash", {"command": "type .env"}),
                ("mcp__review__record_claim_update", {"claim_id": CLAIM}),
                (SAVED, {"claim_id": "CLM-3001"}),
            ):
                text, _ = await driver.call(name, arguments)
                seen.append(str(text).split(":")[0])
            driver.result(result=ANSWER)

        await self.turn(script)
        self.assertEqual(
            seen, ["TOOL_NOT_ALLOWED", "TOOL_NOT_ALLOWED", "CLAIM_NOT_AUTHORIZED"]
        )

    async def test_a_call_under_the_old_session_id_is_denied(self):
        seen = []

        async def script(driver):
            await driver.init()
            data = driver.hook_input("PreToolUse", SAVED, driver.claim, "toolu_old")
            data["session_id"] = self.origin
            for answer in await driver.cli.fire("PreToolUse", data):
                output = answer["response"].get("hookSpecificOutput")
                if output:
                    seen.append(output["permissionDecisionReason"].split(":")[0])
            driver.result(result=ANSWER)

        await self.turn(script)
        self.assertEqual(seen, ["SESSION_MISMATCH"])

    async def test_an_unusable_session_starts_nothing(self):
        sessions.transcript_path(self.paths, self.origin).unlink()
        with self.assertRaises(SessionError):
            await self.turn(answering(ANSWER), history=None)
        self.assertEqual(self.cli.prompts, [])
        self.assertIsNone(self.cli.hooks)  # not even connected

    async def test_a_context_with_an_outdated_revision_starts_nothing(self):
        context = ReviewContext.start(self.paths, CLAIM, mode=TurnMode.QUESTION)
        context._expected_revision = 0
        with self.assertRaises(SessionError) as caught:
            await agent.run_follow_up(context, settings(), question="Why?", environ={})
        self.assertEqual(caught.exception.code, "SESSION_MOVED")

    async def test_a_review_context_cannot_run_a_follow_up(self):
        context = ReviewContext.start(self.paths, CLAIM)
        with self.assertRaises(ValueError):
            await agent.run_follow_up(context, settings(), question="Why?", environ={})


if __name__ == "__main__":
    unittest.main()
