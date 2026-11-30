"""The ``review`` command. Offline: ``--check``, or a scripted **fake** CLI.

The real bundled CLI is never started (see ``forbid_real_cli``).
"""

import asyncio
import contextlib
import io
import os
import signal
import subprocess
import sys
import unittest
from unittest import mock

from claude_agent_sdk import ClaudeSDKClient

from expense_reviewer import agent, config, review_cli
from expense_reviewer.agent import CancelRequest, RunStatus
from expense_reviewer.config import PROJECT_ROOT
from expense_reviewer.review_context import ReviewContext
from expense_reviewer.storage import ClaimStore
from tests.fake_cli import (
    ScriptedCli,
    ending_with,
    forbid_real_cli,
    good_run,
    hang_after_proposal,
    no_decision,
)
from tests.gate_helpers import GateTestCase
from tests.sdk_helpers import FAKE_KEY, MODEL
from tests.test_agent_config import environment
from tests.test_application import data_hashes

CLAIM = "CLM-3001"
REAL_ENVIRONMENT = dict(os.environ)


class ReviewCommandCase(GateTestCase):
    def setUp(self):
        super().setUp()
        forbid_real_cli(self)
        self.case = self.sample(CLAIM)  # stores the claim
        self.use_environment(environment())
        # Never the developer's own .env file.
        self.patch(config, "ENV_FILE", self.root / "no.env")
        self.clis = []
        self.contexts = []
        real_start = ReviewContext.start.__func__

        def start(cls, *args, **kwargs):
            self.contexts.append(real_start(cls, *args, **kwargs))
            return self.contexts[-1]

        self.patch(ReviewContext, "start", classmethod(start))

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use_environment(self, values):
        patcher = mock.patch.dict("os.environ", values, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def play(self, script, **options):
        def factory():
            self.clis.append(
                ScriptedCli(self.contexts[-1], self.case, script, **options)
            )
            return self.clis[-1]

        self.patch(review_cli, "transport_factory", factory)

    def no_sdk(self):
        """Fail if a client connects or a transport is even asked for."""
        self.patch(
            ClaudeSDKClient, "connect",
            mock.Mock(side_effect=AssertionError("the SDK was started")),
        )
        self.patch(
            review_cli, "transport_factory",
            mock.Mock(side_effect=AssertionError("a run was started")),
        )

    def review(self, *extra, claim=CLAIM):
        return self.run_cli("review", claim, *extra)

    def status(self):
        return ClaimStore(self.paths).review_status(CLAIM)


class OfflineCheckTests(ReviewCommandCase):
    def setUp(self):
        super().setUp()
        self.no_sdk()

    def test_a_valid_configuration(self):
        before = data_hashes()
        code, out, err = self.review("--check")
        self.assertEqual((code, err), (0, ""))
        for expected in (
            "OFFLINE CHECK", "not a review", "no model request was made", MODEL,
            "Turn limit:        20", "USD 1.50", "300 seconds",
            "inbox, review", "does not show",
        ):
            self.assertIn(expected, out)
        self.assertNotIn(FAKE_KEY, out)
        self.assertNotIn("REVIEWED", out)
        self.assertEqual(self.status(), "not reviewed")
        self.assertFalse(self.paths.outbox.exists())
        self.assertFalse(self.paths.audit.exists())
        self.assertEqual(data_hashes(), before)

    def test_each_missing_setting(self):
        for name in environment():
            with self.subTest(name=name):
                self.use_environment(environment(**{name: ""}))
                code, _, err = self.review("--check")
                self.assertEqual(code, review_cli.EXIT_CONFIG)
                self.assertIn(name, err)
                self.assertNotIn(FAKE_KEY, err)

    def test_no_settings_at_all_for_a_live_review(self):
        self.use_environment({})
        code, out, err = self.review()
        self.assertEqual((code, out), (review_cli.EXIT_CONFIG, ""))
        for name in environment():
            self.assertIn(name, err)

    def test_unsafe_settings(self):
        for changes in (
            {"REVIEW_TIMEOUT_SECONDS": "0"},
            {"ANTHROPIC_BASE_URL": "https://example.invalid"},
            {"CLAUDE_CODE_OAUTH_TOKEN": "secret-token"},
        ):
            for extra in (("--check",), ()):
                with self.subTest(changes=changes, extra=extra):
                    self.use_environment(environment(**changes))
                    code, _, err = self.review(*extra)
                    self.assertEqual(code, review_cli.EXIT_CONFIG)
                    self.assertNotIn("secret-token", err)

    def test_claim_problems_stop_before_the_sdk(self):
        self.write("runtime/inbox/CLM-TEST-0009.json", "{")
        for claim in ("../x", "nonsense", "CLM-TEST-0404", "CLM-TEST-0009"):
            for extra in (("--check",), ()):
                with self.subTest(claim=claim, extra=extra):
                    code, _, err = self.review(*extra, claim=claim)
                    self.assertEqual(code, review_cli.EXIT_CLAIM, err)

    def test_an_inconsistent_decision_stops_before_the_sdk(self):
        self.write(f"runtime/outbox/{CLAIM}.json", "{}")
        for extra in (("--check",), ()):
            code, _, err = self.review(*extra)
            self.assertEqual(code, review_cli.EXIT_CLAIM)
            self.assertIn("DECISION_INCONSISTENT", err)

    def test_unusable_reference_data(self):
        with mock.patch.object(
            agent, "load_policy_index", side_effect=OSError("private path")
        ):
            for extra in (("--check",), ()):
                code, out, err = self.review(*extra)
                self.assertEqual(code, review_cli.EXIT_CONFIG)
                self.assertNotIn("private", out + err)
                self.assertNotIn("LIVE REVIEW", out)

    def test_in_a_separate_process(self):
        """The real entry point. Only ever with --check, which cannot start a run."""
        clean = {
            name: value
            for name, value in REAL_ENVIRONMENT.items()
            if not name.upper().startswith(("ANTHROPIC_", "CLAUDE", "REVIEW_"))
        }
        # What ``python -m expense_reviewer`` does, after pointing the child away
        # from the developer's .env: a patch in this process does not reach it.
        entry = (
            "import pathlib, runpy, sys\n"
            "from expense_reviewer import config\n"
            "config.ENV_FILE = pathlib.Path(sys.argv.pop(1))\n"
            "runpy.run_module('expense_reviewer', run_name='__main__')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", entry, str(self.root / "no.env"),
             "--runtime-dir", str(self.runtime), "review", CLAIM, "--check"],
            cwd=PROJECT_ROOT, env={**clean, **environment()},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""), result.stdout)
        self.assertIn("OFFLINE CHECK", result.stdout)
        self.assertNotIn(FAKE_KEY, result.stdout)
        self.assertFalse(self.paths.outbox.exists() or self.paths.audit.exists())


