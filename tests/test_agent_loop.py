"""``run_review`` against a scripted **fake** CLI (see ``fake_cli.py``).

Real: the loop, the SDK client and protocol, the hooks, both tool sets, the
verification and the publication. Faked: the CLI and the model. None of this
shows that a live review works.
"""

import asyncio
import json
import unittest
from decimal import Decimal
from unittest import mock

from claude_agent_sdk import ProcessError

from expense_reviewer import agent, storage
from expense_reviewer.agent import (
    CLI_SWITCHES,
    CancelRequest,
    RunStatus,
    build_options,
    discard_cli_diagnostics,
    run_review,
    validate_options,
)
from expense_reviewer.config import ConfigError, Paths
from expense_reviewer.hooks import ReviewHooks
from expense_reviewer.review_context import (
    INBOX_READ_TOOL,
    MAX_REJECTED_SAVES,
    EvidenceSource,
    ReviewContext,
    review_tool,
)
from expense_reviewer.storage import ClaimStore
from tests.fake_cli import (
    ScriptedCli,
    ending_with,
    forbid_real_cli,
    good_run,
    hang_after_proposal,
    no_decision,
)
from tests.mcp_helpers import ReviewToolTestCase, inbox_session
from tests.sdk_helpers import FAKE_KEY, MODEL, settings
from tests.test_application import data_hashes

SAVE = review_tool("save_decision")
ARTICLE = review_tool("read_policy_article")


class LoopCase(ReviewToolTestCase):
    def setUp(self):
        super().setUp()
        forbid_real_cli(self)
        self.start()
        self.lines = []

    async def run_script(self, script, *, cancel=None, limits=None, **cli_options):
        self.cli = ScriptedCli(self.context, self.case, script, **cli_options)
        outcome = await asyncio.wait_for(
            run_review(
                self.context,
                settings(**(limits or {})),
                transport=self.cli,
                show=self.lines.append,
                cancel=cancel,
                environ={},
            ),
            60,
        )
        if self.cli.script_error is not None:
            raise self.cli.script_error
        return outcome

    def status(self):
        return ClaimStore(self.paths).review_status(self.claim_id)

    def published_files(self):
        return {
            name: content
            for name, content in self.runtime_files().items()
            if name.startswith(("outbox/", "sessions/reviews/"))
        }

    def assert_not_published(self, outcome, status, before=None):
        self.assertIs(outcome.status, status, (outcome.details, outcome.report))
        self.assertFalse(outcome.reviewed)
        self.assertIsNone(outcome.published)
        self.assertIsNone(self.context.published)
        self.assertEqual(self.published_files(), before or {})
        self.assertEqual(
            self.status(), "reviewed: approve" if before else "not reviewed"
        )
        self.assertTrue(self.cli.closed)
        self.assertLessEqual(len(self.cli.prompts), 1, "a request was retried")

    def audit_events(self):
        path = self.paths.audit / f"{self.claim_id}.jsonl"
        return [json.loads(line)["event"] for line in path.read_text("utf-8").splitlines()]


