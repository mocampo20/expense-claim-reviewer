"""What a finance reviewer may do: AI reviews and human decisions.

AI requests go through the existing live-request registry and orchestration;
this module only authorizes them and records each execution.

A human decision may be more cautious than the AI recommendation, never more
generous than the policy engine's result:

* approval needs a current AI recommendation to approve, for at most its amount;
* a recommended escalation is mandatory: the claim can only be escalated to that
  target, or held for information;
* every decision needs a verified recommendation that reflects everything on the
  claim now.
"""

import json
import secrets
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import get_args

from pydantic import ValidationError

from .. import sessions, ui_service, validators
from ..engine import FactsError, claim_digest, evaluate, parse_facts
from ..models import (
    MAX_REPLY_LENGTH,
    Claim,
    EscalationTarget,
    Evaluation,
    normalize_name,
)
from ..money import format_amount, parse_amount_text
from ..prompts import MAX_QUESTION_LENGTH
from ..records import load_records
from ..storage import ClaimStore, StorageError
from . import directory, eventlog, workflow
from .auth import AuthorizationError, Permission, User
from .core import Portal, ServiceError
from .workflow import DECISION_LABELS, ClaimState, HumanDecision, Status

AI_STREAM = ("ai",)
DECISIONS = tuple(DECISION_LABELS)
ESCALATION_TARGETS = tuple(t for t in get_args(EscalationTarget) if t != "none")
MIN_JUSTIFICATION_LENGTH = 10
MAX_JUSTIFICATION_LENGTH = 2000
# Left in a template where the reviewer must write something.
PLACEHOLDER = "[write"
ZERO = Decimal("0.00")


# --- Reading ------------------------------------------------------------------


def _viewer(portal: Portal, token: str) -> User:
    return portal.auth.require(token, Permission.CLAIM_VIEW_ALL)


def _state(portal: Portal, claim_id: str) -> ClaimState:
    try:
        return workflow.load_state(portal, claim_id)
    except StorageError as error:
        raise ServiceError(str(error)) from None


def queue(
    portal: Portal,
    token: str,
    *,
    search: str = "",
    statuses: tuple[Status, ...] = (),
) -> tuple[list[ClaimState], list[str]]:
    _viewer(portal, token)
    states, problems = workflow.all_states(portal)
    wanted = (search or "").strip().casefold()

    def matches(state: ClaimState) -> bool:
        claim = state.claim
        text = " ".join(
            (claim.id, claim.employee, claim.vendor, claim.category, claim.description)
        ).casefold()
        return wanted in text and (not statuses or state.status in statuses)

    return [s for s in states if matches(s)], problems


@dataclass(frozen=True)
class ClaimDetail:
    state: ClaimState
    employee: directory.EmployeeState | None
    ai_history: list[workflow.AiRevision]
    executions: list[dict]
    # Information for the reviewer; the policy engine does not see these.
    portal_duplicates: list[tuple[str, str]]  # claim id, status
    other_authorized_usd: Decimal


def _twins(claim: Claim, states: list[ClaimState]) -> list[ClaimState]:
    """Other portal claims of this employee with the same vendor, date and money."""
    def key(c: Claim):
        return (
            normalize_name(c.employee), normalize_name(c.vendor), c.expense_date,
            c.amount, c.currency.strip().upper(),
        )

    return [s for s in states if s.claim.id != claim.id and key(s.claim) == key(claim)]


def claim_detail(portal: Portal, token: str, claim_id: str) -> ClaimDetail:
    _viewer(portal, token)
    state = _state(portal, claim_id)
    states, _ = workflow.all_states(portal)
    name = normalize_name(state.claim.employee)
    return ClaimDetail(
        state=state,
        employee=directory.find_by_name(portal.paths, state.claim.employee),
        ai_history=workflow.ai_history(portal, claim_id),
        executions=[
            e for e in executions(portal) if e.get("claim_id") == claim_id
        ],
        portal_duplicates=[
            (s.claim.id, s.status.value) for s in _twins(state.claim, states)
        ],
        other_authorized_usd=sum(
            (
                s.authorized_amount_usd
                for s in states
                if s.claim.id != claim_id
                and normalize_name(s.claim.employee) == name
                and s.authorized_amount_usd
            ),
            ZERO,
        ),
    )


