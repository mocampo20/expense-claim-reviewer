"""The save gate: the only supported way to write a decision.

The gate reloads the claim and reference data, runs the policy engine again and
accepts only a proposal that agrees with that fresh result. The decision, amount,
flags, references, target and reason written to the outbox come from the fresh
result; only the reply text comes from the proposal.

It works in two steps:

* ``check`` validates a proposal and writes **nothing**. The result is a pending
  decision that exists only in memory.
* ``publish`` needs the verification of the finished run. It repeats every check
  against the files as they are now, requires exactly the same decision, and only
  then writes it, stamped with that verification.

Trust boundary: ``proposal`` is untrusted, normally model output. ``claim_id``,
``facts``, ``evaluation``, ``expected_revision`` and ``host_warnings`` must come
from the host: the claim the session is bound to, and what the host recorded when
it evaluated. The recorded evaluation is used only to detect staleness, never as
a source of values. The gate itself does not check how the facts were obtained;
the ``save_decision`` tool enforces the evidence preconditions before calling it
(``review_context.py``).
"""

import copy
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from pydantic import ValidationError

from . import validators
from .config import Paths
from .engine import FactsError, claim_digest, evaluate, parse_facts
from .models import (
    Claim,
    DecisionProposal,
    Deliverable,
    Evaluation,
    describe_errors,
    format_timestamp,
    validate_claim_id,
)
from .records import load_records
from .storage import (
    ClaimNotFound,
    ClaimStore,
    CorruptFile,
    DecisionStore,
    InconsistentDecision,
    RevisionConflict,
    StorageError,
)


class GateError(Exception):
    """Nothing was saved. ``code`` is stable; messages may go to the model."""

    def __init__(self, code: str, messages: list[str]) -> None:
        super().__init__(f"{code}: {'; '.join(messages)}")
        self.code = code
        self.messages = messages


@dataclass(frozen=True)
class SavedDecision:
    revision: int
    deliverable: Deliverable
    reviewer_warnings: tuple[str, ...]  # internal; not for the employee


@dataclass(frozen=True)
class RunVerification:
    """What is known about a verified run. Only host code builds it, normally
    through ``RunReport.verification``."""

    session_id: str
    model: str
    result_subtype: str
    num_turns: int | None
    total_cost_usd: float | None


@dataclass(frozen=True)
class ValidatedDecision:
    """A proposal that passed every check. It is **not** a saved decision."""

    claim_id: str
    expected_revision: int
    deliverable: Deliverable
    reviewer_warnings: tuple[str, ...]
    # What the checks ran on, copied, so that ``publish`` can repeat them.
    facts: object
    evaluation: Evaluation
    proposal: object
    host_warnings: tuple[str, ...]
    record: dict

    @property
    def revision(self) -> int:
        """The revision this decision would get if published."""
        return self.expected_revision + 1


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _refuse(problems: list[str], code: str | None = None) -> None:
    """Raise if there are problems; by default their prefix is the error code."""
    if problems:
        raise GateError(code or problems[0].split(":", 1)[0], problems)