class SuccessTests(LoopCase):
    async def test_a_verified_run_publishes_the_decision(self):
        before = data_hashes()
        outcome = await self.run_script(good_run)
        self.assertIs(outcome.status, RunStatus.PUBLISHED, outcome)
        self.assertTrue(outcome.reviewed)
        self.assertEqual(outcome.details, ())
        self.assertEqual(outcome.published.revision, 1)
        self.assertEqual(self.status(), "reviewed: approve")
        deliverable = json.loads(
            (self.paths.outbox / f"{self.claim_id}.json").read_text("utf-8")
        )
        self.assertEqual(deliverable["approved_amount_usd"], 198.00)
        record = json.loads(
            (self.paths.reviews / self.claim_id / "r1.json").read_text("utf-8")
        )
        stamp = record["verification"]
        self.assertEqual(
            (stamp["status"], stamp["session_id"], stamp["model"],
             stamp["result_subtype"], stamp["num_turns"], stamp["total_cost_usd"]),
            ("verified", self.context.session_id, MODEL, "success", 9, 0.0123),
        )
        self.assertEqual(self.audit_events()[-2:], ["run_verified", "published"])
        self.assertTrue(self.cli.closed)
        self.assertEqual(self.cli.interrupts, 0)
        self.assertEqual(data_hashes(), before)

    async def test_usage_is_what_the_result_reported(self):
        outcome = await self.run_script(good_run)
        usage = outcome.usage
        self.assertEqual(
            (usage.num_turns, usage.duration_ms, usage.total_cost_usd),
            (9, 2100, 0.0123),
        )
        self.assertEqual(
            dict(usage.tokens),
            {"input_tokens": 1200, "output_tokens": 340,
             "cache_read_input_tokens": 0},
        )

    async def test_missing_or_unusable_usage_is_not_invented(self):
        outcome = await self.run_script(
            ending_with(usage={"input_tokens": "many", "output_tokens": -1})
        )
        self.assertEqual(outcome.usage.tokens, ())

    async def test_the_prompt_holds_only_the_id_and_the_task(self):
        await self.run_script(good_run)
        (message,) = self.cli.prompts
        prompt = message["message"]["content"]
        self.assertIn(self.claim_id, prompt)
        claim = self.case.claim
        for private in (claim.employee, claim.vendor, claim.description):
            self.assertNotIn(private, prompt)
            self.assertNotIn(private, agent.SYSTEM_PROMPT)
        self.assertNotIn("EX-20", prompt)
        self.assertLess(len(agent.SYSTEM_PROMPT), 2000)  # on the command line

    async def test_nothing_is_published_while_the_run_continues(self):
        seen = {}

        async def script(driver):
            await driver.init()
            seen["reply"] = await driver.save()
            seen["files"] = self.published_files()
            seen["status"] = self.status()
            driver.result()

        await self.run_script(script)
        self.assertEqual(seen["reply"]["status"], "pending_verification")
        self.assertNotIn("saved", seen["reply"])
        self.assertEqual((seen["files"], seen["status"]), ({}, "not reviewed"))
        self.assertEqual(self.status(), "reviewed: approve")

    async def test_the_model_chooses_the_tools_and_their_order(self):
        async def script(driver):
            await driver.init()
            await driver.ok(review_tool("search_policy"), {"query": "meals alcohol"})
            for article_id in ("EX-201", "EX-200"):
                await driver.ok(ARTICLE, {"article_id": article_id})
            await driver.ok(review_tool("find_related_claims"), driver.claim)
            digest = (await driver.ok(INBOX_READ_TOOL, driver.claim))["claim_digest"]
            await driver.ok(
                review_tool("convert_to_usd"), {"amount": "1.00", "currency": "USD"}
            )
            await driver.ok(review_tool("get_employee_record"), driver.claim)
            proposal = await driver.evaluate_and_propose(digest)
            await driver.ok(SAVE, proposal)
            driver.result()

        self.assertIs((await self.run_script(script)).status, RunStatus.PUBLISHED)

    async def test_refusals_and_tool_errors_can_be_recovered_from(self):
        async def script(driver):
            await driver.init()
            _, denied = await driver.call("Bash", {"command": "type .env"})
            _, other = await driver.call(INBOX_READ_TOOL, {"claim_id": "CLM-3002"})
            early, failed = await driver.call(
                review_tool("evaluate_claim"),
                {**driver.claim, "claim_digest": "0" * 64, "facts": driver.case.facts},
            )
            assert denied and other and failed, early
            proposal = await driver.evaluate_and_propose(await driver.gather())
            _, rejected = await driver.call(
                SAVE, {**proposal, "approved_amount_usd": "999.00"}
            )
            assert rejected
            await driver.ok(SAVE, proposal)
            driver.result()

        outcome = await self.run_script(script)
        self.assertIs(outcome.status, RunStatus.PUBLISHED, outcome)
        trace = "\n".join(self.lines)
        for expected in (
            "denied by the guard (TOOL_NOT_ALLOWED)",
            "denied by the guard (CLAIM_NOT_AUTHORIZED)",
            "error STALE_OR_MISSING_DIGEST",
            "error DECISION_MISMATCH",
            "inbox.read_claim",
            "review.save_decision",
        ):
            self.assertIn(expected, trace)

    async def test_the_trace_shows_no_content(self):
        async def script(driver):
            await driver.init()
            await driver.ok(review_tool("search_policy"), {"query": "secret words"})
            await driver.call("evil\x1b[2J\ntool", {"claim_id": "CLM-9999"})
            await driver.call("Read", {"file_path": "C:/private/file"})
            driver.assistant([{"type": "text", "text": "private model text"}])
            await driver.save()
            driver.result(result="private final answer")

        await self.run_script(script)
        trace = "\n".join(self.lines)
        claim = self.case.claim
        for private in (
            "secret words", "private", "CLM-9999", "\x1b", "C:/", "198.00",
            claim.employee.split()[0], claim.vendor, claim.description,
            "Finance Operations", "recommend", "Acme", FAKE_KEY,
        ):
            self.assertNotIn(private, trace)
        self.assertIn("[other] (not allowed)", trace)
        self.assertIn("facts=[withheld]", trace)
        self.assertIn("reply_to_employee=[withheld]", trace)
        for line in self.lines:
            self.assertEqual(line, line.replace("\n", ""))

    async def test_a_context_serves_one_run(self):
        await self.run_script(good_run)
        with self.assertRaises(ValueError):
            await run_review(
                self.context, settings(),
                transport=ScriptedCli(self.context, self.case, good_run), environ={},
            )

    async def test_unsafe_configuration_starts_nothing(self):
        cli = ScriptedCli(self.context, self.case, good_run)
        with mock.patch.object(cli, "connect") as connect:
            with self.assertRaises(ConfigError):
                await run_review(
                    self.context, settings(), transport=cli,
                    environ={"ANTHROPIC_BASE_URL": "https://example.invalid"},
                )
            self.context._paths = Paths(
                runtime_dir=self.runtime, data_dir=self.root / "missing"
            )
            with self.assertRaises(ConfigError):
                await run_review(self.context, settings(), transport=cli, environ={})
        connect.assert_not_called()

    async def test_retries_are_switched_off_and_cli_stderr_is_not_shown(self):
        self.assertEqual(CLI_SWITCHES["CLAUDE_CODE_MAX_RETRIES"], "0")
        self.assertEqual(CLI_SWITCHES["CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK"], "1")
        hooks = ReviewHooks(self.context)
        options = build_options(settings(), hooks, environ={})
        self.assertIs(options.stderr, discard_cli_diagnostics)
        options.stderr = None
        with self.assertRaises(ConfigError):
            validate_options(options, settings(), hooks)


