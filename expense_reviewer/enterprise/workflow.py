"""The business lifecycle of a claim, kept apart from the AI decision.

No status is stored. It is derived from records that are only ever added to:

* the AI recommendation revisions that the save gate published (unchanged here);
* the supplements of the claim;
* the claim's event stream: submission, comments, human decisions and their
  publication.

So an AI recommendation can never become a human decision: only a person's
decision event, followed by a publication, gives a claim a final status.
"""

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from .. import ui_service
from ..engine import claim_digest
from ..models import Claim, validate_claim_id
from ..storage import (
    ClaimStore,
    StorageError,
    contained_directory,
    is_verified_record,
    read_json,
)
from . import eventlog
from .core import Portal

CLAIMS = "claims"
_REVISION_NAME = re.compile(r"r([1-9][0-9]{0,5})\.json")


class Status(Enum):
    SUBMITTED = "Submitted"
    UNDER_REVIEW = "Under Review"
    PENDING_HUMAN_REVIEW = "Pending Human Review"
    NEEDS_INFORMATION = "Needs Information"
    INFORMATION_SUBMITTED = "Information Submitted"
    APPROVED = "Approved"
    REJECTED = "Rejected"
    ESCALATED = "Escalated"


PENDING_STATUSES = (
    Status.SUBMITTED,
    Status.UNDER_REVIEW,
    Status.PENDING_HUMAN_REVIEW,
    Status.INFORMATION_SUBMITTED,
)

DECISION_STATUS = {
    "approve": Status.APPROVED,
    "reject": Status.REJECTED,
    "needs_info": Status.NEEDS_INFORMATION,
    "escalate": Status.ESCALATED,
}
DECISION_LABELS = {
    "approve": "Approve",
    "reject": "Reject",
    "needs_info": "Request additional information",
    "escalate": "Escalate",
}


@dataclass(frozen=True)
class HumanDecision:
    """One decision a finance reviewer recorded. It is never edited."""

    decision_id: int
    claim_id: str
    reviewer: str
    decided_at: str
    decision: str
    authorized_amount_usd: Decimal
    escalate_to: str
    justification: str
    response: str
    differs_from_ai: bool
    ai_revision: int
    ai_decision: str
    ai_amount_usd: Decimal
    ai_deliverable_sha256: str
    claim_digest: str
    supplements_seen: int
    published_at: str | None = None
    published_by: str | None = None

    @property
    def published(self) -> bool:
        return self.published_at is not None


def claim_stream(claim_id: str) -> tuple[str, str]:
    validate_claim_id(claim_id)
    return (CLAIMS, claim_id)


def claim_events(portal: Portal, claim_id: str) -> list[dict]:
    return eventlog.read(portal.paths, claim_stream(claim_id))


def human_decisions(events: list[dict], claim_id: str) -> tuple[HumanDecision, ...]:
    """Oldest first, each with its publication if it has one."""
    publications = {
        e["decision_id"]: e for e in events if e["type"] == "publication"
    }
    found = []
    for event in events:
        if event["type"] != "decision":
            continue
        publication = publications.get(event["seq"])
        found.append(
            HumanDecision(
                decision_id=event["seq"],
                claim_id=claim_id,
                reviewer=event["actor"],
                decided_at=event["time"],
                decision=event["decision"],
                authorized_amount_usd=Decimal(event["authorized_amount_usd"]),
                escalate_to=event["escalate_to"],
                justification=event["justification"],
                response=event["response"],
                differs_from_ai=event["differs_from_ai"],
                ai_revision=event["ai_revision"],
                ai_decision=event["ai_decision"],
                ai_amount_usd=Decimal(event["ai_amount_usd"]),
                ai_deliverable_sha256=event["ai_deliverable_sha256"],
                claim_digest=event["claim_digest"],
                supplements_seen=event["supplements_seen"],
                published_at=None if publication is None else publication["time"],
                published_by=None if publication is None else publication["actor"],
            )
        )
    return tuple(found)


