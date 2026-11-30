"""What a signed-in employee may do, restricted to their own claims.

Every function takes a session token. The employee's identity comes only from
that session: no argument can name another employee. What is returned is built
field by field from a list of what an employee may see, so AI recommendations,
unpublished decisions, justifications, flags and reviewer notes have no way in.

The employee chat's tools call these same functions.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from .. import ui_service
from ..models import MAX_SUPPLEMENTS, Claim, normalize_name
from ..money import format_amount
from ..policy_index import load_policy_index
from ..storage import (
    ClaimStore,
    StorageError,
    SupplementStore,
    load_reference_keys,
    supplement_text_problem,
)
from . import directory, workflow
from .auth import AuthorizationError, Permission, User
from .core import Portal, ServiceError
from .workflow import DECISION_LABELS, PENDING_STATUSES, ClaimState, Status

NOT_FOUND = "There is no such claim in your account."
MAX_COMMENT_LENGTH = 1000
OTHER_CATEGORY = "other"

# value stored on the claim, label shown, policy article, its section heading
_CATEGORY_SOURCES = (
    ("meals", "Business meals", "EX-201", "Business meals"),
    ("client entertainment", "Client entertainment", "EX-201", "Client entertainment"),
    ("flights", "Travel: flights", "EX-202", "Flights"),
    ("hotel", "Travel: hotels", "EX-202", "Hotels"),
    ("per diem", "Travel: per diem", "EX-202", "Per diem"),
    ("ground transport", "Travel: ground transport", "EX-202", "Ground transport"),
    ("parking", "Travel: airport parking", "EX-202", "Parking"),
    ("equipment", "Equipment purchases", "EX-203", "Equipment purchases"),
    ("software", "Software and subscriptions", "EX-203", "Software and subscriptions"),
)


@dataclass(frozen=True)
class Category:
    value: str
    label: str
    article: str | None


def categories(portal: Portal) -> list[Category]:
    """The categories whose section the loaded policy still has, then Other."""
    index = load_policy_index(portal.paths)
    found = [
        Category(value, label, article)
        for value, label, article, heading in _CATEGORY_SOURCES
        if f"## {heading}" in index.get(article).text.splitlines()
    ]
    return [*found, Category(OTHER_CATEGORY, "Other", None)]


def currencies(portal: Portal) -> list[str]:
    return sorted(load_reference_keys(portal.paths.fx_rates_file))


# --- Ownership ----------------------------------------------------------------


def _employee(portal: Portal, token: str, permission: Permission) -> User:
    user = portal.auth.require(token, permission)
    if user.employee_name is None:
        raise AuthorizationError("This account has no employee record.")
    return user


def _owns(user: User, claim: Claim) -> bool:
    return normalize_name(claim.employee) == normalize_name(user.employee_name)


def _owned_claim(portal: Portal, user: User, claim_id: str) -> Claim:
    """Another employee's claim and a missing one give the same answer."""
    try:
        claim = ClaimStore(portal.paths).load(claim_id)
    except StorageError:
        raise AuthorizationError(NOT_FOUND) from None
    if not _owns(user, claim):
        portal.auth.audit("access_denied", user.username, permission="CLAIM_OWNERSHIP")
        raise AuthorizationError(NOT_FOUND)
    return claim


# --- The employee's view ------------------------------------------------------


@dataclass(frozen=True)
class PublishedDecision:
    decision: str  # approve, reject, needs_info or escalate
    label: str
    authorized_amount_usd: Decimal
    response: str
    published_at: str


@dataclass(frozen=True)
class HistoryEntry:
    time: str
    what: str
    detail: str


@dataclass(frozen=True)
class EmployeeClaim:
    """Everything about one claim that its employee may see, and nothing else."""

    claim_id: str
    submitted_at: str
    expense_date: str
    category: str
    vendor: str
    amount: Decimal
    currency: str
    receipt: str
    pre_approval: str | None
    description: str
    status: Status
    supplements: tuple[tuple[str, str, str], ...]  # id, confirmed at, text
    comments: tuple[tuple[str, str, str], ...]  # time, from, text
    decisions: tuple[PublishedDecision, ...]  # published only, oldest first
    authorized_amount_usd: Decimal | None
    history: tuple[HistoryEntry, ...]
    information_blocked: str | None  # why information cannot be added now