class RealInboxServerTests(LoopCase):
    async def test_a_review_with_the_stdio_server_in_its_own_process(self):
        errlog = open(self.root / "inbox.log", "w+", encoding="utf-8")
        self.addCleanup(errlog.close)
        async with inbox_session(self.paths, self.claim_id, errlog) as (session, _):

            async def script(driver):
                driver.inbox = session
                await good_run(driver)

            outcome = await self.run_script(script)
        self.assertIs(outcome.status, RunStatus.PUBLISHED, outcome)


class EvidenceTests(LoopCase):
    """A valid proposal is accepted, then verification fails."""

    async def expect_unverified(self, script, code, **cli_options):
        outcome = await self.run_script(script, **cli_options)
        self.assert_not_published(outcome, RunStatus.UNVERIFIED)
        self.assertIn(code, outcome.report.problems)
        self.assertNotIn("published", self.audit_events())
        return outcome

    async def test_a_success_the_result_hook_never_saw(self):
        async def script(driver):
            await driver.init()
            proposal = await driver.evaluate_and_propose(await driver.gather())
            await driver.ok(SAVE, proposal, post_hook=False)
            driver.result()

        await self.expect_unverified(script, "SUCCESS_NOT_SEEN_BY_HOOKS")
        self.assertIsNotNone(self.context.pending)

    async def test_a_streamed_result_that_differs_from_the_tools(self):
        async def script(driver):
            await driver.init()
            proposal = await driver.evaluate_and_propose(await driver.gather())
            await driver.ok(SAVE, proposal, streamed_text='{"ok": true}')
            driver.result()

        await self.expect_unverified(script, "LEDGER_ENTRY_NOT_IN_STREAM")

    async def test_evidence_that_the_sdk_never_showed(self):
        async def script(driver):
            await driver.init()
            await driver.save()
            driver.context.ledger.record(
                ARTICLE, "EX-202", EvidenceSource.IN_PROCESS_HANDLER,
                output_digest="0" * 64,
            )
            driver.result()

        await self.expect_unverified(script, "LEDGER_ENTRY_NOT_IN_STREAM")

    async def test_an_unauthorized_tool_that_succeeded(self):
        async def script(driver):
            await driver.init()
            await driver.save()
            driver.assistant(
                [{"type": "tool_use", "id": "toolu_x", "name": "Bash", "input": {}}]
            )
            driver.tool_result(
                "toolu_x", [{"type": "text", "text": '{"ok": true}'}], False
            )
            driver.result()

        await self.expect_unverified(script, "UNAUTHORIZED_TOOL_SUCCEEDED")

    async def test_missing_evidence_means_no_proposal(self):
        async def script(driver):
            await driver.init()
            digest = (await driver.ok(INBOX_READ_TOOL, driver.claim))["claim_digest"]
            error, failed = await driver.call(
                review_tool("evaluate_claim"),
                {**driver.claim, "claim_digest": digest, "facts": driver.case.facts},
            )
            assert failed and error["error"]["code"] == "EVIDENCE_REQUIRED", error
            driver.result()

        outcome = await self.run_script(script)
        self.assert_not_published(outcome, RunStatus.NO_DECISION)

    async def test_an_unexpected_init_stops_the_run(self):
        async def script(driver):
            await driver.init(tools=["Bash"])
            await asyncio.Event().wait()

        outcome = await self.expect_unverified(script, "INIT_TOOLS_DIFFER")
        self.assertEqual(self.cli.interrupts, 1)
        self.assertIn("RUN_STOPPED", outcome.report.problems)

    async def test_after_a_problem_no_further_tool_runs(self):
        seen = {}

        async def script(driver):
            await driver.init()
            await driver.ok(INBOX_READ_TOOL, driver.claim)
            # A result for a call the stream never showed: the host stops.
            driver.tool_result("toolu_unknown", [{"type": "text", "text": "x"}], True)
            while not driver.cli.interrupts:
                await asyncio.sleep(0.01)
            seen["next"] = await driver.call(ARTICLE, {"article_id": "EX-201"})
            driver.result()

        with mock.patch.object(agent, "WIND_DOWN_SECONDS", 20):
            await self.expect_unverified(script, "RESULT_WITHOUT_TOOL_USE")
        reason, refused = seen["next"]
        self.assertTrue(refused)
        self.assertIn("RUN_COMPROMISED", reason)

    async def test_a_stream_without_a_result(self):
        async def script(driver):
            await driver.init()
            await driver.save()
            driver.cli.end_stream()

        outcome = await self.expect_unverified(script, "RESULT_MESSAGE_COUNT")
        self.assertIsNone(outcome.usage)

    async def test_an_unknown_cost(self):
        await self.expect_unverified(ending_with(total_cost_usd=None), "COST_UNKNOWN")

    async def test_another_session(self):
        await self.expect_unverified(
            ending_with(session_id="other"), "RESULT_SESSION_DIFFERS"
        )

    async def test_an_audit_log_that_cannot_record_the_verdict(self):
        async def script(driver):
            await driver.init()
            await driver.save()
            log = driver.context.paths.audit / f"{driver.context.claim_id}.jsonl"
            log.unlink()
            log.mkdir()
            driver.result()

        outcome = await self.run_script(script)
        self.assert_not_published(outcome, RunStatus.UNVERIFIED)
        self.assertIn("AUDIT_FAILED", outcome.report.problems)