@dataclass(frozen=True)
class CurrencyTotal:
    currency: str
    claims: int
    requested: Decimal  # in ``currency``
    approved_claims: int
    requested_of_approved: Decimal  # in ``currency``
    authorized_usd: Decimal


@dataclass(frozen=True)
class FinanceDashboard:
    total: int
    pending_ai_review: int
    pending_human_review: int
    needs_information: int
    new_information: int
    approved: int
    rejected: int
    escalated: int
    under_review: int
    attention: int
    totals: list[CurrencyTotal]
    problems: list[str]


def currency_totals(states: list[ClaimState]) -> list[CurrencyTotal]:
    """Requested amounts are never added across currencies."""
    grouped: dict[str, list[ClaimState]] = defaultdict(list)
    for state in states:
        grouped[state.claim.currency.strip().upper()].append(state)
    totals = []
    for currency, group in sorted(grouped.items()):
        approved = [s for s in group if s.status is Status.APPROVED]
        totals.append(
            CurrencyTotal(
                currency,
                len(group),
                sum((s.claim.amount for s in group), ZERO),
                len(approved),
                sum((s.claim.amount for s in approved), ZERO),
                sum((s.authorized_amount_usd for s in approved), ZERO),
            )
        )
    return totals


def dashboard(portal: Portal, token: str) -> FinanceDashboard:
    _viewer(portal, token)
    states, problems = workflow.all_states(portal)
    counts = Counter(s.status for s in states)
    return FinanceDashboard(
        total=len(states),
        pending_ai_review=counts[Status.SUBMITTED]
        + counts[Status.INFORMATION_SUBMITTED],
        pending_human_review=counts[Status.PENDING_HUMAN_REVIEW],
        needs_information=counts[Status.NEEDS_INFORMATION],
        new_information=counts[Status.INFORMATION_SUBMITTED],
        approved=counts[Status.APPROVED],
        rejected=counts[Status.REJECTED],
        escalated=counts[Status.ESCALATED],
        under_review=counts[Status.UNDER_REVIEW],
        attention=sum(s.ai_needs_attention for s in states),
        totals=currency_totals(states),
        problems=problems,
    )


# --- AI requests --------------------------------------------------------------

_KIND_PERMISSION = {
    ui_service.RequestKind.REVIEW: Permission.AI_REVIEW,
    ui_service.RequestKind.REEVALUATION: Permission.AI_REVIEW,
    ui_service.RequestKind.QUESTION: Permission.CHAT_FINANCE,
}


def _execution_record(request: ui_service.LiveRequest, run_id: str) -> dict:
    outcome = request.outcome
    usage = None if outcome is None else outcome.usage
    published = None if outcome is None else outcome.published
    return {
        "type": "ai_finished",
        "run_id": run_id,
        "kind": request.kind.name.lower(),
        "claim_id": request.claim_id,
        "state": ui_service.request_state(request).value,
        "outcome": None if outcome is None else outcome.status.value,
        "published_revision": None if published is None else published.revision,
        "verification_problems": []
        if outcome is None
        else list(outcome.report.problems),
        "cost_usd": None if usage is None else usage.total_cost_usd,
        "turns": None if usage is None else usage.num_turns,
        "duration_ms": None if usage is None else usage.duration_ms,
        "tokens": {} if usage is None else dict(usage.tokens),
        # Composed to be safe to show: no claim, reply or model text.
        "error": request.error,
    }


