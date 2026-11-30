"""Session records, resume preconditions, adoption and resume options.

Offline. Transcripts are synthetic (``fake_cli.py``): nothing here shows that the
real CLI writes them this way or can resume them.
"""

import dataclasses
import json
import os
import shutil
import unittest
from decimal import Decimal
from unittest import mock

import claude_agent_sdk
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from expense_reviewer import config, sessions
from expense_reviewer.agent import RunStatus, build_options, validate_options
from expense_reviewer.config import ConfigError, Paths
from expense_reviewer.hooks import ALLOWED_TOOLS, ReviewHooks
from expense_reviewer.prompts import CHAT_SYSTEM_PROMPT, SYSTEM_PROMPT, review_prompt
from expense_reviewer.review_context import ReviewContext, TurnMode
from expense_reviewer.sessions import SessionError
from expense_reviewer.storage import ClaimStore
from tests.fake_cli import (
    ScriptedCli,
    ending_with,
    read_transcript,
    transcript_entries,
    write_transcript,
)
from tests.followup_helpers import CLAIM, FollowUpCase, incomplete_claim
from tests.sdk_helpers import FAKE_KEY, MODEL, settings

OTHER_CLAIM = "CLM-TEST-3002"
OTHER_SESSION = "11111111-1111-4111-8111-111111111111"


class SessionCase(FollowUpCase):
    def assert_refused(self, code, claim_id=CLAIM, **changes):
        with self.assertRaises(SessionError) as caught:
            sessions.open_session(self.paths, claim_id, settings(**changes))
        self.assertEqual(caught.exception.code, code, caught.exception.message)
        return caught.exception

    @property
    def record_file(self):
        return self.paths.session_records / f"{CLAIM}.json"

    def edit_record(self, **changes):
        content = json.loads(self.record_file.read_text("utf-8"))
        content.update(changes)
        self.record_file.write_text(json.dumps(content), "utf-8")


class PersistenceTests(SessionCase):
    async def test_a_verified_review_saves_the_session_the_sdk_reported(self):
        context, outcome = await self.review()
        self.assertEqual((outcome.status, outcome.session_problem),
                         (RunStatus.PUBLISHED, None))
        record = self.record()
        stamp = json.loads(
            (self.paths.reviews / CLAIM / "r1.json").read_text("utf-8")
        )["verification"]
        self.assertEqual(record.session_id, context.session_id)
        self.assertEqual(record.session_id, stamp["session_id"])
        self.assertEqual(record.origin_session_id, context.session_id)
        self.assertEqual(
            (record.claim_id, record.employee, record.model, record.origin),
            (CLAIM, "Daniel Okafor", MODEL, "review"),
        )
        self.assertEqual((record.decision_revision, record.reported_cost_usd),
                         (1, 0.0123))
        self.assertEqual(record.sdk_version, claude_agent_sdk.__version__)
        self.assertEqual([t.kind for t in record.turns], ["review"])
        session = self.open()
        self.assertEqual(session.revision, 1)
        self.assertFalse(session.claim_changed_since_decision)

    async def test_the_record_holds_no_evidence_secret_or_content(self):
        await self.review()
        text = self.record_file.read_text("utf-8")
        for absent in ("ledger", "evaluation", "proposal", "Bistro", "Lunch",
                       "reply", FAKE_KEY):
            self.assertNotIn(absent, text)

    async def test_the_transcript_path_is_where_the_sdk_looks(self):
        """The installed SDK's own reader finds the file at our derived path."""
        context, _ = await self.review()
        directory = str(self.paths.workspace.resolve())
        config_dir = str(self.paths.claude_config.resolve())
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": config_dir}):
            messages = claude_agent_sdk.get_session_messages(
                context.session_id, directory=directory
            )
        self.assertEqual([m.type for m in messages], ["user", "assistant"])
        self.assertEqual(messages[0].message["content"], review_prompt(CLAIM))

    async def test_without_a_transcript_the_review_stands_but_has_no_session(self):
        _, outcome = await self.review(persist=False)
        self.assertIs(outcome.status, RunStatus.PUBLISHED)
        self.assertEqual(outcome.session_problem, "TRANSCRIPT_MISSING")
        self.assertFalse(self.record_file.exists())
        self.assertEqual(ClaimStore(self.paths).review_status(CLAIM),
                         "reviewed: needs_info")
        self.assert_refused("SESSION_MISSING")

    async def test_a_failed_review_leaves_the_saved_session_alone(self):
        await self.review()
        before = self.record_file.read_bytes()
        context = ReviewContext.start(self.paths, CLAIM)
        cli = ScriptedCli(context, self.case, ending_with(is_error=True),
                          persist={"parent": None})
        from expense_reviewer.agent import run_review

        outcome = await run_review(context, settings(), transport=cli, environ={})
        self.assertIs(outcome.status, RunStatus.SDK_ERROR)
        self.assertEqual(self.record_file.read_bytes(), before)
        self.open()

    async def test_a_second_review_starts_a_new_session(self):
        first, _ = await self.review()
        second, _ = await self.review()
        record = self.record()
        self.assertNotEqual(first.session_id, second.session_id)
        self.assertEqual(
            (record.session_id, record.decision_revision), (second.session_id, 2)
        )