class LiveCommandTests(ReviewCommandCase):
    """The non-``--check`` path with the fake CLI. Nothing here is live."""

    def test_a_verified_review(self):
        before = data_hashes()
        self.play(good_run)
        code, out, err = self.review()
        self.assertEqual((code, err), (0, ""), out)
        for expected in (
            "LIVE REVIEW", "Tool trace", "review.save_decision", ": ok",
            "REVIEWED. Verified decision published (revision 1).",
            "nothing has been paid or sent", "Decision:        approve",
            "Approved amount: USD 198.00", "Escalate to:     none",
            "Policy refs:     EX-201", "  | Hi Daniel,", "  | Finance Operations",
            "Execution metadata", "Turns:          9",
            "Estimated cost: USD 0.0123", "input_tokens: 1200",
        ):
            self.assertIn(expected, out)
        self.assertNotIn(FAKE_KEY, out)
        self.assertEqual(self.status(), "reviewed: approve")
        _, listed, _ = self.run_cli("list")
        self.assertIn("reviewed: approve", listed)
        self.assertEqual(data_hashes(), before)

    def test_the_decision_shown_is_not_what_the_model_said(self):
        async def script(driver):
            await driver.init()
            await driver.save()
            driver.assistant([{"type": "text", "text": "Approved USD 999999.00!"}])
            driver.result(result="Approved USD 999999.00!")

        self.play(script)
        code, out, _ = self.review()
        self.assertEqual(code, 0)
        self.assertNotIn("999999", out)
        self.assertIn("USD 198.00", out)

    def assert_failure(self, expected_code, status, script, **options):
        self.play(script, **options)
        code, out, err = self.review()
        self.assertEqual(code, expected_code, out + err)
        self.assertIn(f"NOT REVIEWED: {status.value}.", out)
        self.assertIn("published no decision", out)
        self.assertIn("Nothing was retried.", out)
        for hidden in ("REVIEWED. Verified", "Approved amount", "Finance Operations",
                       "198.00", FAKE_KEY, "Traceback"):
            self.assertNotIn(hidden, out + err)
        self.assertEqual(self.status(), "not reviewed")
        self.assertIn("Claim status now: not reviewed", out)
        self.assertEqual(len(self.clis), 1)
        return out

    def test_no_decision(self):
        self.assert_failure(5, RunStatus.NO_DECISION, no_decision)

    def test_unverified(self):
        out = self.assert_failure(
            6, RunStatus.UNVERIFIED, ending_with(total_cost_usd=None)
        )
        self.assertIn("COST_UNKNOWN", out)
        self.assertIn("Estimated cost: not reported", out)

    def test_a_plugin_at_init_stops_the_run_and_is_described_safely(self):
        """**Synthetic** plugin entries and wind-down result. The fake CLI does
        nothing after ``init``: the host interrupts as soon as it sees it."""

        async def with_plugins(driver):
            await driver.init(
                plugins=[
                    {
                        "name": "cc-plugin-privacy",
                        "path": "C:/Users/someone/private-path",
                        "source": "cc-plugin-privacy@builtin",
                    },
                    {
                        "name": "personal-plugin-name",
                        "path": FAKE_KEY,
                        "source": "personal-plugin-name@personal-market",
                    },
                ]
            )

        # If the host did not stop at ``init``, fail soon rather than wait.
        self.use_environment(environment(REVIEW_TIMEOUT_SECONDS="15"))
        self.play(
            with_plugins,
            result_on_interrupt={
                "subtype": "error_during_execution",
                "is_error": True,
                "total_cost_usd": 0,
            },
        )
        code, out, err = self.review()
        self.assertEqual(code, review_cli.EXIT_SDK)
        for expected in (
            "INIT_PLUGINS_PRESENT, RUN_DID_NOT_SUCCEED, RUN_STOPPED",
            "Init diagnostic: plugins field: list of 2",
            "Init diagnostic: plugin 1: cc-plugin-privacy@builtin",
            "Init diagnostic: plugin 2: other origin (name not shown)",
            "published no decision",
        ):
            self.assertIn(expected, out)
        for private in ("personal", "private-path", "someone", FAKE_KEY):
            self.assertNotIn(private, out + err)
        self.assertEqual(self.clis[0].interrupts, 1)
        self.assertEqual(list(self.paths.outbox.rglob("*.json")), [])

    def test_limit(self):
        out = self.assert_failure(
            7, RunStatus.LIMIT_REACHED,
            ending_with(subtype="error_max_turns", is_error=True),
        )
        self.assertIn("turn limit", out)

    def test_timeout_without_usage(self):
        self.use_environment(environment(REVIEW_TIMEOUT_SECONDS="1"))
        with mock.patch.object(agent, "WIND_DOWN_SECONDS", 0.2):
            out = self.assert_failure(
                8, RunStatus.TIMED_OUT, hang_after_proposal, answer_interrupt=False
            )
        self.assertIn("not reported (no single result message)", out)
        self.assertNotIn("Estimated cost: USD", out)

    def test_sdk_error(self):
        out = self.assert_failure(
            9, RunStatus.SDK_ERROR, ending_with(is_error=True, api_error_status=529)
        )
        self.assertIn("HTTP status: 529", out)

    def test_not_published(self):
        with mock.patch(
            "expense_reviewer.storage.replace_file_atomically",
            side_effect=OSError(28, "No space left"),
        ):
            out = self.assert_failure(10, RunStatus.NOT_PUBLISHED, good_run)
        self.assertIn("WRITE_FAILED", out)

    def test_ctrl_c_during_a_run(self):
        async def script(driver):
            await driver.init()
            await driver.save()
            signal.raise_signal(signal.SIGINT)
            await asyncio.Event().wait()

        previous = signal.getsignal(signal.SIGINT)
        with mock.patch.object(agent, "WIND_DOWN_SECONDS", 0.3):
            self.assert_failure(130, RunStatus.CANCELLED, script)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)

    def test_every_unsuccessful_status_has_its_own_exit_code(self):
        self.assertEqual(set(review_cli.EXIT_CODES), set(RunStatus))
        codes = list(review_cli.EXIT_CODES.values())
        failures = [c for c in codes if c != 0]
        self.assertEqual(len(set(failures)), len(failures))
        self.assertNotIn(review_cli.EXIT_SESSION, codes)
        self.assertEqual(
            [s for s, c in review_cli.EXIT_CODES.items() if c == 0],
            [RunStatus.PUBLISHED, RunStatus.ANSWERED],
        )

    def test_an_unexpected_failure_shows_only_its_type(self):
        with mock.patch.object(
            review_cli, "run_review", side_effect=RuntimeError("private detail")
        ):
            code, out, err = self.review()
        self.assertEqual(code, 1)
        self.assertIn("RuntimeError", err)
        self.assertNotIn("private", out + err)

    def test_a_failed_review_keeps_the_earlier_decision(self):
        self.play(good_run)
        self.assertEqual(self.review()[0], 0)
        first = (self.paths.outbox / f"{CLAIM}.json").read_bytes()
        self.play(ending_with(is_error=True))
        code, out, _ = self.review()
        self.assertEqual(code, 9)
        self.assertIn("Existing decision: revision 1", out)
        self.assertIn("Any earlier decision file is unchanged", out)
        self.assertIn("Claim status now: reviewed: approve", out)
        self.assertEqual((self.paths.outbox / f"{CLAIM}.json").read_bytes(), first)


class CtrlCHandlerTests(unittest.TestCase):
    def press(self):
        signal.raise_signal(signal.SIGINT)

    def quietly(self):
        return mock.patch.object(review_cli.os, "write")

    def test_the_first_press_cancels_and_the_second_forces(self):
        cancel = CancelRequest()
        with self.quietly(), review_cli.ctrl_c(cancel):
            self.press()
            self.assertTrue(cancel.requested)
            with self.assertRaises(KeyboardInterrupt):
                self.press()

    def test_presses_while_publishing_are_ignored(self):
        cancel = CancelRequest()
        cancel.committing = True
        with self.quietly(), review_cli.ctrl_c(cancel):
            self.press()
            self.press()
        self.assertFalse(cancel.requested)


class HelpTests(unittest.TestCase):
    def test_review_is_listed_with_its_cost_warning(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            from expense_reviewer.cli import main

            main(["--help"])
        self.assertIn("review", out.getvalue())
        self.assertIn("cost money", " ".join(out.getvalue().split()))


if __name__ == "__main__":
    unittest.main()