@dataclass(frozen=True)
class ClaimState:
    claim: Claim
    ai: ui_service.SavedView  # ``ai.decision`` is set only if verified
    events: tuple[dict, ...]
    decisions: tuple[HumanDecision, ...]
    running: bool
    status: Status

    @property
    def published(self) -> HumanDecision | None:
        """The latest decision the employee may see."""
        return next((d for d in reversed(self.decisions) if d.published), None)

    @property
    def ai_current(self) -> bool:
        """A verified recommendation that reflects everything now on the claim."""
        if self.ai.decision is None:
            return False
        evaluation = self.ai.record.get("evaluation")
        return isinstance(evaluation, dict) and evaluation.get(
            "claim_digest"
        ) == claim_digest(self.claim)

    @property
    def ai_needs_attention(self) -> bool:
        """A decision file that cannot be trusted."""
        return self.ai.decision is None and self.ai.status != "not reviewed"

    @property
    def authorized_amount_usd(self) -> Decimal | None:
        """Only while the claim's current status is a published approval."""
        if self.status is not Status.APPROVED:
            return None
        return self.published.authorized_amount_usd


def derive_status(
    claim: Claim,
    ai: ui_service.SavedView,
    decisions: tuple[HumanDecision, ...],
    running: bool,
) -> Status:
    if running:
        return Status.UNDER_REVIEW
    published = next((d for d in reversed(decisions) if d.published), None)
    ai_revision = ai.revision if ai.decision is not None else None
    # How many supplements somebody who decided on the claim has already had.
    seen = [0 if published is None else published.supplements_seen]
    if ai_revision is not None:
        seen.append(len(ai.record.get("supplements") or []))
    if len(claim.supplements) > max(seen):
        return Status.INFORMATION_SUBMITTED
    if ai_revision is not None and (
        published is None or published.ai_revision < ai_revision
    ):
        return Status.PENDING_HUMAN_REVIEW
    if published is not None:
        return DECISION_STATUS[published.decision]
    return Status.SUBMITTED


def review_running(portal: Portal, claim_id: str) -> bool:
    request = ui_service.REQUESTS.running
    return (
        request is not None
        and request.runtime_dir == portal.paths.runtime_dir
        and request.claim_id == claim_id
        and request.kind
        in (ui_service.RequestKind.REVIEW, ui_service.RequestKind.REEVALUATION)
    )


def state_of(portal: Portal, claim: Claim) -> ClaimState:
    running = review_running(portal, claim.id)
    ai = ui_service.saved_view(portal.paths, claim.id)
    events = tuple(claim_events(portal, claim.id))
    decisions = human_decisions(list(events), claim.id)
    return ClaimState(
        claim, ai, events, decisions, running,
        derive_status(claim, ai, decisions, running),
    )


def load_state(portal: Portal, claim_id: str) -> ClaimState:
    return state_of(portal, ClaimStore(portal.paths).load(claim_id))


def all_states(portal: Portal) -> tuple[list[ClaimState], list[str]]:
    """Every readable claim, newest submission first, and what could not be read."""
    claims, problems = ClaimStore(portal.paths).load_all()
    states = []
    for claim in claims:
        try:
            states.append(state_of(portal, claim))
        except StorageError as error:
            problems.append(f"{claim.id}: {error}")
    states.sort(key=lambda s: (s.claim.submitted_on, s.claim.submitted_at), reverse=True)
    return states, problems


@dataclass(frozen=True)
class AiRevision:
    """One published AI recommendation, exactly as the save gate recorded it."""

    revision: int
    saved_at: str
    verified: bool
    deliverable: dict
    record: dict


def ai_history(portal: Portal, claim_id: str) -> list[AiRevision]:
    validate_claim_id(claim_id)
    directory = contained_directory(portal.paths, portal.paths.reviews) / claim_id
    if not directory.is_dir():
        return []
    numbers = sorted(
        int(m.group(1))
        for m in (_REVISION_NAME.fullmatch(p.name) for p in directory.iterdir())
        if m
    )
    history = []
    for number in numbers:
        record = read_json(directory / f"r{number}.json")
        try:
            deliverable = _parse_deliverable(record["deliverable"])
            history.append(
                AiRevision(
                    number,
                    str(record.get("saved_at", "")),
                    is_verified_record(record, claim_id),
                    deliverable,
                    record,
                )
            )
        except (KeyError, TypeError, ValueError):
            raise StorageError(f"{claim_id}: review record {number} is not valid") from None
    return history


def _parse_deliverable(text: str) -> dict:
    content = json.loads(text, parse_float=Decimal)
    if not isinstance(content, dict):
        raise ValueError("not a decision")
    return content