def start_ai_request(
    portal: Portal,
    token: str,
    claim_id: str,
    kind: ui_service.RequestKind,
    question: str | None = None,
) -> ui_service.LiveRequest:
    """Authorize and start one paid request through the existing orchestration."""
    user = portal.auth.require(token, _KIND_PERMISSION[kind])
    if kind is ui_service.RequestKind.QUESTION:
        question = (question or "").strip()
        if not question or len(question) > MAX_QUESTION_LENGTH:
            raise ServiceError(f"A question has 1 to {MAX_QUESTION_LENGTH} characters.")
    elif question is not None:
        raise ServiceError("This request takes no question.")
    try:
        ClaimStore(portal.paths).load(claim_id)
    except StorageError as error:
        raise ServiceError(str(error)) from None
    run_id = secrets.token_hex(8)

    def finished(request: ui_service.LiveRequest) -> None:
        portal.append(
            AI_STREAM,
            {**_execution_record(request, run_id), "actor": user.username},
        )

    with portal.lock:
        if ui_service.REQUESTS.running is not None:
            raise ServiceError("A live request is already running. Nothing new was sent.")
        # Recorded first: an interrupted run must still be visible.
        portal.append(
            AI_STREAM,
            {
                "type": "ai_started", "run_id": run_id, "actor": user.username,
                "kind": kind.name.lower(), "claim_id": claim_id,
            },
        )
        request = ui_service.REQUESTS.start(
            portal.paths, claim_id, kind, question, on_finish=finished
        )
    if request is None:
        portal.append(
            AI_STREAM,
            {"type": "ai_not_started", "run_id": run_id, "actor": user.username,
             "claim_id": claim_id},
        )
        raise ServiceError("A live request is already running. Nothing new was sent.")
    return request


def executions(portal: Portal) -> list[dict]:
    """One entry per started execution, oldest first. No result yet means it is
    running, or the server stopped before it ended."""
    events = eventlog.read(portal.paths, AI_STREAM)
    finished = {e["run_id"]: e for e in events if e["type"] == "ai_finished"}
    skipped = {e["run_id"] for e in events if e["type"] == "ai_not_started"}
    entries = []
    for event in events:
        if event["type"] != "ai_started" or event["run_id"] in skipped:
            continue
        end = finished.get(event["run_id"], {})
        entries.append(
            {
                **end,
                "run_id": event["run_id"],
                "started_at": event["time"],
                "finished_at": end.get("time"),
                "actor": event["actor"],
                "kind": event["kind"],
                "claim_id": event.get("claim_id"),
                "state": end.get("state", "No result recorded"),
                "cost_usd": end.get("cost_usd"),
            }
        )
    return entries


def open_chat_session(
    portal: Portal, token: str, claim_id: str, settings
) -> sessions.OpenSession:
    portal.auth.require(token, Permission.CHAT_FINANCE)
    return sessions.open_session(portal.paths, claim_id, settings)


# --- Human decisions ----------------------------------------------------------


@dataclass(frozen=True)
class Options:
    """What a reviewer may decide now, and why the rest is not possible."""

    allowed: tuple[str, ...]
    blocked: dict[str, str]
    max_amount_usd: Decimal  # the most an approval may authorize
    required_target: str | None  # of a mandatory escalation


def _all_blocked(reason: str) -> Options:
    return Options((), {d: reason for d in DECISIONS}, ZERO, None)


def _policy_result_unchanged(portal: Portal, state: ClaimState) -> bool:
    """Whether the engine, run now on the recorded facts, gives the same result.

    Administration can change grades, caps, month-to-date figures and
    pre-approvals after a review. The claim is then unchanged, but the
    recommendation no longer follows from the records.
    """
    try:
        recorded = state.ai.record["evaluation"]["evaluation_id"]
        fresh = evaluate(
            state.claim,
            parse_facts(state.ai.record["facts"]),
            load_records(portal.paths),
        )
    except (FactsError, StorageError, KeyError, TypeError, ValueError):
        return False
    return fresh.evaluation_id == recorded