class LimitAndFailureTests(LoopCase):
    async def test_the_turn_limit(self):
        outcome = await self.run_script(
            ending_with(subtype="error_max_turns", is_error=True, num_turns=21)
        )
        self.assert_not_published(outcome, RunStatus.LIMIT_REACHED)
        self.assertEqual(outcome.details, ("turn limit",))
        self.assertEqual(outcome.usage.num_turns, 21)

    async def test_the_budget_limit(self):
        outcome = await self.run_script(
            ending_with(subtype="error_max_budget_usd", is_error=True)
        )
        self.assert_not_published(outcome, RunStatus.LIMIT_REACHED)
        self.assertEqual(outcome.details, ("budget limit",))

    async def test_a_successful_result_above_the_budget(self):
        outcome = await self.run_script(ending_with(total_cost_usd=1.01))
        self.assert_not_published(outcome, RunStatus.LIMIT_REACHED)
        self.assertEqual(outcome.usage.total_cost_usd, 1.01)

    async def test_the_rejected_save_limit(self):
        async def script(driver):
            await driver.init()
            proposal = await driver.evaluate_and_propose(await driver.gather())
            for _ in range(MAX_REJECTED_SAVES):
                await driver.call(SAVE, {**proposal, "approved_amount_usd": "1.00"})
            error, failed = await driver.call(SAVE, proposal)
            assert failed and error["error"]["code"] == "SAVE_LIMIT", error
            driver.result()

        outcome = await self.run_script(script)
        self.assert_not_published(outcome, RunStatus.NO_DECISION)

    async def test_no_decision(self):
        outcome = await self.run_script(no_decision)
        self.assert_not_published(outcome, RunStatus.NO_DECISION)

    async def test_an_api_error_on_a_message(self):
        async def script(driver):
            await driver.init()
            driver.assistant([], error="authentication_failed")
            driver.result(subtype="success", is_error=True, api_error_status=401)

        outcome = await self.run_script(script)
        self.assert_not_published(outcome, RunStatus.SDK_ERROR)
        self.assertIn("API error: authentication_failed", outcome.details)

    async def test_an_error_result(self):
        outcome = await self.run_script(
            ending_with(is_error=True, api_error_status=529, result="private text")
        )
        self.assert_not_published(outcome, RunStatus.SDK_ERROR)
        self.assertIn("HTTP status: 529", outcome.details)
        self.assertNotIn("private", " ".join(outcome.details))

    async def test_a_reported_word_is_sanitized(self):
        outcome = await self.run_script(
            ending_with(subtype="odd\nPrivate Text", is_error=True)
        )
        self.assert_not_published(outcome, RunStatus.SDK_ERROR)
        self.assertEqual(outcome.details, ("result: unrecognized",))

    async def test_a_refused_connection(self):
        outcome = await self.run_script(good_run, initialize_response={})
        self.assert_not_published(outcome, RunStatus.SDK_ERROR)
        self.assertIn("error type: CLIConnectionError", outcome.details)
        self.assertEqual(self.cli.prompts, [])

    async def test_a_cli_that_crashes_mid_run(self):
        async def script(driver):
            await driver.init()
            await driver.save()
            driver.cli.emit({"type": "assistant"})  # cannot be parsed

        outcome = await self.run_script(script)
        self.assert_not_published(outcome, RunStatus.SDK_ERROR)
        self.assertIn("error type: MessageParseError", outcome.details)

    def test_process_errors_keep_only_the_exit_code(self):
        error = ProcessError("failed", exit_code=3, stderr="sk-ant-private")
        self.assertEqual(
            agent._describe_error(error),
            ["error type: ProcessError", "CLI exit code: 3"],
        )

    async def test_a_disconnect_that_fails_blocks_publication(self):
        real = agent.ClaudeSDKClient.disconnect

        async def failing(client):
            await real(client)
            raise RuntimeError("private")

        with mock.patch.object(agent.ClaudeSDKClient, "disconnect", failing):
            outcome = await self.run_script(good_run)
        self.assert_not_published(outcome, RunStatus.SDK_ERROR)
        self.assertIn("disconnect failed", outcome.details)