class RefusalTests(SessionCase):
    async def asyncSetUp(self):
        await self.review()
        self.head = self.record().session_id

    def test_a_missing_record_explains_what_to_do(self):
        self.record_file.unlink()
        error = self.assert_refused("SESSION_MISSING")
        self.assertIn("--adopt-review-session", error.hint)

    def test_corrupted_records(self):
        good = self.record_file.read_text("utf-8")
        for label, text in {
            "empty": "",
            "not json": "{",
            "a list": "[]",
            "unknown field": good.replace("{", '{"extra": 1,', 1),
            "wrong type": good.replace('"decision_revision": 1',
                                       '"decision_revision": "1"'),
            "not a session id": good.replace(self.head, "latest"),
            "flag-like id": good.replace(self.head, "--dangerously"),
        }.items():
            with self.subTest(label=label):
                self.record_file.write_text(text, "utf-8")
                self.assert_refused("SESSION_CORRUPT")

    def test_a_record_of_another_claim(self):
        ClaimStore(self.paths).save(incomplete_claim(id=OTHER_CLAIM))
        shutil.copy(self.record_file,
                    self.paths.session_records / f"{OTHER_CLAIM}.json")
        self.assert_refused("SESSION_CLAIM_MISMATCH", OTHER_CLAIM)

    async def test_another_claims_session_cannot_be_used(self):
        """Even a record edited to point at it: the transcript says whose it is."""
        ClaimStore(self.paths).save(incomplete_claim(id=OTHER_CLAIM))
        await self.review(OTHER_CLAIM)
        other = self.record(OTHER_CLAIM)
        self.edit_record(
            session_id=other.session_id, transcript_sha256=other.transcript_sha256
        )
        self.assert_refused("TRANSCRIPT_NOT_THIS_CLAIM")
        self.assertEqual(sessions.open_session(
            self.paths, OTHER_CLAIM, settings()).record.session_id, other.session_id)

    def test_a_missing_transcript(self):
        sessions.transcript_path(self.paths, self.head).unlink()
        self.assert_refused("TRANSCRIPT_MISSING")

    def test_corrupted_transcripts(self):
        path = sessions.transcript_path(self.paths, self.head)
        good = path.read_bytes()
        for label, content in {
            "empty": b"",
            "truncated": good[:-20],
            "not utf-8": b"\xff\xfe" + good,
            "not objects": b"[1]\n",
            "no assistant": good.split(b"\n")[0] + b"\n",
            "another session": good.replace(self.head.encode(),
                                            OTHER_SESSION.encode()),
        }.items():
            with self.subTest(label=label):
                path.write_bytes(content)
                self.assert_refused("TRANSCRIPT_CORRUPT")

    def test_a_transcript_that_gained_content_after_verification(self):
        path = sessions.transcript_path(self.paths, self.head)
        path.write_bytes(path.read_bytes() + b'{"type": "summary"}\n')
        self.assert_refused("TRANSCRIPT_CHANGED")

    def test_a_different_model(self):
        self.assert_refused("SESSION_MODEL_DIFFERS", model="claude-other-model-2")

    def test_moved_directories(self):
        moved = Paths(runtime_dir=self.root / "moved")
        shutil.copytree(self.runtime, moved.runtime_dir)
        with self.assertRaises(SessionError) as caught:
            sessions.open_session(moved, CLAIM, settings())
        self.assertEqual(caught.exception.code, "SESSION_LOCATION_CHANGED")

    def test_a_changed_claim(self):
        path = self.inbox / f"{CLAIM}.json"
        path.write_text(path.read_text("utf-8").replace("198.00", "199.00"), "utf-8")
        self.assert_refused("SESSION_CLAIM_CHANGED")

    def test_a_record_behind_the_current_decision(self):
        self.edit_record(decision_revision=2)
        self.assert_refused("SESSION_STALE")

    def test_a_decision_from_another_session(self):
        self.edit_record(decision_session_id=OTHER_SESSION)
        self.assert_refused("SESSION_STALE")

    def test_an_edited_decision(self):
        path = self.paths.outbox / f"{CLAIM}.json"
        path.write_text(path.read_text("utf-8") + " ", "utf-8")
        self.assert_refused("DECISION_UNUSABLE")