def _options(portal: Portal, user: User, state: ClaimState) -> Options:
    claim = state.claim
    if user.employee_name and normalize_name(user.employee_name) == normalize_name(
        claim.employee
    ):
        return _all_blocked("You cannot decide your own claim.")
    if state.running:
        return _all_blocked("An AI review of this claim is running.")
    if state.ai.decision is None:
        return _all_blocked("A verified AI recommendation is needed first.")
    if not state.ai_current:
        return _all_blocked(
            "The claim has information the AI recommendation does not reflect. "
            "Run a reevaluation or a new review first."
        )
    if not _policy_result_unchanged(portal, state):
        return _all_blocked(
            "The employee records or policy result changed since the AI review. "
            "Run a new AI review first."
        )
    recommended = state.ai.decision["decision"]
    blocked: dict[str, str] = {}
    maximum, target = ZERO, None
    if recommended == "approve":
        maximum = state.ai.amount
        states, _ = workflow.all_states(portal)
        twin = next(
            (s for s in _twins(claim, states) if s.status is Status.APPROVED), None
        )
        if twin is not None:
            blocked["approve"] = (
                f"Possible duplicate of approved claim {twin.claim.id} (EX-205)."
            )
    elif recommended == "escalate":
        target = state.ai.decision["escalate_to"]
        reason = f"The policy requires escalation to {target}."
        blocked["approve"] = blocked["reject"] = reason
    else:
        blocked["approve"] = (
            "The policy checks did not find a reimbursable amount: the "
            f"recommendation is '{DECISION_LABELS[recommended]}'."
        )
    allowed = tuple(d for d in DECISIONS if d not in blocked)
    return Options(allowed, blocked, maximum, target)


def decision_options(portal: Portal, token: str, claim_id: str) -> Options:
    user = portal.auth.require(token, Permission.DECISION_RECORD)
    return _options(portal, user, _state(portal, claim_id))


def _template(claim: Claim, decision: str, amount: Decimal) -> str:
    name = claim.employee.split()[0]
    body = {
        "approve": f"Finance has approved USD {format_amount(amount)} for your claim "
        f"{claim.id}. This message is not a payment confirmation.",
        "reject": f"Finance has reviewed your claim {claim.id} and has not "
        "authorized any reimbursement.\nReason: [write the reason]",
        "needs_info": f"We cannot decide your claim {claim.id} yet.\n"
        "Please send: [write what is needed]",
        "escalate": f"Your claim {claim.id} needs a further review before a "
        "decision can be made.",
    }[decision]
    return f"Hi {name},\n\n{body}\n\n{validators.SIGNATURE}\n"


def proposed_responses(
    portal: Portal, token: str, claim_id: str, decision: str, amount: Decimal = ZERO
) -> dict[str, str]:
    """Starting texts for the reviewer. Nothing here is sent or published.

    The AI draft is offered only when the decision matches the recommendation;
    otherwise it would contradict the decision.
    """
    portal.auth.require(token, Permission.DECISION_RECORD)
    state = _state(portal, claim_id)
    texts = {"Standard template": _template(state.claim, decision, amount)}
    view = state.ai
    if (
        view.decision is not None
        and view.decision["decision"] == decision
        and (decision != "approve" or view.amount == amount)
    ):
        draft = view.decision["reply_to_employee"]
        if decision == "approve":
            # The draft calls the amount a recommendation awaiting a decision.
            texts["AI draft (worded as a recommendation)"] = draft
        else:
            texts = {"AI draft": draft, **texts}
    return texts


@dataclass(frozen=True)
class Draft:
    """What a reviewer entered, bound to what the reviewer was looking at."""

    claim_id: str
    ai_revision: int
    claim_digest: str
    decision: str
    amount_text: str
    escalate_to: str
    justification: str
    response: str


@dataclass(frozen=True)
class Checked:
    draft: Draft
    amount_usd: Decimal
    differs_from_ai: bool