class TimeoutAndCancelTests(LoopCase):
    async def test_a_run_that_exceeds_the_time_limit(self):
        outcome = await self.run_script(
            hang_after_proposal, limits={"timeout_seconds": 1},
            result_on_interrupt={
                "subtype": "error_during_execution", "is_error": True,
                "terminal_reason": "aborted_streaming",
            },
        )
        self.assert_not_published(outcome, RunStatus.TIMED_OUT)
        self.assertIsNotNone(self.context.pending)
        self.assertEqual(self.cli.interrupts, 1)
        self.assertIn("RUN_TIMED_OUT", outcome.report.problems)
        # The usage the CLI reported while winding down.
        self.assertEqual(outcome.usage.total_cost_usd, 0.0123)
        self.assertIn("halted", self.audit_events())

    async def test_a_success_reported_after_the_time_limit_is_not_published(self):
        outcome = await self.run_script(
            hang_after_proposal, limits={"timeout_seconds": 1},
            result_on_interrupt={},
        )
        self.assert_not_published(outcome, RunStatus.TIMED_OUT)

    async def test_winding_down_is_bounded(self):
        with mock.patch.object(agent, "WIND_DOWN_SECONDS", 0.2):
            outcome = await self.run_script(
                hang_after_proposal, limits={"timeout_seconds": 1},
                answer_interrupt=False,
            )
        self.assert_not_published(outcome, RunStatus.TIMED_OUT)
        self.assertIsNone(outcome.usage)

    async def test_the_time_limit_covers_connecting(self):
        class Silent(ScriptedCli):
            async def write(self, data):
                pass  # never answers initialize

        self.cli = Silent(self.context, self.case, good_run)
        outcome = await asyncio.wait_for(
            run_review(
                self.context, settings(timeout_seconds=1),
                transport=self.cli, environ={},
            ),
            30,
        )
        self.assert_not_published(outcome, RunStatus.TIMED_OUT)

    async def test_cancellation_after_a_proposal(self):
        cancel = CancelRequest()

        async def script(driver):
            await driver.init()
            await driver.save()
            cancel.cancel()
            await asyncio.Event().wait()

        with mock.patch.object(agent, "WIND_DOWN_SECONDS", 0.5):
            outcome = await self.run_script(script, cancel=cancel)
        self.assert_not_published(outcome, RunStatus.CANCELLED)
        self.assertEqual(self.cli.interrupts, 1)
        self.assertIn("RUN_CANCELLED", outcome.report.problems)

    async def test_cancellation_that_arrives_with_the_result(self):
        cancel = CancelRequest()

        async def script(driver):
            await driver.init()
            await driver.save()
            driver.result()
            cancel.requested = True  # too late to stop the stream

        outcome = await self.run_script(script, cancel=cancel)
        self.assert_not_published(outcome, RunStatus.CANCELLED)

    async def test_cancellation_just_before_publication(self):
        cancel = CancelRequest()
        real = agent.RunMonitor.verify

        def verify_then_cancel(monitor):
            report = real(monitor)
            cancel.cancel()
            return report

        with mock.patch.object(agent.RunMonitor, "verify", verify_then_cancel):
            outcome = await self.run_script(good_run, cancel=cancel)
        self.assert_not_published(outcome, RunStatus.CANCELLED)

    async def test_cancellation_between_classification_and_the_write(self):
        """Reachable by a signal only: after the run was cleared to publish."""
        cancel = CancelRequest()
        real = agent._classify

        def classify_then_cancel(*args, **kwargs):
            verdict = real(*args, **kwargs)
            cancel.cancel()
            return verdict

        with mock.patch.object(agent, "_classify", classify_then_cancel):
            outcome = await self.run_script(good_run, cancel=cancel)
        self.assert_not_published(outcome, RunStatus.CANCELLED)

    async def test_cancellation_before_the_start_sends_nothing(self):
        cancel = CancelRequest()
        cancel.cancel()
        outcome = await self.run_script(good_run, cancel=cancel)
        self.assertIs(outcome.status, RunStatus.CANCELLED)
        self.assertEqual(self.cli.prompts, [])
        self.assertEqual(self.published_files(), {})

    async def test_the_task_itself_being_cancelled(self):
        reached = asyncio.Event()

        async def script(driver):
            await driver.init()
            await driver.save()
            reached.set()
            await asyncio.Event().wait()

        self.cli = ScriptedCli(self.context, self.case, script)
        task = asyncio.create_task(
            run_review(self.context, settings(), transport=self.cli, environ={})
        )
        await asyncio.wait_for(reached.wait(), 30)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.cli.closed)
        self.assertEqual(self.published_files(), {})
        self.assertEqual(self.status(), "not reviewed")