class AdoptionTests(SessionCase):
    """A verified review that has no session record, as one made before them."""

    async def asyncSetUp(self):
        context, _ = await self.review()
        self.origin = context.session_id
        self.record_file.unlink()

    def adopt(self, **options):
        return sessions.adopt_review_session(
            self.paths, CLAIM, settings(**options.pop("changes", {})), **options
        )

    def assert_not_adopted(self, code, **options):
        with self.assertRaises(SessionError) as caught:
            self.adopt(**options)
        self.assertEqual(caught.exception.code, code)
        self.assertFalse(self.record_file.exists())

    def test_it_uses_only_what_the_files_hold(self):
        record = self.adopt()
        self.assertEqual(record.session_id, self.origin)
        self.assertEqual(record.origin, "adopted_from_review_record")
        self.assertEqual((record.sdk_version, record.cli_version), (None, None))
        self.assertEqual(record.reported_cost_usd, 0.0123)
        self.assertEqual([t.kind for t in record.turns], ["adopted"])
        self.assertEqual(self.open().record, record)

    def test_a_check_writes_nothing(self):
        self.assertEqual(self.adopt(write=False).session_id, self.origin)
        self.assertFalse(self.record_file.exists())

    def test_without_the_transcript_nothing_is_invented(self):
        sessions.transcript_path(self.paths, self.origin).unlink()
        self.assert_not_adopted("TRANSCRIPT_MISSING")

    def test_another_claims_transcript_is_not_adopted(self):
        write_transcript(
            self.paths, self.origin,
            transcript_entries(self.origin, review_prompt(OTHER_CLAIM), "done"),
        )
        self.assert_not_adopted("TRANSCRIPT_NOT_THIS_CLAIM")

    def test_another_model(self):
        self.assert_not_adopted(
            "SESSION_MODEL_DIFFERS", changes={"model": "claude-other-model-2"}
        )

    def test_without_a_verified_decision(self):
        (self.paths.outbox / f"{CLAIM}.json").unlink()
        self.assert_not_adopted("DECISION_UNUSABLE")

    def test_a_usable_record_is_not_replaced(self):
        self.adopt()
        before = self.record_file.read_bytes()
        with self.assertRaises(SessionError) as caught:
            self.adopt()
        self.assertEqual(caught.exception.code, "ADOPT_NOT_NEEDED")
        self.assertEqual(self.record_file.read_bytes(), before)

    def test_a_corrupt_record_can_be_rebuilt(self):
        self.record_file.parent.mkdir(parents=True, exist_ok=True)
        self.record_file.write_text("{", "utf-8")
        self.assertEqual(self.adopt().session_id, self.origin)

    def test_other_problems_are_not_adopted_over(self):
        self.adopt()
        sessions.transcript_path(self.paths, self.origin).unlink()
        with self.assertRaises(SessionError) as caught:
            self.adopt()
        self.assertEqual(caught.exception.code, "TRANSCRIPT_MISSING")

    def test_a_changed_transcript_cannot_be_accepted_by_adopting(self):
        self.adopt()
        path = sessions.transcript_path(self.paths, self.origin)
        path.write_bytes(path.read_bytes() + b'{"type": "summary"}\n')
        before = self.record_file.read_bytes()
        with self.assertRaises(SessionError) as caught:
            self.adopt()
        self.assertEqual(caught.exception.code, "TRANSCRIPT_CHANGED")
        self.assertEqual(self.record_file.read_bytes(), before)