class DecisionRefused(ServiceError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__(" ".join(problems))
        self.problems = problems


def _response_problems(
    portal: Portal, state: ClaimState, decision: str, amount: Decimal, response: str
) -> list[str]:
    """The existing screens for text an employee will read.

    One difference: after a person's approval, the response may say approved.
    """
    if not response.strip():
        return ["Write the response to the employee."]
    if len(response) > MAX_REPLY_LENGTH:
        return [f"The response has at most {MAX_REPLY_LENGTH} characters."]
    if PLACEHOLDER in response.casefold():
        return ["Replace the [write ...] placeholder in the response."]
    records = load_records(portal.paths)
    problems = validators.check_hard_stops(state.claim, records, response)
    if decision == "approve":
        problems = [p for p in problems if "FINAL_APPROVAL" not in p]
    try:
        evaluation = Evaluation.model_validate_json(
            json.dumps(state.ai.record["evaluation"], default=str)
        )
    except (ValidationError, KeyError, TypeError, ValueError):
        return [*problems, "The AI evaluation record cannot be read."]
    # Amounts must come from the evaluation, plus what the reviewer authorizes.
    changes: dict = {"decision": decision, "approved_amount_usd": amount}
    problems += validators.check_reply_money(
        state.claim, records, evaluation.model_copy(update=changes), response
    )
    if decision == "approve" and state.ai.amount != amount:
        stated = f"USD {format_amount(amount)}"
        if stated not in response:
            problems.append(f"State the authorized amount as {stated}.")
    lines = [line.strip() for line in response.splitlines() if line.strip()]
    if lines[-1] != validators.SIGNATURE:
        problems.append(f"The last line must be '{validators.SIGNATURE}'.")
    return problems


def _check(portal: Portal, user: User, state: ClaimState, draft: Draft) -> Checked:
    if draft.decision not in DECISIONS:
        raise DecisionRefused(["Choose a decision."])
    options = _options(portal, user, state)
    if draft.decision in options.blocked:
        raise DecisionRefused([options.blocked[draft.decision]])
    if (
        state.ai.revision != draft.ai_revision
        or claim_digest(state.claim) != draft.claim_digest
    ):
        raise DecisionRefused(
            ["The claim or the AI recommendation changed. Review it again."]
        )
    problems: list[str] = []
    amount = ZERO
    if draft.decision == "approve":
        try:
            amount = parse_amount_text(draft.amount_text)
        except ValueError as error:
            problems.append(f"Authorized amount: {error}.")
        else:
            if amount > options.max_amount_usd:
                problems.append(
                    "The authorized amount cannot exceed the policy result of "
                    f"USD {format_amount(options.max_amount_usd)}."
                )
    target = draft.escalate_to
    if draft.decision != "escalate":
        if target != "none":
            problems.append("Only an escalation has a target.")
    elif target not in ESCALATION_TARGETS:
        problems.append("Choose who the claim is escalated to.")
    elif options.required_target not in (None, target):
        problems.append(
            f"The policy requires escalation to {options.required_target}."
        )
    recommended = state.ai.decision
    differs = (
        draft.decision != recommended["decision"]
        or (draft.decision == "approve" and amount != state.ai.amount)
        or (draft.decision == "escalate" and target != recommended["escalate_to"])
    )
    justification = draft.justification.strip()
    if differs and len(justification) < MIN_JUSTIFICATION_LENGTH:
        problems.append(
            "This differs from the AI recommendation: give a justification of at "
            f"least {MIN_JUSTIFICATION_LENGTH} characters."
        )
    if len(justification) > MAX_JUSTIFICATION_LENGTH:
        problems.append(
            f"A justification has at most {MAX_JUSTIFICATION_LENGTH} characters."
        )
    if not problems:
        problems = _response_problems(
            portal, state, draft.decision, amount, draft.response
        )
    if problems:
        raise DecisionRefused(problems)
    return Checked(draft, amount, differs)


def check_decision(portal: Portal, token: str, draft: Draft) -> Checked:
    """The preview step. Writes nothing."""
    user = portal.auth.require(token, Permission.DECISION_RECORD)
    return _check(portal, user, _state(portal, draft.claim_id), draft)


def _publication(portal: Portal, user: User, claim_id: str, decision_id: int) -> None:
    portal.append(
        workflow.claim_stream(claim_id),
        {"type": "publication", "actor": user.username, "decision_id": decision_id},
    )


def record_decision(
    portal: Portal, token: str, draft: Draft, *, publish: bool
) -> HumanDecision:
    """Record a reviewer's decision; make it visible only if they authorize it."""
    user = portal.auth.require(token, Permission.DECISION_RECORD)
    if publish:
        portal.auth.require(token, Permission.DECISION_PUBLISH)
    with portal.lock:
        state = _state(portal, draft.claim_id)
        checked = _check(portal, user, state, draft)
        revision = next(
            r for r in workflow.ai_history(portal, draft.claim_id)
            if r.revision == draft.ai_revision
        )
        event = portal.append(
            workflow.claim_stream(draft.claim_id),
            {
                "type": "decision",
                "actor": user.username,
                "decision": draft.decision,
                "authorized_amount_usd": format_amount(checked.amount_usd),
                "escalate_to": draft.escalate_to,
                "justification": draft.justification.strip(),
                "response": draft.response,
                "differs_from_ai": checked.differs_from_ai,
                "ai_revision": draft.ai_revision,
                "ai_decision": state.ai.decision["decision"],
                "ai_amount_usd": format_amount(state.ai.amount),
                "ai_deliverable_sha256": revision.record["deliverable_sha256"],
                "claim_digest": draft.claim_digest,
                "supplements_seen": len(state.claim.supplements),
            },
        )
        if publish:
            _publication(portal, user, draft.claim_id, event["seq"])
        return next(
            d for d in _state(portal, draft.claim_id).decisions
            if d.decision_id == event["seq"]
        )


def publish_decision(
    portal: Portal, token: str, claim_id: str, decision_id: int
) -> None:
    """Publish a saved decision, if it still passes every check."""
    user = portal.auth.require(token, Permission.DECISION_PUBLISH)
    with portal.lock:
        state = _state(portal, claim_id)
        latest = state.decisions[-1] if state.decisions else None
        if latest is None or latest.decision_id != decision_id:
            raise ServiceError("Only the latest recorded decision can be published.")
        if latest.published:
            raise ServiceError("This decision is already published.")
        _check(
            portal, user, state,
            Draft(
                claim_id, latest.ai_revision, latest.claim_digest, latest.decision,
                format_amount(latest.authorized_amount_usd), latest.escalate_to,
                latest.justification, latest.response,
            ),
        )
        _publication(portal, user, claim_id, decision_id)


def add_reply(
    portal: Portal, token: str, claim_id: str, text: str, *, visible: bool
) -> None:
    """An internal note, or a message the reviewer authorizes the employee to see."""
    user = portal.auth.require(
        token,
        Permission.DECISION_PUBLISH if visible else Permission.DECISION_RECORD,
    )
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > MAX_JUSTIFICATION_LENGTH:
        raise ServiceError(f"A note has 1 to {MAX_JUSTIFICATION_LENGTH} characters.")
    with portal.lock:
        state = _state(portal, claim_id)
        if visible:
            # The same screens as any text an employee reads.
            problems = validators.check_hard_stops(
                state.claim, load_records(portal.paths), cleaned
            )
            if problems:
                raise DecisionRefused(problems)
        portal.append(
            workflow.claim_stream(claim_id),
            {
                "type": "comment", "actor": user.username, "author": "finance",
                "visibility": "employee" if visible else "internal", "text": cleaned,
            },
        )