_DECISION_WORDS = {
    "approve": "Approved",
    "reject": "Rejected",
    "needs_info": "More information needed",
    "escalate": "Escalated for further review",
}


def _published(decision: workflow.HumanDecision) -> PublishedDecision:
    return PublishedDecision(
        decision.decision,
        _DECISION_WORDS[decision.decision],
        decision.authorized_amount_usd,
        decision.response,
        decision.published_at,
    )


def _comment_author(event: dict) -> str | None:
    if event["type"] != "comment" or event.get("visibility") != "employee":
        return None
    return "You" if event.get("author") == "employee" else "Finance"


def _information_blocked(state: ClaimState) -> str | None:
    if state.status is Status.UNDER_REVIEW:
        return "The claim is under review right now. Try again in a few minutes."
    if state.status is Status.APPROVED:
        return "The claim has an approved decision. You can still add a comment."
    if len(state.claim.supplements) >= MAX_SUPPLEMENTS:
        return f"The claim already holds {MAX_SUPPLEMENTS} additions."
    return None


def _view(state: ClaimState) -> EmployeeClaim:
    claim = state.claim
    comments = tuple(
        (e["time"], author, e["text"])
        for e in state.events
        if (author := _comment_author(e)) is not None
    )
    published = tuple(_published(d) for d in state.decisions if d.published)
    history = [HistoryEntry(claim.submitted_at, "Claim submitted", "")]
    history += [
        HistoryEntry(s.confirmed_at, f"Information added ({s.id})", s.text)
        for s in claim.supplements
    ]
    history += [
        HistoryEntry(time, f"Comment from {author}", text)
        for time, author, text in comments
    ]
    history += [
        HistoryEntry(
            d.published_at,
            f"Decision published: {d.label}",
            f"Authorized amount: USD {format_amount(d.authorized_amount_usd)}",
        )
        for d in published
    ]
    return EmployeeClaim(
        claim_id=claim.id,
        submitted_at=claim.submitted_at,
        expense_date=claim.expense_date.isoformat(),
        category=claim.category,
        vendor=claim.vendor,
        amount=claim.amount,
        currency=claim.currency,
        receipt=claim.receipt,
        pre_approval=claim.pre_approval,
        description=claim.description,
        status=state.status,
        supplements=tuple((s.id, s.confirmed_at, s.text) for s in claim.supplements),
        comments=comments,
        decisions=published,
        authorized_amount_usd=state.authorized_amount_usd,
        history=tuple(sorted(history, key=lambda h: h.time)),
        information_blocked=_information_blocked(state),
    )


def my_claims(
    portal: Portal, token: str, status: Status | None = None
) -> list[EmployeeClaim]:
    user = _employee(portal, token, Permission.CLAIM_VIEW_OWN)
    states, _ = workflow.all_states(portal)
    return [
        _view(s)
        for s in states
        if _owns(user, s.claim) and status in (None, s.status)
    ]


def my_claim(portal: Portal, token: str, claim_id: str) -> EmployeeClaim:
    user = _employee(portal, token, Permission.CLAIM_VIEW_OWN)
    claim = _owned_claim(portal, user, claim_id)
    return _view(workflow.state_of(portal, claim))


@dataclass(frozen=True)
class EmployeeDashboard:
    total: int
    pending: int
    needs_information: int
    approved: int
    rejected: int
    escalated: int
    authorized_usd: Decimal  # of claims whose current status is Approved


def dashboard(portal: Portal, token: str) -> EmployeeDashboard:
    claims = my_claims(portal, token)
    counts = Counter(c.status for c in claims)
    return EmployeeDashboard(
        total=len(claims),
        pending=sum(counts[s] for s in PENDING_STATUSES),
        needs_information=counts[Status.NEEDS_INFORMATION],
        approved=counts[Status.APPROVED],
        rejected=counts[Status.REJECTED],
        escalated=counts[Status.ESCALATED],
        authorized_usd=sum(
            (c.authorized_amount_usd for c in claims if c.authorized_amount_usd),
            Decimal("0.00"),
        ),
    )


