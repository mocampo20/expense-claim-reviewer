"""Save-gate test support: sample replies, proposals and a temporary runtime."""

import dataclasses

from expense_reviewer.config import Paths
from expense_reviewer.engine import evaluate, parse_facts
from expense_reviewer.models import Claim
from expense_reviewer.money import format_amount
from expense_reviewer.records import load_records
from expense_reviewer.save_gate import GateError, RunVerification, SaveGate
from expense_reviewer.storage import ClaimStore, read_json
from tests.helpers import SAMPLE_FILE, RuntimeTestCase
from tests.sample_facts import SAMPLE_FACTS

# Stands in for the verification of a finished run, which these tests do not make.
VERIFIED = RunVerification(
    session_id="00000000-0000-4000-8000-000000000001",
    model="claude-test-model-1",
    result_subtype="success",
    num_turns=1,
    total_cost_usd=0.0,
)

# The facts must also account for claim wording that their item kinds do not.
TRIPWIRE_NOTES = {
    "CLM-3001": [
        {
            "term": "alcohol",
            "quote": "No alcohol.",
            "explanation": "The claim states that there was no alcohol.",
        }
    ],
}


def _letter(name, *sentences):
    return f"Hi {name},\n\n" + "\n".join(sentences) + "\n\nFinance Operations\n"


_FINAL = "A finance reviewer will make the final decision."

# {missing} is replaced by the evaluation's missing items.
SAMPLE_REPLIES = {
    "CLM-3001": _letter(
        "Daniel",
        "We recommend USD 198.00 for the lunch with Acme Corp.",
        _FINAL,
    ),
    "CLM-3002": _letter(
        "Mei",
        "We recommend USD 300.00 for the release dinner.",
        "Alcohol is never reimbursable, so the USD 96.00 of drinks was removed, "
        "and the meal limit of USD 75.00 per person was applied.",
        _FINAL,
    ),
    "CLM-3003": _letter(
        "Asha",
        "Each night was above the limit of USD 320.00.",
        "This claim would take you over your monthly cap, so a manager needs to "
        "decide before it can proceed.",
    ),
    "CLM-3004": _letter(
        "Lucas",
        "We cannot decide this claim yet. Please send:",
        "{missing}",
    ),
    "CLM-3005": _letter(
        "Sara",
        "Taken together with your other purchases at the same vendor on the same "
        "day, this claim needs a further review before it can proceed.",
    ),
    "CLM-3006": _letter(
        "Omar",
        "We cannot decide this claim yet. Please send:",
        "{missing}",
    ),
    "CLM-3007": _letter(
        "Ravi",
        "This repeats your earlier claim C-9004, so we recommend no further amount.",
        "If this was a different journey, reply with details.",
    ),
    "CLM-3008": _letter(
        "Chloe",
        "Gym membership is never reimbursable under the expense policy.",
    ),
    "CLM-3009": _letter(
        "Daniel",
        "This claim arrived more than 60 days after the expense date.",
        "A finance controller will decide whether to make an exception.",
    ),
    "CLM-3010": _letter(
        "Lucas",
        "We recommend USD 300.00.",
        "The dinner was removed because the per diem already covers meals that day.",
        _FINAL,
    ),
}


def verified_for(context):
    """``VERIFIED`` for the session of this review context."""
    return dataclasses.replace(VERIFIED, session_id=context.session_id)


def proposal_for(claim_id, evaluation, reply):
    """The proposal a well-behaved model would send for this evaluation."""
    proposal = {
        "evaluation_id": evaluation.evaluation_id,
        "claim_id": claim_id,
        "decision": evaluation.decision,
        "approved_amount_usd": format_amount(evaluation.approved_amount_usd),
        "policy_refs": list(evaluation.policy_refs),
        "flags": list(evaluation.flags),
        "reply_to_employee": reply,
        "escalate_to": evaluation.escalate_to,
    }
    if evaluation.escalation_reason is not None:
        proposal["escalation_reason"] = evaluation.escalation_reason
    return proposal


class Case:
    """Everything needed for one save: what the host holds, plus the proposal."""

    def __init__(self, claim, facts, evaluation, proposal):
        self.claim, self.facts = claim, facts
        self.evaluation, self.proposal = evaluation, proposal

    @property
    def reply(self):
        return self.proposal["reply_to_employee"]


class GateTestCase(RuntimeTestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = load_records(Paths())
        cls.samples = {raw["id"]: raw for raw in read_json(SAMPLE_FILE)}

    def setUp(self):
        super().setUp()
        self.gate = SaveGate(self.paths)

    def build(self, claim, facts, reply):
        """Store a claim in the temporary inbox and evaluate it."""
        ClaimStore(self.paths).save(claim)
        evaluation = evaluate(claim, parse_facts(facts), self.records)
        missing = "\n".join(f"- {item}" for item in evaluation.missing_items)
        reply = reply.replace("{missing}", missing)
        return Case(
            claim, facts, evaluation, proposal_for(claim.id, evaluation, reply)
        )

    def sample(self, claim_id):
        facts = dict(SAMPLE_FACTS[claim_id])
        if claim_id in TRIPWIRE_NOTES:
            facts["tripwire_notes"] = TRIPWIRE_NOTES[claim_id]
        claim = Claim.model_validate(self.samples[claim_id])
        return self.build(claim, facts, SAMPLE_REPLIES[claim_id])

    def save(self, case, expected_revision=0, claim_id=None, **changes):
        return self.gate.save(
            claim_id or case.claim.id,
            case.facts,
            case.evaluation,
            {**case.proposal, **changes},
            verification=VERIFIED,
            expected_revision=expected_revision,
        )

    def runtime_files(self):
        """Every file under the runtime directory, except the inbox."""
        return {
            path.relative_to(self.runtime).as_posix(): path.read_bytes()
            for path in self.runtime.rglob("*")
            if path.is_file() and self.inbox not in path.parents
        }

    def assert_refused(self, code, case, fragment="", **arguments):
        """The save fails with ``code`` and no file is created or changed."""
        before = self.runtime_files()
        with self.assertRaises(GateError) as caught:
            self.save(case, **arguments)
        self.assertEqual(caught.exception.code, code, caught.exception.messages)
        self.assertIn(fragment, " ".join(caught.exception.messages))
        self.assertEqual(self.runtime_files(), before)
        return caught.exception
