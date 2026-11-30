"""The ``chat`` command. Offline, or with the **fake** CLI and synthetic sessions."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

from expense_reviewer import config, review_cli, sessions
from expense_reviewer.config import PROJECT_ROOT
from expense_reviewer.review_context import ReviewContext, TurnMode
from tests.fake_cli import ScriptedCli, ending_with, good_run
from tests.followup_helpers import NEW_INFORMATION, SAVED, answering, reevaluate
from tests.sdk_helpers import FAKE_KEY, MODEL, settings
from tests.test_agent_config import environment
from tests.test_application import data_hashes
from tests.test_review_cli import CLAIM, REAL_ENVIRONMENT, ReviewCommandCase

ANSWER = "It is recommended for approval under EX-201."


class ChatCase(ReviewCommandCase):
    """CLM-3001 reviewed through the command line, with a synthetic transcript."""

    def setUp(self):
        super().setUp()
        self.review_once()

    def review_once(self):
        self.play(good_run, persist={"parent": None})
        code, out, err = self.review()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("Follow-up session saved", out)
        self.origin = self.record().session_id
        self.clis.clear()

    def record(self):
        return sessions.load_record(self.paths, CLAIM)

    def turns(self, *scripts):
        """Each live turn plays the next script, forking the recorded session."""
        waiting = list(scripts)

        def factory():
            context = self.contexts[-1]
            cli = ScriptedCli(
                context, self.case, waiting.pop(0),
                persist={"parent": self.record().session_id},
            )
            self.clis.append(cli)
            return cli

        self.patch(review_cli, "transport_factory", factory)

    def chat(self, *lines, extra=()):
        return self.run_cli("chat", CLAIM, *extra, answers=[*lines, EOFError])

    def decision_bytes(self):
        return (self.paths.outbox / f"{CLAIM}.json").read_bytes()


class OfflineTests(ChatCase):
    def setUp(self):
        super().setUp()
        self.no_sdk()

    def test_a_check_makes_no_request_and_writes_no_record(self):
        before = self.record().model_dump()
        code, out, err = self.chat(extra=["--check"])
        self.assertEqual((code, err), (0, ""), out)
        for expected in ("OFFLINE CHECK", "model request was made", self.origin,
                         "revision 1: approve", "does not show that"):
            self.assertIn(expected, out)
        self.assertNotIn(FAKE_KEY, out)
        self.assertEqual(self.record().model_dump(), before)

    def test_opening_and_free_commands_send_nothing(self):
        before = self.record()
        code, out, err = self.chat(
            "/help", "", "/status", "/unknown secret", "/status now",
            "/reevaluate", "x" * 2001, "/exit",
        )
        self.assertEqual((code, err), (0, ""), out)
        for expected in (
            "LIVE CHAT", "can consume API credits", "Limits per turn",
            "no total limit", self.origin, "Unknown command; nothing was sent",
            "takes no text", "already reflects", "Too long", "Chat ended.",
        ):
            self.assertIn(expected, out)
        self.assertEqual(self.record(), before)

    def test_the_end_of_input_and_ctrl_c_leave_the_chat(self):
        for ending in (EOFError, KeyboardInterrupt):
            code, out, _ = self.run_cli("chat", CLAIM, answers=[ending])
            self.assertEqual(code, 0)
            self.assertIn("Chat ended.", out)

    def test_a_missing_session_is_explained_and_nothing_starts(self):
        (self.paths.session_records / f"{CLAIM}.json").unlink()
        for extra in ((), ("--check",)):
            code, out, err = self.chat("Why?", extra=extra)
            self.assertEqual(code, review_cli.EXIT_SESSION)
            self.assertIn("SESSION_MISSING", err)
            self.assertIn("--adopt-review-session", err)
            self.assertIn("No new session was started", err)
            self.assertNotIn("LIVE CHAT", out)

    def test_a_missing_transcript(self):
        sessions.transcript_path(self.paths, self.origin).unlink()
        code, _, err = self.chat("Why?")
        self.assertEqual(code, review_cli.EXIT_SESSION)
        self.assertIn("TRANSCRIPT_MISSING", err)

    def test_adopting_is_explicit_and_announced(self):
        path = self.paths.session_records / f"{CLAIM}.json"
        path.unlink()
        flag = "--adopt-review-session"
        code, out, _ = self.chat(extra=[flag, "--check"])
        self.assertEqual(code, 0, out)
        self.assertIn("can be adopted", out)
        self.assertFalse(path.exists())
        code, out, _ = self.chat("/exit", extra=[flag])
        self.assertEqual(code, 0, out)
        self.assertIn("was adopted", out)
        self.assertEqual(
            (self.record().origin, self.record().session_id),
            ("adopted_from_review_record", self.origin),
        )

    def test_bad_ids_and_settings(self):
        code, _, _ = self.run_cli("chat", "../x")
        self.assertEqual(code, review_cli.EXIT_CLAIM)
        self.use_environment({})
        code, _, err = self.chat("Why?")
        self.assertEqual(code, review_cli.EXIT_CONFIG)
        self.assertIn("ANTHROPIC_API_KEY", err)
        self.use_environment(environment(ANTHROPIC_BASE_URL="https://x.invalid"))
        code, _, _ = self.chat("Why?")
        self.assertEqual(code, review_cli.EXIT_CONFIG)

    def test_help_warns_about_cost(self):
        from expense_reviewer.cli import main

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["--help"])
        text = " ".join(out.getvalue().split())
        self.assertIn("chat", text)
        self.assertIn("follow-up questions about a reviewed claim (live: can cost", text)


class AddTests(ChatCase):
    def setUp(self):
        super().setUp()
        self.no_sdk()
        self.file = self.paths.amendments / f"{CLAIM}.json"
        self.claim_file = self.inbox / f"{CLAIM}.json"

    def test_only_an_explicit_yes_records_it(self):
        for answer in ("", "y", "YES", "no", "yes please", EOFError,
                       KeyboardInterrupt):
            with self.subTest(answer=answer):
                code, out, _ = self.chat("/add The guests were two.", answer, "/exit")
                self.assertEqual(code, 0)
                self.assertIn("Not recorded.", out)
                self.assertFalse(self.file.exists())

    def test_the_text_is_shown_and_stored_exactly_with_its_provenance(self):
        claim_before, decision = self.claim_file.read_bytes(), self.decision_bytes()
        text = 'I have the receipt "R-1" – and approval ₹ PA-1234.'
        code, out, _ = self.chat(f"/add   {text}  ", "yes", "/status", "/exit")
        self.assertEqual(code, 0, out)
        for expected in (
            f'  "{text}"', "UNVERIFIED statement", "does not\nattach a receipt",
            "Recorded as S1", f"S1 (unverified, chat user", "does NOT reflect",
        ):
            self.assertIn(expected, out)
        content = json.loads(self.file.read_text("utf-8"))
        (entry,) = content["entries"]
        self.assertEqual(
            (entry["text"], entry["source"], entry["verified"],
             entry["session_id"], entry["decision_revision"]),
            (text, "chat_user", False, self.origin, 1),
        )
        self.assertEqual(self.claim_file.read_bytes(), claim_before)
        self.assertEqual(self.decision_bytes(), decision)
        self.assertEqual(self.record().session_id, self.origin)

    def test_text_that_could_not_be_shown_faithfully_is_refused(self):
        for text in ("", "a​b", "a\x1b[2Jb", "a b", "x" * 1001):
            with self.subTest(text=repr(text)[:20]):
                code, out, _ = self.chat(f"/add {text}", "/exit")
                self.assertIn("Not recorded:", out)
                self.assertFalse(self.file.exists())


class SupplementFileTests(ChatCase):
    def add(self, text=NEW_INFORMATION):
        self.chat(f"/add {text}", "yes", "/exit")
        return self.paths.amendments / f"{CLAIM}.json"

    def test_a_tampered_file_makes_the_claim_unusable(self):
        path = self.add()
        good = path.read_text("utf-8")
        for label, text in {
            "claimed verified": good.replace('"verified": false', '"verified": true'),
            "another source": good.replace("chat_user", "finance_record"),
            "another claim": good.replace(CLAIM, "CLM-3002", 1),
            "another original": re.sub(r'(_sha256": ")[0-9a-f]', r"\g<1>x", good),
            "extra key": good.replace("{", '{"receipt": "attached",', 1),
            "renumbered": good.replace('"S1"', '"S2"'),
            "not json": "{",
        }.items():
            with self.subTest(label=label):
                self.assertNotEqual(text, good)
                path.write_text(text, "utf-8")
                code, _, err = self.chat("Why?")
                self.assertEqual(code, review_cli.EXIT_SESSION, err)
                self.assertIn("CLAIM_UNREADABLE", err)

    def test_a_file_copied_to_another_claim_is_refused(self):
        path = self.add()
        self.sample("CLM-3002")
        target = path.with_name("CLM-3002.json")
        target.write_text(path.read_text("utf-8").replace(CLAIM, "CLM-3002"), "utf-8")
        from expense_reviewer.storage import ClaimStore, CorruptFile

        with self.assertRaises(CorruptFile):
            ClaimStore(self.paths).load("CLM-3002")

    def test_the_same_information_is_not_recorded_twice(self):
        self.add()
        _, _, err = self.chat(f"/add {NEW_INFORMATION}", "yes", "/exit")
        self.assertIn("already recorded", err)


class LiveChatTests(ChatCase):
    """The non-``--check`` path with the fake CLI. Nothing here is live."""

    def test_several_questions_with_traces_and_usage(self):
        before, decision = data_hashes(), self.decision_bytes()
        self.turns(answering(ANSWER), answering("The amount is USD 198.00."))
        code, out, err = self.chat("Why was it approved?", "How much?", "/exit")
        self.assertEqual((code, err), (0, ""), out)
        for expected in (
            "Tool trace", "review.get_saved_decision", f"  | {ANSWER}",
            "  | The amount is USD 198.00.", "No decision changed. Saved revision 1",
            "approved USD 198.00", "Estimated cost: USD 0.0123", "input_tokens: 1200",
            "Session cost so far: USD 0.0246", "Session cost so far: USD 0.0369",
        ):
            self.assertIn(expected, out)
        self.assertNotIn(FAKE_KEY, out)
        self.assertEqual(self.decision_bytes(), decision)
        self.assertEqual(data_hashes(), before)
        self.assertEqual(len(self.clis), 2)

    def test_a_failed_turn_is_not_retried_and_the_chat_goes_on(self):
        async def broken(driver):
            await driver.init()
            driver.result(is_error=True, result="Private partial text.")

        self.turns(broken, answering(ANSWER))
        decision = self.decision_bytes()
        code, out, _ = self.chat("Why?", "/status", "Why?", "/exit")
        self.assertEqual(code, 0, out)
        for expected in ("TURN NOT COMPLETED", "No new session replaced it",
                         "Nothing was retried.", f"  | {ANSWER}"):
            self.assertIn(expected, out)
        self.assertNotIn("Private partial", out)
        self.assertEqual(len(self.clis), 2)
        self.assertEqual(self.decision_bytes(), decision)

    def test_the_exit_code_is_that_of_the_last_live_turn(self):
        self.turns(answering("The amount has been paid."))
        code, out, _ = self.chat("Was it paid?", "/exit")
        self.assertEqual(code, review_cli.EXIT_WITHHELD, out)
        self.assertNotIn("has been paid", out)
        self.assertIn("PAYMENT_CLAIM", out)

    def test_ctrl_c_during_a_turn_cancels_only_that_turn(self):
        import asyncio
        import signal

        from expense_reviewer import agent

        async def interrupted(driver):
            await driver.init()
            signal.raise_signal(signal.SIGINT)
            await asyncio.Event().wait()

        self.turns(interrupted)
        with mock.patch.object(agent, "WIND_DOWN_SECONDS", 0.2), mock.patch.object(
            review_cli.os, "write"
        ):
            code, out, _ = self.chat("Why?", "/status", "/exit")
        self.assertEqual(code, review_cli.EXIT_CANCELLED, out)
        self.assertIn("the review was cancelled", out)
        self.assertIn("Verified turns:  1", out)

    def test_new_information_then_reevaluation(self):
        """CLM-3001 is already complete, so the decision stays the same; what
        changes is the revision, which records the information."""
        self.turns(reevaluate)
        code, out, err = self.chat(
            "/add The lunch started at noon.", "yes", "/reevaluate", "/status",
            "/exit",
        )
        self.assertEqual((code, err), (0, ""), out)
        for expected in (
            "REVIEWED. Verified decision published (revision 2).",
            "For the finance reviewer only", "unverified statements", "S1",
            "Verified turns:  2",
        ):
            self.assertIn(expected, out)
        self.assertEqual(self.record().decision_revision, 2)

    def test_a_failed_reevaluation_keeps_revision_1(self):
        async def failing(driver):
            await driver.init()
            await driver.save()
            driver.result(is_error=True)

        self.turns(failing)
        decision = self.decision_bytes()
        code, out, _ = self.chat(
            "/add The lunch started at noon.", "yes", "/reevaluate", "/exit"
        )
        self.assertEqual(code, review_cli.EXIT_SDK, out)
        self.assertIn("earlier verified decision stands", out)
        self.assertNotIn("REVIEWED. Verified", out)
        self.assertEqual(self.decision_bytes(), decision)
        self.assertEqual(self.record().session_id, self.origin)

    def test_the_session_is_checked_again_before_every_turn(self):
        transcript = sessions.transcript_path(self.paths, self.origin)
        self.turns()

        def lines():
            yield "/help"
            transcript.unlink()
            yield "Why?"

        feed = lines()
        with mock.patch("builtins.input", side_effect=lambda _prompt: next(feed)):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                from expense_reviewer.cli import main

                code = main(["--runtime-dir", str(self.runtime), "chat", CLAIM])
        self.assertEqual(code, review_cli.EXIT_SESSION)
        self.assertIn("TRANSCRIPT_MISSING", err.getvalue())
        self.assertEqual(self.clis, [])


class SeparateProcessTests(ReviewCommandCase):
    """A real restart of the application. The CLI and its memory are **simulated**:
    this is not evidence of a live SDK resume."""

    def start_process(self, *args, stdin=""):
        clean = {
            name: value
            for name, value in REAL_ENVIRONMENT.items()
            if not name.upper().startswith(("ANTHROPIC_", "CLAUDE", "REVIEW_"))
        }
        result = subprocess.run(
            [sys.executable, "-m", "tests.session_process",
             str(self.root / "no.env"), "--runtime-dir", str(self.runtime), *args],
            cwd=PROJECT_ROOT,
            env={**clean, **environment(), "PYTHONIOENCODING": "utf-8"},
            input=stdin, capture_output=True, text=True, encoding="utf-8",
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(FAKE_KEY, result.stdout + result.stderr)
        pid = int(re.search(r"PROCESS (\d+)", result.stdout).group(1))
        return pid, result.stdout

    def head(self):
        return sessions.load_record(self.paths, CLAIM)

    def test_the_session_is_restored_by_each_new_process(self):
        first, _ = self.start_process("review", CLAIM)
        origin = self.head().session_id
        decision = (self.paths.outbox / f"{CLAIM}.json").read_bytes()

        second, out = self.start_process(
            "chat", CLAIM,
            stdin="Remember: the code word is BLUE-HERON\nAnd again?\n/exit\n",
        )
        self.assertIn("No code word yet.", out)
        self.assertIn("You gave the code word BLUE-HERON.", out)
        middle = self.head().session_id

        third, out = self.start_process(
            "chat", CLAIM, stdin="What was the code word?\n/exit\n"
        )
        self.assertIn("You gave the code word BLUE-HERON.", out)
        self.assertIn(f"Session:         {middle}", out)

        self.assertEqual(len({first, second, third, os.getpid()}), 4)
        record = self.head()
        self.assertEqual(record.origin_session_id, origin)
        self.assertEqual(
            [t.kind for t in record.turns], ["review"] + ["informational"] * 3
        )
        self.assertEqual((self.paths.outbox / f"{CLAIM}.json").read_bytes(), decision)


if __name__ == "__main__":
    unittest.main()
