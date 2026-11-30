"""Evidence, evaluation and saving through the tools: the trusted boundaries."""

import hashlib
import json
import unittest
from dataclasses import FrozenInstanceError
from unittest import mock

from expense_reviewer.config import PROJECT_ROOT, Paths
from expense_reviewer.engine import claim_digest
from expense_reviewer.inbox_server import claim_payload
from expense_reviewer.review_context import (
    INBOX_READ_TOOL,
    MAX_EVALUATIONS,
    MAX_REJECTED_SAVES,
    EvidenceSource,
    ReviewContext,
)
from expense_reviewer.review_server import build_review_server
from expense_reviewer.save_gate import GateError
from expense_reviewer.storage import ClaimStore
from tests.gate_helpers import TRIPWIRE_NOTES, proposal_for
from tests.mcp_helpers import ReviewToolTestCase
from tests.sample_facts import SAMPLE_FACTS


def reference_hashes():
    data = Paths().data_dir
    return {
        path.relative_to(data).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(data.rglob("*"))
        if path.is_file()
    }


class LedgerTests(ReviewToolTestCase):
    async def test_successful_calls_are_recorded(self):
        self.start()
        await self.ok("search_policy", {"query": "meals"})
        await self.ok("read_policy_article", {"article_id": "EX-201"})
        await self.ok("get_employee_record", self.claim_args())
        search, article, employee = self.context.ledger.entries
        self.assertEqual(search.tool_name, "mcp__review__search_policy")
        self.assertEqual(article.result_digest, "EX-201")
        self.assertIsNone(article.claim_digest)
        self.assertEqual(employee.claim_digest, self.case.evaluation.claim_digest)
        for entry in self.context.ledger.entries:
            self.assertEqual(entry.session_id, self.context.session_id)
            self.assertEqual(entry.claim_id, self.claim_id)
            self.assertIs(entry.source, EvidenceSource.IN_PROCESS_HANDLER)
            self.assertIsNone(entry.tool_use_id)

    def test_entries_cannot_be_edited_through_the_public_view(self):
        self.start()
        self.record_read()
        entries = self.context.ledger.entries
        self.assertIsInstance(entries, tuple)
        with self.assertRaises(FrozenInstanceError):
            entries[0].result_digest = "forged"
        with self.assertRaises(AttributeError):
            self.context.ledger = None

    def test_inbox_result_is_accepted_only_if_it_matches_the_disk(self):
        self.start()
        good = claim_payload(self.context.load_claim())
        other = claim_payload(self.sample("CLM-3002").claim)
        tampered = {**good, "claim": {**good["claim"], "amount": "9999.00"}}
        refused = (
            (json.dumps(good), True),
            (json.dumps(good), None),
            ("Error executing tool read_claim", False),
            ("", False),
            ("[]", False),
            ("null", False),
            ("[" * 100_000, False),
            (None, False),
            (json.dumps({**good, "ok": False}), False),
            (json.dumps({"claim_digest": good["claim_digest"]}), False),
            (json.dumps({**good, "claim_digest": "0" * 64}), False),
            (json.dumps(tampered), False),
            (json.dumps(other), False),
        )
        for text, is_error in refused:
            with self.subTest(text=str(text)[:60], is_error=is_error):
                self.assertFalse(
                    self.context.record_inbox_result(text, is_error=is_error)
                )
        self.assertEqual(self.context.ledger.entries, ())
        self.assertTrue(
            self.context.record_inbox_result(json.dumps(good), is_error=False)
        )
        (entry,) = self.context.ledger.entries
        self.assertEqual(entry.tool_name, INBOX_READ_TOOL)
        self.assertIs(entry.source, EvidenceSource.EXTERNAL_RESULT)

    async def test_evidence_does_not_cross_reviews(self):
        self.start()
        digest = await self.gather()
        self.context = ReviewContext.start(self.paths, self.claim_id)
        self.server = build_review_server(self.context)["instance"]
        error = await self.refused(
            "evaluate_claim", self.evaluate_args(digest), "EVIDENCE_REQUIRED"
        )
        for lookup in ("read_claim", "EX-200", "get_employee_record",
                       "find_related_claims"):
            self.assertIn(lookup, error["message"])