class SaveGate:
    def __init__(self, paths: Paths, clock: Callable[[], datetime] = _utc_now) -> None:
        self._paths = paths
        self._claims = ClaimStore(paths)
        self._decisions = DecisionStore(paths)
        self._clock = clock

    def current_revision(self, claim_id: str) -> int:
        """The revision a caller must expect when saving; 0 if none is saved."""
        try:
            return self._decisions.current_revision(claim_id)
        except InconsistentDecision as error:
            raise GateError("DECISION_INCONSISTENT", [str(error)]) from None
        except StorageError as error:
            raise GateError("DECISION_UNREADABLE", [str(error)]) from None

    def _load_claim(self, claim_id: str) -> Claim:
        try:
            validate_claim_id(claim_id)
        except ValueError as error:
            raise GateError("INVALID_CLAIM_ID", [f"claim_id: {error}"]) from None
        try:
            return self._claims.load(claim_id)
        except ClaimNotFound as error:
            raise GateError("CLAIM_NOT_FOUND", [str(error)]) from None
        except CorruptFile as error:
            raise GateError("CLAIM_CORRUPT", [str(error)]) from None
        except StorageError as error:
            raise GateError("CLAIM_UNREADABLE", [str(error)]) from None

    def check(
        self,
        claim_id: str,
        facts: object,
        evaluation: Evaluation,
        proposal: object,
        *,
        expected_revision: int,
        host_warnings: tuple[str, ...] = (),
    ) -> ValidatedDecision:
        """Validate ``proposal`` or raise GateError. Writes nothing either way."""
        facts, proposal = copy.deepcopy(facts), copy.deepcopy(proposal)
        claim = self._load_claim(claim_id)
        try:
            proposed = DecisionProposal.model_validate(proposal)
        except ValidationError as error:
            raise GateError("INVALID_PROPOSAL", describe_errors(error)) from None
        if proposed.claim_id != claim_id:
            raise GateError(
                "CLAIM_ID_MISMATCH", ["the proposal is for a different claim"]
            )

        # Staleness: the claim, then the identity of the evaluation relied on.
        if evaluation.claim_digest != claim_digest(claim):
            raise GateError(
                "CLAIM_CHANGED",
                ["the evaluation was made for different claim content; evaluate again"],
            )
        if proposed.evaluation_id != evaluation.evaluation_id:
            raise GateError(
                "EVALUATION_NOT_LATEST",
                ["the proposal does not cite the latest evaluation"],
            )
        try:
            records = load_records(self._paths)
        except StorageError as error:
            raise GateError("REFERENCE_DATA_UNAVAILABLE", [str(error)]) from None
        try:
            parsed = parse_facts(facts)
            authoritative = evaluate(claim, parsed, records)
        except FactsError as error:
            raise GateError(error.code, error.messages) from None
        # The identifier covers the claim, the facts and the whole result.
        if authoritative.evaluation_id != evaluation.evaluation_id:
            raise GateError(
                "STALE_EVALUATION",
                ["the facts or records no longer give this evaluation; evaluate again"],
            )

        _refuse(validators.check_injection(claim, parsed))
        tripwire_problems, tripwire_warnings = validators.check_tripwires(claim, parsed)
        _refuse(tripwire_problems)
        _refuse(validators.check_invariants(claim, parsed, records, authoritative))
        _refuse(validators.compare_with_evaluation(proposed, authoritative))
        _refuse(
            validators.check_reply(
                claim, parsed, records, authoritative, proposed.reply_to_employee
            ),
            "REPLY_REJECTED",
        )

        try:
            deliverable = Deliverable(
                claim_id=claim.id,
                decision=authoritative.decision,
                approved_amount_usd=authoritative.approved_amount_usd,
                policy_refs=authoritative.policy_refs,
                flags=authoritative.flags,
                reply_to_employee=proposed.reply_to_employee,
                escalate_to=authoritative.escalate_to,
                escalation_reason=authoritative.escalation_reason,
            )
        except ValidationError as error:
            raise GateError("INVARIANT_VIOLATED", describe_errors(error)) from None

        # A decision that could not be published now is refused now.
        if self.current_revision(claim_id) != expected_revision:
            raise GateError(
                "REVISION_CONFLICT", [f"{claim_id}: the saved decision has changed"]
            )
        supplements = claim.supplements
        supplement_warnings = ()
        if supplements:
            supplement_warnings = (
                "unverified statements added by a chat user after intake were "
                f"available ({', '.join(e.id for e in supplements)}); they do not "
                "prove a receipt, an approval or any other fact",
            )
        warnings = (
            *authoritative.review_warnings,
            *tripwire_warnings,
            *supplement_warnings,
            *host_warnings,
        )
        record = {
            "evaluation": authoritative.model_dump(mode="json"),
            "facts": parsed.model_dump(mode="json"),
            "reviewer_warnings": list(warnings),
        }
        if supplements:
            record["supplements"] = [e.model_dump() for e in supplements]
        return ValidatedDecision(
            claim_id=claim.id,
            expected_revision=expected_revision,
            deliverable=deliverable,
            reviewer_warnings=warnings,
            facts=facts,
            evaluation=evaluation,
            proposal=proposal,
            host_warnings=host_warnings,
            record=record,
        )

    def publish(
        self, pending: ValidatedDecision, verification: RunVerification
    ) -> SavedDecision:
        """Write a pending decision of a verified run, or raise GateError.

        On a GateError nothing new is saved and any earlier decision is unchanged.
        """
        if not (
            isinstance(verification, RunVerification)
            and isinstance(verification.session_id, str)
            and verification.session_id
        ):
            raise GateError("NOT_VERIFIED", ["there is no verification for this run"])
        fresh = self.check(
            pending.claim_id,
            pending.facts,
            pending.evaluation,
            pending.proposal,
            expected_revision=pending.expected_revision,
            host_warnings=pending.host_warnings,
        )
        if fresh.deliverable.to_json() != pending.deliverable.to_json():
            raise GateError(
                "PENDING_DECISION_CHANGED",
                ["the checks no longer give the pending decision"],
            )
        saved_at = format_timestamp(self._clock())
        record = {
            "saved_at": saved_at,
            **fresh.record,
            "verification": {
                "status": "verified",
                "verified_at": saved_at,
                **asdict(verification),
            },
        }
        try:
            revision = self._decisions.write(
                fresh.claim_id,
                fresh.deliverable.to_json(),
                record,
                fresh.expected_revision,
            )
        except RevisionConflict as error:
            raise GateError("REVISION_CONFLICT", [str(error)]) from None
        except InconsistentDecision as error:
            raise GateError("DECISION_INCONSISTENT", [str(error)]) from None
        except StorageError as error:
            raise GateError("WRITE_FAILED", [str(error)]) from None
        return SavedDecision(revision, fresh.deliverable, fresh.reviewer_warnings)

    def save(
        self,
        claim_id: str,
        facts: object,
        evaluation: Evaluation,
        proposal: object,
        *,
        verification: RunVerification,
        expected_revision: int,
        host_warnings: tuple[str, ...] = (),
    ) -> SavedDecision:
        """``check`` and ``publish`` at once, for a caller that holds a verification.

        A review run never uses this: it is verified only after its tools ran.
        """
        pending = self.check(
            claim_id,
            facts,
            evaluation,
            proposal,
            expected_revision=expected_revision,
            host_warnings=host_warnings,
        )
        return self.publish(pending, verification)
