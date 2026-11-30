"""Staging, publication and interrupted persistence. No model and no CLI."""

import copy
import dataclasses
import json
import subprocess
import sys
import textwrap
import unittest
from unittest import mock

from expense_reviewer import storage
from expense_reviewer.config import PROJECT_ROOT
from expense_reviewer.review_context import ReviewContext
from expense_reviewer.save_gate import GateError
from expense_reviewer.sdk_evidence import RunReport
from expense_reviewer.storage import ClaimStore, DecisionStore
from tests.gate_helpers import VERIFIED, GateTestCase, verified_for
from tests.helpers import VERIFIED_RECORD
from tests.mcp_helpers import ReviewToolTestCase


class StagingTests(GateTestCase):
    def check(self, case, revision=0):
        return self.gate.check(
            case.claim.id, case.facts, case.evaluation, case.proposal,
            expected_revision=revision,
        )

    def status(self):
        return ClaimStore(self.paths).review_status("CLM-3001")

    def test_check_validates_and_writes_nothing(self):
        case = self.sample("CLM-3001")
        pending = self.check(case)
        self.assertEqual(pending.revision, 1)
        self.assertEqual(self.runtime_files(), {})
        self.assertEqual(self.status(), "not reviewed")

    def test_check_refuses_what_could_not_be_published(self):
        case = self.sample("CLM-3001")
        with self.assertRaises(GateError) as caught:
            self.check(case, revision=1)
        self.assertEqual(caught.exception.code, "REVISION_CONFLICT")
        self.assertEqual(self.runtime_files(), {})

    def test_the_pending_decision_does_not_follow_later_changes(self):
        case = self.sample("CLM-3001")
        case.facts = copy.deepcopy(case.facts)  # the samples are shared
        pending = self.check(case)
        original = case.reply
        case.proposal["reply_to_employee"] = "changed"
        case.facts["items"].clear()
        self.gate.publish(pending, VERIFIED)
        content = json.loads((self.paths.outbox / "CLM-3001.json").read_text("utf-8"))
        self.assertEqual(content["reply_to_employee"], original)

    def test_publication_needs_a_verification(self):
        pending = self.check(self.sample("CLM-3001"))
        for verification in (
            None, True, {"session_id": "x"},
            dataclasses.replace(VERIFIED, session_id=""),
        ):
            with self.subTest(verification=verification):
                with self.assertRaises(GateError) as caught:
                    self.gate.publish(pending, verification)
                self.assertEqual(caught.exception.code, "NOT_VERIFIED")
        self.assertEqual(self.runtime_files(), {})

    def test_publication_runs_every_check_again(self):
        case = self.sample("CLM-3001")
        pending = self.check(case)
        pending.proposal["reply_to_employee"] = "Your claim has been paid."
        with self.assertRaises(GateError) as caught:
            self.gate.publish(pending, VERIFIED)
        self.assertEqual(caught.exception.code, "REPLY_REJECTED")
        self.assertEqual(self.runtime_files(), {})

    def test_only_the_pending_decision_may_be_published(self):
        case = self.sample("CLM-3001")
        pending = self.check(case)
        pending.proposal["reply_to_employee"] = case.reply.replace(
            "Acme Corp.", "your guests from Acme Corp."
        )
        with self.assertRaises(GateError) as caught:
            self.gate.publish(pending, VERIFIED)
        self.assertEqual(caught.exception.code, "PENDING_DECISION_CHANGED")
        self.assertEqual(self.runtime_files(), {})

    def test_only_a_publishable_report_gives_a_verification(self):
        good = RunReport("s", (), True, "success", 1, 0.1)
        self.assertEqual(good.verification("claude-x").session_id, "s")
        for changes in ({"problems": ("COST_UNKNOWN",)}, {"proposed": False}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                dataclasses.replace(good, **changes).verification("claude-x")


class ContextPublicationTests(ReviewToolTestCase):
    async def staged(self):
        self.start()
        await self.ok("save_decision", await self.ready_to_save())

    async def test_only_this_session_may_publish_and_only_once(self):
        await self.staged()
        with self.assertRaises(GateError) as caught:
            self.context.publish(VERIFIED)  # another session's
        self.assertEqual(caught.exception.code, "NOT_VERIFIED")
        self.assertEqual(self.runtime_files(), {})
        self.context.publish(verified_for(self.context))
        before = self.runtime_files()
        with self.assertRaises(GateError):
            self.context.publish(verified_for(self.context))
        self.assertEqual(self.runtime_files(), before)

    async def test_without_a_proposal_there_is_nothing_to_publish(self):
        self.start()
        with self.assertRaises(GateError):
            self.context.publish(verified_for(self.context))
        self.assertEqual(self.runtime_files(), {})


class InterruptedPersistenceTests(GateTestCase):
    def setUp(self):
        super().setUp()
        self.case = self.sample("CLM-3001")
        self.store = DecisionStore(self.paths)
        self.outbox = self.paths.outbox / "CLM-3001.json"
        self.records = self.paths.reviews / "CLM-3001"

    def status(self):
        return ClaimStore(self.paths).review_status("CLM-3001")

    def second_reply(self):
        return self.case.reply.replace("Acme Corp.", "your guests from Acme Corp.")

    def interrupted(self, after_replace, error, revision):
        real = storage.replace_file_atomically

        def replace(path, text):
            if after_replace:
                real(path, text)
            raise error

        with mock.patch.object(storage, "replace_file_atomically", replace):
            return self.save(
                self.case, expected_revision=revision,
                reply_to_employee=self.second_reply(),
            )

    def test_interrupted_before_the_first_commit(self):
        with self.assertRaises(KeyboardInterrupt):
            self.interrupted(False, KeyboardInterrupt(), 0)
        self.assertEqual(self.runtime_files(), {})
        self.assertEqual(self.status(), "not reviewed")

    def test_interrupted_before_a_later_commit(self):
        self.save(self.case)
        before = self.runtime_files()
        with self.assertRaises(KeyboardInterrupt):
            self.interrupted(False, KeyboardInterrupt(), 1)
        self.assertEqual(self.runtime_files(), before)
        self.assertEqual(self.status(), "reviewed: approve")

    def test_interrupted_after_the_commit_keeps_decision_and_record(self):
        self.save(self.case)
        with self.assertRaises(KeyboardInterrupt):
            self.interrupted(True, KeyboardInterrupt(), 1)
        self.assertEqual(self.store.current_revision("CLM-3001"), 2)
        self.assertEqual(self.status(), "reviewed: approve")

    def test_an_error_after_the_commit_reports_the_commit(self):
        saved = self.interrupted(True, OSError(5, "I/O error"), 0)
        self.assertEqual(saved.revision, 1)
        self.assertEqual(self.store.current_revision("CLM-3001"), 1)

    def orphan_a_record(self, revision):
        """As if the process had died between the two writes."""
        with mock.patch.object(
            storage.Path, "unlink", side_effect=OSError(5, "I/O error")
        ), mock.patch.object(storage.time, "sleep"):
            with self.assertRaises((KeyboardInterrupt, GateError)):
                self.interrupted(False, KeyboardInterrupt(), revision)

    def test_a_leftover_record_is_never_reported_as_reviewed(self):
        self.orphan_a_record(0)
        self.assertFalse(self.outbox.exists())
        self.assertEqual(self.status(), "decision inconsistent")
        with self.assertRaises(GateError) as caught:
            ReviewContext.start(self.paths, "CLM-3001")
        self.assertEqual(caught.exception.code, "DECISION_INCONSISTENT")

    def test_manual_recovery_restores_the_earlier_decision(self):
        self.save(self.case)
        first = self.outbox.read_bytes()
        self.orphan_a_record(1)
        self.assertEqual(self.outbox.read_bytes(), first)
        self.assertEqual(self.status(), "decision inconsistent")
        (self.records / "r2.json").unlink()
        self.assertEqual(self.status(), "reviewed: approve")

    def test_a_process_killed_between_the_writes(self):
        """A real hard exit: no handler, ``finally`` or cleanup runs."""
        self.save(self.case)
        first = self.outbox.read_bytes()
        arguments = {
            "runtime": str(self.runtime),
            "facts": self.case.facts,
            "proposal": {**self.case.proposal,
                         "reply_to_employee": self.second_reply()},
        }
        script = textwrap.dedent(
            """
            import json, os, sys
            from pathlib import Path
            from expense_reviewer import storage
            from expense_reviewer.config import Paths
            from expense_reviewer.engine import evaluate, parse_facts
            from expense_reviewer.records import load_records
            from expense_reviewer.save_gate import SaveGate
            from tests.gate_helpers import VERIFIED

            data = json.load(sys.stdin)
            paths = Paths(runtime_dir=Path(data["runtime"]))
            claim = storage.ClaimStore(paths).load("CLM-3001")
            evaluation = evaluate(
                claim, parse_facts(data["facts"]), load_records(paths))
            storage.replace_file_atomically = lambda *a: os._exit(77)
            SaveGate(paths).save(claim.id, data["facts"], evaluation,
                data["proposal"], verification=VERIFIED, expected_revision=1)
            """
        )
        child = subprocess.run(
            [sys.executable, "-c", script], cwd=PROJECT_ROOT, text=True,
            input=json.dumps(arguments), capture_output=True, timeout=60,
        )
        self.assertEqual(child.returncode, 77, child.stderr)
        self.assertEqual(self.outbox.read_bytes(), first)
        self.assertTrue((self.records / "r2.json").exists())
        self.assertEqual(self.status(), "decision inconsistent")

    def test_an_orphan_record_without_a_stamp_is_not_reviewed(self):
        self.store.write(
            "CLM-3001", '{"claim_id": "CLM-3001", "decision": "approve"}', {}, 0
        )
        self.assertEqual(self.status(), "unverified decision")
        self.store.write(
            "CLM-3001", '{"claim_id": "CLM-3001", "decision": "reject"}',
            VERIFIED_RECORD, 1,
        )
        self.assertEqual(self.status(), "reviewed: reject")


if __name__ == "__main__":
    unittest.main()