class EarlierDecisionTests(LoopCase):
    async def publish_first(self):
        outcome = await self.run_script(good_run)
        self.assertIs(outcome.status, RunStatus.PUBLISHED, outcome)
        before = self.published_files()
        self.context = ReviewContext.start(self.paths, self.claim_id)
        self.assertEqual(self.context.expected_revision, 1)
        return before

    async def test_failed_runs_keep_the_earlier_decision(self):
        before = await self.publish_first()
        cases = (
            (RunStatus.UNVERIFIED, ending_with(total_cost_usd=None), {}),
            (RunStatus.LIMIT_REACHED,
             ending_with(subtype="error_max_turns", is_error=True), {}),
            (RunStatus.SDK_ERROR, ending_with(is_error=True), {}),
            (RunStatus.NO_DECISION, no_decision, {}),
            (RunStatus.TIMED_OUT, hang_after_proposal,
             {"limits": {"timeout_seconds": 1}, "result_on_interrupt": {}}),
        )
        for status, script, options in cases:
            with self.subTest(status=status):
                self.context = ReviewContext.start(self.paths, self.claim_id)
                outcome = await self.run_script(script, **options)
                self.assert_not_published(outcome, status, before)

    async def test_a_later_verified_run_adds_a_revision(self):
        await self.publish_first()
        outcome = await self.run_script(good_run)
        self.assertEqual(outcome.published.revision, 2)
        self.assertEqual(self.status(), "reviewed: approve")

    async def test_another_writer_during_the_run(self):
        async def script(driver):
            await driver.init()
            await driver.save()
            self.save(self.case)  # another process publishes first
            self.other = self.published_files()
            driver.result()

        outcome = await self.run_script(script)
        self.assertIs(outcome.status, RunStatus.NOT_PUBLISHED, outcome)
        self.assertEqual(outcome.details, ("REVISION_CONFLICT",))
        self.assertEqual(self.published_files(), self.other)
        self.assertEqual(self.audit_events()[-1], "publish_failed")

    async def test_a_claim_that_changed_before_publication(self):
        before = await self.publish_first()

        async def script(driver):
            await driver.init()
            await driver.save()
            path = self.inbox / f"{self.claim_id}.json"
            path.write_text(
                path.read_text("utf-8").replace("Bistro 44", "Bistro 45"), "utf-8"
            )
            driver.result()

        outcome = await self.run_script(script)
        self.assertEqual(outcome.details, ("CLAIM_CHANGED",))
        self.assert_not_published(outcome, RunStatus.NOT_PUBLISHED, before)

    async def test_a_deliverable_that_cannot_be_written(self):
        before = await self.publish_first()
        with mock.patch.object(
            storage, "replace_file_atomically", side_effect=OSError(28, "No space")
        ):
            outcome = await self.run_script(good_run)
        self.assertEqual(outcome.details, ("WRITE_FAILED",))
        self.assert_not_published(outcome, RunStatus.NOT_PUBLISHED, before)

    async def test_cancelling_during_the_write_is_too_late(self):
        cancel = CancelRequest()
        real, seen = storage.replace_file_atomically, []

        def replace(path, text):
            seen.append(cancel.committing)
            real(path, text)

        with mock.patch.object(storage, "replace_file_atomically", replace):
            outcome = await self.run_script(good_run, cancel=cancel)
        self.assertEqual(seen, [True])
        self.assertFalse(cancel.committing)
        self.assertIs(outcome.status, RunStatus.PUBLISHED)


if __name__ == "__main__":
    unittest.main()
