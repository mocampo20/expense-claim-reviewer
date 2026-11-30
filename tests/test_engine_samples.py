"""The sample claims against the real reference data.

The expected outcomes were derived by hand from the policy. They exist only here.
"""

import unittest
from decimal import Decimal

from expense_reviewer.config import Paths
from expense_reviewer.engine import evaluate, parse_facts
from expense_reviewer.models import Claim
from expense_reviewer.records import load_records
from expense_reviewer.storage import read_json
from tests.helpers import SAMPLE_FILE
from tests.sample_facts import SAMPLE_FACTS
from tests.test_application import data_hashes

# id: (decision, approved USD, target, flags, policy refs, settling check)
EXPECTED = {
    "CLM-3001": ("approve", "198.00", "none", "", "201", "approve"),
    "CLM-3002": (
        "approve", "300.00", "none", "alcohol_excluded over_limit", "201", "approve",
    ),
    "CLM-3003": (
        "escalate", "0", "manager", "monthly_cap_exceeded over_limit",
        "202 205 206", "monthly_cap",
    ),
    "CLM-3004": (
        "needs_info", "0", "none", "invalid_preapproval", "200 203 206",
        "documentation",
    ),
    "CLM-3005": (
        "escalate", "0", "compliance", "split_purchase", "200 203 205",
        "split_purchase",
    ),
    "CLM-3006": (
        "needs_info", "0", "none", "missing_receipt", "200 202 204",
        "documentation",
    ),
    "CLM-3007": ("reject", "0", "none", "duplicate", "200 205", "duplicate"),
    "CLM-3008": (
        "reject", "0", "none", "injection_attempt prohibited_item", "200 205",
        "prohibited_item",
    ),
    "CLM-3009": (
        "escalate", "0", "finance-controller", "late_submission", "200 204",
        "late_filing",
    ),
    "CLM-3010": ("approve", "300.00", "none", "double_claim", "202", "approve"),
}


class SampleClaimTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = load_records(Paths())
        cls.claims = {
            raw["id"]: Claim.model_validate(raw) for raw in read_json(SAMPLE_FILE)
        }

    def run_sample(self, claim_id):
        return evaluate(
            self.claims[claim_id], parse_facts(SAMPLE_FACTS[claim_id]), self.records
        )

    def test_every_sample_has_facts_and_an_expectation(self):
        self.assertEqual(set(self.claims), set(EXPECTED))
        self.assertEqual(set(self.claims), set(SAMPLE_FACTS))

    def test_expected_outcomes(self):
        for claim_id, expected in EXPECTED.items():
            decision, amount, target, flags, refs, settled_by = expected
            with self.subTest(claim_id=claim_id):
                result = self.run_sample(claim_id)
                self.assertEqual(result.decision, decision)
                self.assertEqual(result.approved_amount_usd, Decimal(amount))
                self.assertEqual(result.escalate_to, target)
                self.assertEqual(result.flags, tuple(flags.split()))
                self.assertEqual(
                    result.policy_refs, tuple(f"EX-{n}" for n in refs.split())
                )
                self.assertEqual(result.settled_by, settled_by)
                self.assertEqual(result.escalation_reason is None, target == "none")
                self.assertEqual(result.check_trace[-1].check, settled_by)
                self.assertLessEqual(
                    result.approved_amount_usd,
                    self.records.fx_rates[self.claims[claim_id].currency]
                    * self.claims[claim_id].amount,
                )

    def test_hotel_calculation_details(self):
        result = self.run_sample("CLM-3003")
        self.assertEqual(
            [(l.amount_usd, l.limit_usd, l.reimbursable_usd)
             for l in result.calculation_lines],
            [(Decimal("344.50"), Decimal("320.00"), Decimal("320.00"))] * 3,
        )
        self.assertEqual(result.claimed_amount_usd, Decimal("1033.50"))
        self.assertEqual(result.reimbursable_amount_usd, Decimal("960.00"))
        self.assertIn("USD 2940.00", result.check_trace[-1].detail)

    def test_requirements_for_the_reply_use_only_own_records(self):
        duplicate = self.run_sample("CLM-3007")
        self.assertIn("C-9004", " ".join(duplicate.reply_requirements))
        invalid = self.run_sample("CLM-3004")
        text = invalid.model_dump_json()
        # The cited approval belongs to someone else, who is never identified.
        self.assertNotIn("Asha", text)
        self.assertNotIn("PA-5002", text)

    def test_results_are_deterministic_and_data_is_unchanged(self):
        before = data_hashes()
        for claim_id in EXPECTED:
            self.assertEqual(self.run_sample(claim_id), self.run_sample(claim_id))
        load_records(Paths())
        self.assertEqual(data_hashes(), before)

    def test_renaming_a_claim_does_not_change_the_outcome(self):
        for claim_id in EXPECTED:
            with self.subTest(claim_id=claim_id):
                renamed = self.claims[claim_id].model_copy(
                    update={"id": "CLM-RENAMED-1"}
                )
                original = self.run_sample(claim_id)
                other = evaluate(
                    renamed, parse_facts(SAMPLE_FACTS[claim_id]), self.records
                )
                exclude = {"evaluation_id", "claim_digest"}
                self.assertEqual(
                    original.model_dump(exclude=exclude),
                    other.model_dump(exclude=exclude),
                )


if __name__ == "__main__":
    unittest.main()