class EvaluationTests(ReviewToolTestCase):
    async def test_every_sample_matches_the_engine_through_the_tools(self):
        """Hand-prepared facts: this tests tools and rules, not extraction."""
        for claim_id in sorted(self.samples):
            with self.subTest(claim_id):
                self.start(claim_id)
                articles = ("EX-200", "EX-201")
                result = await self.evaluate(await self.gather(articles=articles))
                expected = self.case.evaluation
                self.assertEqual(result["evaluation_id"], expected.evaluation_id)
                self.assertEqual(result["decision"], expected.decision)
                self.assertEqual(
                    result["approved_amount_usd"],
                    f"{expected.approved_amount_usd:f}",
                )
                self.assertEqual(tuple(result["flags"]), expected.flags)
                self.assertEqual(tuple(result["policy_refs"]), expected.policy_refs)
                self.assertNotIn("review_warnings", result)

    async def test_repeated_evaluation_is_deterministic(self):
        self.start()
        digest = await self.gather()
        self.assertEqual(await self.evaluate(digest), await self.evaluate(digest))
        self.assertEqual(self.context.host_warnings, ())
        self.assert_nothing_saved()

    async def test_reviewer_only_warning_is_withheld_from_the_model(self):
        self.start("CLM-3004")
        result = await self.evaluate(await self.gather(articles=("EX-200", "EX-203")))
        self.assertNotIn("review_warnings", result)
        self.assertTrue(self.context.latest_evaluation.evaluation.review_warnings)

    async def test_each_missing_lookup_blocks_evaluation(self):
        cases = {
            "read_claim": {"skip": ("read_claim",)},
            "get_employee_record": {"skip": ("get_employee_record",)},
            "find_related_claims": {"skip": ("find_related_claims",)},
            "EX-200": {"articles": ("EX-201",)},
            "at least one of EX-201": {"articles": ("EX-200",)},
        }
        for expected, arguments in cases.items():
            with self.subTest(expected):
                self.start()
                digest = await self.gather(**arguments)
                error = await self.refused(
                    "evaluate_claim", self.evaluate_args(digest), "EVIDENCE_REQUIRED"
                )
                self.assertIn(expected, error["message"])
                self.assertEqual(self.context.evaluations, ())

    async def test_a_failed_lookup_is_not_evidence(self):
        self.start()
        digest = await self.gather(skip=("get_employee_record",), articles=("EX-200",))
        await self.refused(
            "read_policy_article", {"article_id": "EX-299"}, "ARTICLE_NOT_FOUND"
        )
        await self.refused(
            "get_employee_record", {"claim_id": "CLM-9999"}, "CLAIM_NOT_AUTHORIZED"
        )
        with mock.patch(
            "expense_reviewer.review_server.load_records", side_effect=OSError
        ):
            await self.refused(
                "get_employee_record", self.claim_args(),
                "REFERENCE_DATA_UNAVAILABLE",
            )
        error = await self.refused(
            "evaluate_claim", self.evaluate_args(digest), "EVIDENCE_REQUIRED"
        )
        self.assertIn("get_employee_record", error["message"])
        self.assertIn("EX-201", error["message"])

    async def test_a_correct_digest_without_a_read_is_not_enough(self):
        self.start()
        await self.gather(skip=("read_claim",))
        digest = claim_digest(self.context.load_claim())
        await self.refused(
            "evaluate_claim", self.evaluate_args(digest), "EVIDENCE_REQUIRED"
        )

    async def test_wrong_digest(self):
        self.start()
        await self.gather()
        for digest in ("", "0" * 64):
            await self.refused(
                "evaluate_claim", self.evaluate_args(digest),
                "STALE_OR_MISSING_DIGEST",
            )

    async def test_claim_change_makes_all_claim_evidence_stale(self):
        self.start()
        old = await self.gather()
        self.change_claim()
        await self.refused(
            "evaluate_claim", self.evaluate_args(old), "STALE_OR_MISSING_DIGEST"
        )
        new = self.record_read()
        error = await self.refused(
            "evaluate_claim", self.evaluate_args(new), "EVIDENCE_REQUIRED"
        )
        # Lookups made for the old content must be repeated.
        self.assertIn("get_employee_record", error["message"])
        self.assertIn("find_related_claims", error["message"])
        await self.ok("get_employee_record", self.claim_args())
        await self.ok("find_related_claims", self.claim_args())
        await self.evaluate(new)

    def change_claim(self):
        path = self.inbox / f"{self.claim_id}.json"
        text = path.read_text(encoding="utf-8").replace("Bistro 44", "Bistro 45")
        path.write_text(text, encoding="utf-8")

    async def test_invalid_facts(self):
        self.start()
        digest = await self.gather()
        item = self.case.facts["items"][0]
        cases = {
            "QUOTE_NOT_IN_CLAIM": {**item, "quote": "Invented words"},
            "ITEMS_DO_NOT_SUM": {**item, "amount": "1.00"},
            "INVALID_FACTS": {**item, "details": {**item["details"], "city": "Paris"}},
        }
        for code, changed in cases.items():
            facts = {**self.case.facts, "items": [changed]}
            await self.refused("evaluate_claim", self.evaluate_args(digest, facts), code)
        self.assertEqual(self.context.evaluations, ())

    async def test_tripwire_and_injection_checks_run_at_evaluation(self):
        self.start("CLM-3001")
        facts = {"items": self.case.facts["items"]}  # without its tripwire note
        await self.refused(
            "evaluate_claim", self.evaluate_args(await self.gather(), facts),
            "TRIPWIRE_UNADDRESSED",
        )
        self.start("CLM-3008")
        facts = {"items": self.case.facts["items"]}
        digest = await self.gather(articles=("EX-200", "EX-205"))
        await self.refused(
            "evaluate_claim", self.evaluate_args(digest, facts), "INJECTION_UNFLAGGED"
        )
        self.assertEqual(self.context.evaluations, ())

    async def test_evaluation_limit_counts_successes(self):
        self.start()
        digest = await self.gather()
        bad = {"items": [{**self.case.facts["items"][0], "quote": "no such words"}]}
        await self.refused(
            "evaluate_claim", self.evaluate_args(digest, bad), "QUOTE_NOT_IN_CLAIM"
        )
        for _ in range(MAX_EVALUATIONS):
            await self.evaluate(digest)
        await self.refused(
            "evaluate_claim", self.evaluate_args(digest), "EVALUATION_LIMIT"
        )

    def test_facts_are_kept_apart_from_the_argument(self):
        self.start()
        facts = json.loads(json.dumps(self.case.facts))
        self.context.add_evaluation(json.dumps(facts), self.case.evaluation)
        recorded = self.context.latest_evaluation
        recorded.facts["items"].clear()
        facts["items"].clear()
        self.assertEqual(len(recorded.facts["items"]), 1)