class ResumeOptionTests(SessionCase):
    """Real SDK code builds the CLI arguments; the CLI's use of them is not tested."""

    async def asyncSetUp(self):
        await self.review()
        self.head = self.record().session_id
        self.context = ReviewContext.start(self.paths, CLAIM, mode=TurnMode.QUESTION)
        self.hooks = ReviewHooks(self.context)
        self.options = build_options(
            settings(), self.hooks, environ={}, resume=self.head
        )

    @staticmethod
    def command(options):
        transport = SubprocessCLITransport(prompt="unused", options=options)
        transport._cli_path = options.cli_path
        return transport._build_command()

    def test_the_command_forks_the_verified_session(self):
        command = self.command(self.options)
        self.assertIn(f"--resume={self.head}", command)
        self.assertIn("--fork-session", command)
        self.assertIn(f"--session-id={self.context.session_id}", command)
        self.assertNotEqual(self.context.session_id, self.head)
        joined = " ".join(command)
        for forbidden in ("--continue", "--resume-session-at", "bypassPermissions",
                          "dangerously", "--plugin-dir", "--add-dir", FAKE_KEY):
            self.assertNotIn(forbidden, joined)

    def test_every_other_safeguard_is_the_same_as_for_a_review(self):
        context = ReviewContext.start(self.paths, CLAIM)
        review = build_options(settings(), ReviewHooks(context), environ={})
        resumed = self.options
        for name in (
            "model", "tools", "allowed_tools", "disallowed_tools", "permission_mode",
            "strict_mcp_config", "setting_sources", "settings", "skills", "plugins",
            "add_dirs", "extra_args", "verbatim_prompts", "max_turns",
            "max_budget_usd", "cwd", "cli_path", "env", "stderr", "fallback_model",
            "can_use_tool",
        ):
            with self.subTest(name=name):
                self.assertEqual(getattr(resumed, name), getattr(review, name))
        self.assertEqual(resumed.allowed_tools, list(ALLOWED_TOOLS))
        self.assertEqual(len(ALLOWED_TOOLS), 9)
        self.assertEqual(set(resumed.hooks), set(review.hooks))
        self.assertEqual(resumed.system_prompt, CHAT_SYSTEM_PROMPT)
        self.assertEqual(review.system_prompt, SYSTEM_PROMPT)

    def test_unsafe_resumed_options_are_refused(self):
        weakened = {
            "another session": {"resume": OTHER_SESSION},
            "no resume": {"resume": None},
            "no fork": {"fork_session": False},
            "continue": {"continue_conversation": True},
            "rewind": {"resume_session_at": OTHER_SESSION},
            "session store": {"session_store": claude_agent_sdk.InMemorySessionStore()},
            "reused id": {"session_id": self.head},
            "extra tool": {"allowed_tools": [*ALLOWED_TOOLS, "Bash"]},
            "plugins": {"plugins": [{"type": "local", "path": "x"}]},
            "no settings": {"settings": None},
            "loose mcp": {"strict_mcp_config": False},
            "no hooks": {"hooks": None},
            "review prompt": {"system_prompt": SYSTEM_PROMPT},
            "no turn limit": {"max_turns": None},
        }
        for label, changes in weakened.items():
            with self.subTest(label=label), self.assertRaises(ConfigError):
                validate_options(
                    dataclasses.replace(self.options, **changes),
                    settings(), self.hooks, resume=self.head,
                )

    def test_the_resumed_id_must_be_another_uuid(self):
        for value in ("latest", "--debug", self.context.session_id):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                build_options(settings(), self.hooks, environ={}, resume=value)

    def test_only_a_follow_up_context_may_resume(self):
        review = ReviewHooks(ReviewContext.start(self.paths, CLAIM))
        with self.assertRaisesRegex(ConfigError, "turn mode"):
            build_options(settings(), review, environ={}, resume=self.head)
        with self.assertRaisesRegex(ConfigError, "turn mode"):
            build_options(settings(), self.hooks, environ={})


class CredentialIsolationTests(unittest.TestCase):
    def test_the_tests_cannot_open_the_real_env_file(self):
        """The audit hook raises before the file is opened, present or not."""
        with self.assertRaisesRegex(AssertionError, "real .env"):
            open(config.PROJECT_ROOT / ".env", "rb")
        with self.assertRaisesRegex(AssertionError, "real .env"):
            config.load_settings({})


if __name__ == "__main__":
    unittest.main()