# --- Changes ------------------------------------------------------------------


def create_claim(
    portal: Portal,
    token: str,
    answers: Mapping[str, str | None],
    other_category: str = "",
) -> ui_service.Submission:
    """Save a claim for the signed-in employee. It never starts an AI review."""
    user = _employee(portal, token, Permission.CLAIM_SUBMIT_OWN)
    chosen = (answers.get("category") or "").strip()
    errors = []
    allowed = {c.value for c in categories(portal)}
    if chosen and chosen not in allowed:
        errors.append("category: choose one of the listed categories")
    elif chosen == OTHER_CATEGORY:
        detail = " ".join((other_category or "").split())
        if not detail:
            errors.append("category: describe the other category")
        chosen = f"{OTHER_CATEGORY}: {detail}"
    currency = (answers.get("currency") or "").strip().upper()
    if currency and currency not in currencies(portal):
        errors.append("currency: choose one of the listed currencies")
    if errors:
        return ui_service.Submission(None, tuple(errors))
    with portal.lock:
        result = ui_service.submit_claim(
            portal.paths,
            # Whatever the caller sent as the employee is replaced.
            {**answers, "category": chosen, "employee": user.employee_name},
        )
        if result.claim is not None:
            portal.append(
                workflow.claim_stream(result.claim.id),
                {"type": "submitted", "actor": user.username},
            )
    return result


def clean_comment(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        raise ServiceError("Write a comment first.")
    if len(cleaned) > MAX_COMMENT_LENGTH:
        raise ServiceError(f"A comment has at most {MAX_COMMENT_LENGTH} characters.")
    return cleaned


def add_comment(portal: Portal, token: str, claim_id: str, text: str) -> None:
    """A message to Finance. It changes no claim information."""
    user = _employee(portal, token, Permission.CLAIM_UPDATE_OWN)
    cleaned = clean_comment(text)
    with portal.lock:
        _owned_claim(portal, user, claim_id)
        portal.append(
            workflow.claim_stream(claim_id),
            {
                "type": "comment", "actor": user.username, "author": "employee",
                "visibility": "employee", "text": cleaned,
            },
        )


def check_information(portal: Portal, token: str, claim_id: str, text: str) -> str:
    """The preview step: validate and return exactly what would be recorded."""
    user = _employee(portal, token, Permission.CLAIM_UPDATE_OWN)
    claim = _owned_claim(portal, user, claim_id)
    state = workflow.state_of(portal, claim)
    blocked = _information_blocked(state)
    if blocked is not None:
        raise ServiceError(blocked)
    cleaned = (text or "").strip()
    problem = supplement_text_problem(cleaned)
    if problem is not None:
        raise ServiceError(f"This cannot be recorded: {problem}.")
    if any(entry.text == cleaned for entry in claim.supplements):
        raise ServiceError("This information is already recorded.")
    return cleaned


def add_information(portal: Portal, token: str, claim_id: str, text: str) -> str:
    """Record text the employee has confirmed, through the existing store.

    Call it only from the confirmation step. All preview checks run again.
    """
    with portal.lock:
        if check_information(portal, token, claim_id, text) != text:
            raise ServiceError("The text differs from the preview. Preview it again.")
        user = portal.auth.require(token, Permission.CLAIM_UPDATE_OWN)
        state = workflow.load_state(portal, claim_id)
        try:
            entry = SupplementStore(portal.paths).add(
                claim_id,
                text,
                confirmed_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                decision_revision=state.ai.revision or 0,
                session_id="employee-portal",
            )
        except StorageError as error:
            raise ServiceError(str(error)) from None
        portal.append(
            workflow.claim_stream(claim_id),
            {"type": "information_added", "actor": user.username,
             "supplement_id": entry.id},
        )
    return entry.id


def my_preapprovals(portal: Portal, token: str) -> list[tuple[str, str, Decimal]]:
    """The employee's own active pre-approvals, for filling in a claim."""
    user = _employee(portal, token, Permission.CLAIM_SUBMIT_OWN)
    record = directory.find(portal.paths, user.employee_id)
    return [(a.id, a.type, a.max_usd) for a in record.preapprovals if a.active]