class SaveToolTests(ReviewToolTestCase):
    async def test_valid_decision_is_saved(self):
        self.start()
        proposal = await self.ready_to_save()
        data = await self.ok("save_decision", proposal)
        self.assertEqual(
            data,
            {"ok": True, "accepted": True, "status": "pending_verification",
             "proposed_revision": 1},
        )
        # Accepted is not saved: nothing is on disk and nothing can be read back.
        self.assertEqual(self.runtime_files(), {})
        self.assertIsNone(self.context.published)
        self.assertEqual(
            ClaimStore(self.paths).review_status(self.claim_id), "not reviewed"
        )
        await self.refused("get_saved_decision", self.claim_args(), "DECISION_PENDING")
        self.publish()
        saved = json.loads(
            (self.paths.outbox / f"{self.claim_id}.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            list(saved),
            ["claim_id", "decision", "approved_amount_usd", "policy_refs", "flags",
             "reply_to_employee", "escalate_to"],
        )
        self.assertEqual(saved["approved_amount_usd"], 198.00)
        self.assertEqual(self.context.published.revision, 1)
        self.assertEqual(
            self.context.ledger.entries[-1].tool_name, "mcp__review__save_decision"
        )

        stored = await self.ok("get_saved_decision", self.claim_args())
        self.assertEqual(stored["revision"], 1)
        self.assertEqual(stored["decision"]["approved_amount_usd"], "198.00")
        self.assertEqual(stored["decision"]["reply_to_employee"], self.case.reply)
        self.assertTrue(stored["evaluation"]["calculation_lines"])
        self.assertNotIn("review_warnings", stored["evaluation"])
        self.assertNotIn("reviewer_warnings", json.dumps(stored))

    async def test_gate_receives_only_host_state_besides_the_proposal(self):
        self.start()
        proposal = await self.ready_to_save()
        recorded = self.context.latest_evaluation
        with mock.patch.object(
            self.context.gate, "check", wraps=self.context.gate.check
        ) as save:
            await self.ok("save_decision", proposal)
        arguments, keywords = save.call_args
        self.assertEqual(arguments[0], self.context.claim_id)
        self.assertEqual(arguments[1], recorded.facts)
        self.assertIs(arguments[2], recorded.evaluation)
        self.assertEqual(arguments[3], proposal)
        self.assertEqual(keywords, {"expected_revision": 0, "host_warnings": ()})

    async def test_save_before_any_evaluation(self):
        self.start()
        await self.gather()
        await self.refused("save_decision", self.case.proposal, "EVIDENCE_REQUIRED")
        self.assert_nothing_saved()

    async def test_fabricated_evaluation(self):
        self.start()
        await self.ready_to_save()
        for forged in ("EVAL-0000000000000000", "", "latest"):
            await self.refused(
                "save_decision", {**self.case.proposal, "evaluation_id": forged},
                "EVALUATION_NOT_LATEST",
            )
        self.assert_nothing_saved()

    async def test_correct_identifier_that_the_host_never_recorded(self):
        """The id can be computed from the claim and facts; it proves nothing."""
        self.start()
        await self.gather()
        for article in self.case.evaluation.policy_refs:
            await self.ok("read_policy_article", {"article_id": article})
        await self.refused("save_decision", self.case.proposal, "EVIDENCE_REQUIRED")
        self.assert_nothing_saved()

    async def test_superseded_evaluation(self):
        self.start()
        proposal = await self.ready_to_save()
        facts = json.loads(json.dumps(self.case.facts))
        facts["items"][0]["details"]["people_count"] = None
        facts["items"][0]["details"]["attendees"] = []
        await self.evaluate(self.case.evaluation.claim_digest, facts)
        await self.refused("save_decision", proposal, "EVALUATION_NOT_LATEST")
        self.assert_nothing_saved()

    async def test_claim_changed_after_evaluation(self):
        self.start()
        proposal = await self.ready_to_save()
        path = self.inbox / f"{self.claim_id}.json"
        path.write_text(
            path.read_text(encoding="utf-8").replace("Bistro 44", "Bistro 45"),
            encoding="utf-8",
        )
        await self.refused("save_decision", proposal, "CLAIM_CHANGED")
        # Reading the new claim does not revive the old evaluation.
        self.record_read()
        await self.refused("save_decision", proposal, "CLAIM_CHANGED")
        self.assert_nothing_saved()

    async def test_records_changed_after_evaluation(self):
        self.start()
        proposal = await self.ready_to_save()
        with mock.patch(
            "expense_reviewer.save_gate.load_records",
            return_value=type(self.records)(
                employees={}, past_claims=(), fx_rates=self.records.fx_rates
            ),
        ):
            await self.refused("save_decision", proposal, "STALE_EVALUATION")
        self.assert_nothing_saved()

    async def test_every_cited_article_must_have_been_read(self):
        self.start("CLM-3004")
        evaluation = await self.evaluate(
            await self.gather(articles=("EX-200", "EX-201"))
        )
        proposal = proposal_for(
            self.claim_id, self.context.latest_evaluation.evaluation, self.case.reply
        )
        error = await self.refused("save_decision", proposal, "EVIDENCE_REQUIRED")
        for article in ("EX-203", "EX-206"):
            self.assertIn(article, error["message"])
        # Leaving an article out of the proposal does not avoid reading it.
        await self.refused(
            "save_decision", {**proposal, "policy_refs": ["EX-200"]},
            "EVIDENCE_REQUIRED",
        )
        for article in evaluation["policy_refs"]:
            await self.ok("read_policy_article", {"article_id": article})
        await self.ok("save_decision", proposal)

    async def test_invalid_decisions_are_refused(self):
        self.start()
        proposal = await self.ready_to_save()
        for code, changes in (
            ("DECISION_MISMATCH", {"approved_amount_usd": "198.01"}),
            ("DECISION_MISMATCH", {"decision": "reject",
                                   "approved_amount_usd": "0.00"}),
            ("DECISION_MISMATCH", {"flags": ["over_limit"]}),
            ("REPLY_REJECTED", {"reply_to_employee": "Your claim has been paid."}),
            ("INVALID_PROPOSAL", {"approved_amount_usd": "lots"}),
        ):
            with self.subTest(code=code, changes=changes):
                await self.refused("save_decision", {**proposal, **changes}, code)
        self.assert_nothing_saved()
        self.assertEqual(self.context.rejected_saves, MAX_REJECTED_SAVES)

    async def test_rejected_save_limit(self):
        self.start()
        proposal = await self.ready_to_save()
        wrong = {**proposal, "approved_amount_usd": "1.00"}
        for _ in range(MAX_REJECTED_SAVES):
            await self.refused("save_decision", wrong, "DECISION_MISMATCH")
        await self.refused("save_decision", proposal, "SAVE_LIMIT")
        await self.refused("save_decision", proposal, "SAVE_LIMIT")
        self.assertEqual(self.context.rejected_saves, MAX_REJECTED_SAVES)
        self.assert_nothing_saved()

    async def test_last_allowed_attempt_can_succeed(self):
        self.start()
        proposal = await self.ready_to_save()
        for _ in range(MAX_REJECTED_SAVES - 1):
            await self.refused(
                "save_decision", {**proposal, "claim_id": "CLM-9999"},
                "CLAIM_NOT_AUTHORIZED",
            )
        await self.ok("save_decision", proposal)

    async def test_one_saved_decision_per_review(self):
        self.start()
        proposal = await self.ready_to_save()
        await self.ok("save_decision", proposal)
        pending = self.context.pending
        await self.refused("save_decision", proposal, "SAVE_LIMIT")
        self.assertIs(self.context.pending, pending)
        self.assertEqual(self.runtime_files(), {})
        self.publish()
        before = self.runtime_files()
        await self.refused("save_decision", proposal, "SAVE_LIMIT")
        self.assertEqual(self.runtime_files(), before)

    async def test_expected_revision_is_captured_at_the_start(self):
        self.start()
        proposal = await self.ready_to_save()
        # Someone else saves after this review started.
        self.save(self.case)
        before = self.runtime_files()
        self.assertEqual(self.context.expected_revision, 0)
        await self.refused("save_decision", proposal, "REVISION_CONFLICT")
        self.assertEqual(self.runtime_files(), before)
        later = ReviewContext.start(self.paths, self.claim_id)
        self.assertEqual(later.expected_revision, 1)

    async def test_inconsistent_decision(self):
        self.start()
        proposal = await self.ready_to_save()
        self.save(self.case)
        (self.paths.outbox / f"{self.claim_id}.json").write_text(
            "{}", encoding="utf-8"
        )
        error = await self.refused("save_decision", proposal, "DECISION_INCONSISTENT")
        self.assertNotIn(str(self.root), json.dumps(error))
        await self.refused("get_saved_decision", self.claim_args(), "DECISION_CORRUPT")
        with self.assertRaises(GateError):
            ReviewContext.start(self.paths, self.claim_id)

    async def test_no_saved_decision(self):
        self.start()
        await self.refused("get_saved_decision", self.claim_args(), "NO_DECISION")

    async def test_publication_write_failure_leaves_nothing(self):
        self.start()
        await self.ok("save_decision", await self.ready_to_save())
        with mock.patch(
            "expense_reviewer.storage.replace_file_atomically",
            side_effect=OSError(13, f"denied {self.root}"),
        ), self.assertRaises(GateError) as caught:
            self.publish()
        self.assertEqual(caught.exception.code, "WRITE_FAILED")
        self.assertIsNone(self.context.published)
        self.assertEqual(self.runtime_files(), {})

    async def test_an_unverified_decision_is_not_quoted(self):
        self.start()
        self.save(self.case)
        record = self.paths.reviews / self.claim_id / "r1.json"
        content = json.loads(record.read_text("utf-8"))
        del content["verification"]
        record.write_text(json.dumps(content), "utf-8")
        await self.refused(
            "get_saved_decision", self.claim_args(), "DECISION_UNVERIFIED"
        )

    async def test_changed_classification_warns_the_reviewer_only(self):
        self.start()
        digest = await self.gather()
        changed = json.loads(json.dumps(self.case.facts))
        changed["items"][0] = {
            **changed["items"][0], "kind": "other", "details": None
        }
        await self.evaluate(digest, changed)
        await self.evaluate(digest)
        self.assertEqual(len(self.context.host_warnings), 1)
        for article in self.context.latest_evaluation.evaluation.policy_refs:
            await self.ok("read_policy_article", {"article_id": article})
        proposal = proposal_for(
            self.claim_id, self.context.latest_evaluation.evaluation, self.case.reply
        )
        result = await self.ok("save_decision", proposal)
        self.assertNotIn("changed between", json.dumps(result))
        self.publish()
        record = (self.paths.reviews / self.claim_id / "r1.json").read_text("utf-8")
        self.assertIn("changed between evaluations", record)
        stored = await self.ok("get_saved_decision", self.claim_args())
        self.assertNotIn("changed between", json.dumps(stored))


class ReferenceDataTests(ReviewToolTestCase):
    async def test_full_reviews_leave_reference_data_unchanged(self):
        before = reference_hashes()
        for claim_id in sorted(self.samples):
            with self.subTest(claim_id):
                self.start(claim_id)
                await self.gather()
                notes = TRIPWIRE_NOTES.get(claim_id)
                facts = dict(SAMPLE_FACTS[claim_id])
                if notes:
                    facts["tripwire_notes"] = notes
                evaluation = await self.evaluate(
                    self.case.evaluation.claim_digest, facts
                )
                for article in evaluation["policy_refs"]:
                    await self.ok("read_policy_article", {"article_id": article})
                await self.ok(
                    "save_decision",
                    proposal_for(
                        claim_id, self.context.latest_evaluation.evaluation,
                        self.case.reply,
                    ),
                )
        self.assertEqual(reference_hashes(), before)

    def test_application_code_names_no_sample_claim(self):
        for path in (PROJECT_ROOT / "expense_reviewer").glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for claim_id in self.samples:
                self.assertNotIn(claim_id, text, path.name)


if __name__ == "__main__":
    unittest.main()
