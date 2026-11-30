"""Trusted state of one review: what it is bound to and what really ran.

Everything here is created and changed by host code. No tool accepts any of it as
an argument, and no tool returns the ledger or lets the model write to it.

The ledger holds **host-level** evidence only:

* ``in_process_handler``: a ``review`` tool handler ran to success in this process.
* ``external_result``: the host handed over a ``read_claim`` result, which was
  accepted only after matching it against the claim on disk.

Neither alone proves that the model's SDK conversation made or saw the call.
``sdk_evidence.py`` cross-checks the entries against the hooks and the message
stream after a run. Saving this state in a session record is a later increment:
for now it lives in memory.
"""

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from .config import Paths
from .engine import claim_digest
from .inbox_server import (
    QUALIFIED_TOOL_NAME as INBOX_READ_TOOL,
    claim_payload,
    load_inbox_claim,
    require_bound_claim_id,
)
from .models import Claim, Evaluation, validate_claim_id
from .policy_index import ARTICLE_IDS
from .save_gate import (
    GateError,
    RunVerification,
    SaveGate,
    SavedDecision,
    ValidatedDecision,
)
from .tool_errors import ToolFailure

REVIEW_SERVER_NAME = "review"

# Per review query (architecture section 4.5).
MAX_EVALUATIONS = 4  # successful evaluations
MAX_REJECTED_SAVES = 5  # a successful save also ends saving

PRECEDENCE_ARTICLE = "EX-200"
DETAIL_ARTICLES = tuple(a for a in ARTICLE_IDS if a != PRECEDENCE_ARTICLE)


def review_tool(name: str) -> str:
    """The name Claude Code gives a tool of the ``review`` server."""
    return f"mcp__{REVIEW_SERVER_NAME}__{name}"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def payload_digest(payload: object) -> str:
    """A digest of a JSON value that ignores key order and spacing."""
    return text_digest(json.dumps(payload, sort_keys=True, ensure_ascii=False))


class TurnMode(Enum):
    """What one query may do. The host chooses it; the model cannot change it."""

    REVIEW = "review"
    QUESTION = "question"  # a follow-up that only explains: nothing is written
    REEVALUATION = "reevaluation"  # a follow-up that may publish a new revision


class EvidenceSource(Enum):
    IN_PROCESS_HANDLER = "in_process_handler"
    EXTERNAL_RESULT = "external_result"


@dataclass(frozen=True)
class LedgerEntry:
    """One successful execution."""

    session_id: str
    claim_id: str
    tool_name: str
    result_digest: str  # the claim digest, the article id or a result hash
    claim_digest: str | None  # the claim content a claim lookup was made for
    source: EvidenceSource
    tool_use_id: str | None  # only the SDK knows it; None for handler evidence
    time: datetime
    # What was returned, for matching against the SDK messages: ``text_digest`` of
    # a handler result, or ``payload_digest`` of an external one.
    output_digest: str | None = None


class ExecutionLedger:
    """Append-only record of successful executions, written by host code only."""

    def __init__(
        self, session_id: str, claim_id: str, clock: Callable[[], datetime] = _utc_now
    ) -> None:
        self._session_id = session_id
        self._claim_id = claim_id
        self._clock = clock
        self._entries: list[LedgerEntry] = []

    @property
    def entries(self) -> tuple[LedgerEntry, ...]:
        return tuple(self._entries)

    def record(
        self,
        tool_name: str,
        result_digest: str,
        source: EvidenceSource,
        *,
        claim_digest: str | None = None,
        tool_use_id: str | None = None,
        output_digest: str | None = None,
    ) -> None:
        """Call only after a tool has succeeded."""
        self._entries.append(
            LedgerEntry(
                self._session_id,
                self._claim_id,
                tool_name,
                result_digest,
                claim_digest,
                source,
                tool_use_id,
                self._clock(),
                output_digest,
            )
        )

    def has(
        self,
        tool_name: str,
        *,
        result_digest: str | None = None,
        claim_digest: str | None = None,
    ) -> bool:
        return any(
            entry.session_id == self._session_id
            and entry.claim_id == self._claim_id
            and entry.tool_name == tool_name
            and result_digest in (None, entry.result_digest)
            and claim_digest in (None, entry.claim_digest)
            for entry in self._entries
        )


@dataclass(frozen=True)
class RecordedEvaluation:
    """A successful evaluation. The facts are kept as text so they cannot change."""

    facts_json: str
    evaluation: Evaluation

    @property
    def facts(self) -> object:
        return json.loads(self.facts_json)

    @property
    def classification(self) -> list[tuple[str, str]]:
        return sorted(
            (item["kind"], str(item["amount"])) for item in self.facts["items"]
        )


class ReviewContext:
    """One review, bound to one claim and its employee. Create it with ``start``.

    A new context is a new review query with new limits and no evidence.
    """

    def __init__(
        self,
        paths: Paths,
        claim_id: str,
        employee: str,
        session_id: str,
        expected_revision: int,
        clock: Callable[[], datetime] = _utc_now,
        mode: TurnMode = TurnMode.REVIEW,
    ) -> None:
        self._paths = paths
        self._mode = mode
        self._claim_id = claim_id
        self._employee = employee
        self._session_id = session_id
        self._expected_revision = expected_revision
        self._ledger = ExecutionLedger(session_id, claim_id, clock)
        self._evaluations: list[RecordedEvaluation] = []
        self._rejected_saves = 0
        self._run_started = False
        self._pending: ValidatedDecision | None = None
        self._published: SavedDecision | None = None
        self.gate = SaveGate(paths, clock)

    @classmethod
    def start(
        cls,
        paths: Paths,
        claim_id: str,
        *,
        session_id: str | None = None,
        clock: Callable[[], datetime] = _utc_now,
        mode: TurnMode = TurnMode.REVIEW,
    ) -> "ReviewContext":
        """Bind to a stored claim and capture the decision revision now.

        Raises ToolFailure if the claim cannot be loaded, and GateError if the
        saved decision is inconsistent or unreadable.
        """
        validate_claim_id(claim_id)
        claim = load_inbox_claim(paths, claim_id)
        revision = SaveGate(paths).current_revision(claim_id)
        return cls(
            paths,
            claim_id,
            claim.employee,
            session_id or str(uuid.uuid4()),
            revision,
            clock,
            mode,
        )

    def start_run(self) -> None:
        """Host only: one context serves one agent run, with its own limits."""
        if self._run_started or self._ledger.entries or self._pending is not None:
            raise ValueError("this review context has already been used")
        self._run_started = True

    # --- Fixed at the start ---------------------------------------------------

    @property
    def paths(self) -> Paths:
        return self._paths

    @property
    def claim_id(self) -> str:
        return self._claim_id

    @property
    def employee(self) -> str:
        return self._employee

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def mode(self) -> TurnMode:
        return self._mode

    @property
    def writes_allowed(self) -> bool:
        """Whether this query may evaluate and save."""
        return self._mode is not TurnMode.QUESTION

    def require_writes_allowed(self) -> None:
        if not self.writes_allowed:
            raise ToolFailure(
                "QUESTION_TURN",
                "this turn only answers a question: nothing can be evaluated or saved",
                "Use get_saved_decision and answer the question.",
            )

    @property
    def expected_revision(self) -> int:
        return self._expected_revision

    @property
    def ledger(self) -> ExecutionLedger:
        return self._ledger

    def require_bound(self, claim_id: object) -> None:
        require_bound_claim_id(claim_id, self._claim_id)

    def load_claim(self) -> Claim:
        """The bound claim as stored now, still for the bound employee."""
        claim = load_inbox_claim(self._paths, self._claim_id)
        if claim.employee != self._employee:
            raise ToolFailure(
                "CLAIM_CHANGED",
                "the claim no longer belongs to the employee this review is bound to",
                "This review cannot continue; report that the claim was not reviewed.",
            )
        return claim

    # --- Evidence from the external server -----------------------------------

    def record_inbox_result(
        self, result_text: str, *, is_error: bool, tool_use_id: str | None = None
    ) -> bool:
        """Host only: accept a ``read_claim`` result as evidence, or refuse it.

        The ``PostToolUse`` hook (``hooks.py``) calls this. It fails closed: an error
        result, or anything that is not exactly what the server returns for the
        claim now on disk, records nothing and returns False.
        """
        if is_error is not False:
            return False
        try:
            received = json.loads(result_text)
            claim = self.load_claim()
        except (TypeError, ValueError, RecursionError, ToolFailure):
            return False
        if received != claim_payload(claim):
            return False
        digest = claim_digest(claim)
        self._ledger.record(
            INBOX_READ_TOOL,
            digest,
            EvidenceSource.EXTERNAL_RESULT,
            claim_digest=digest,
            tool_use_id=tool_use_id,
            output_digest=payload_digest(received),
        )
        return True

    # --- Preconditions --------------------------------------------------------

    def missing_evidence(self, digest: str) -> list[str]:
        """The lookups still needed to evaluate the claim with this digest."""
        has = self._ledger.has
        missing = []
        if not has(INBOX_READ_TOOL, result_digest=digest):
            missing.append("read_claim for the current claim")
        article_tool = review_tool("read_policy_article")
        if not has(article_tool, result_digest=PRECEDENCE_ARTICLE):
            missing.append(f"read_policy_article {PRECEDENCE_ARTICLE}")
        if not any(has(article_tool, result_digest=a) for a in DETAIL_ARTICLES):
            missing.append("read_policy_article for at least one of EX-201 to EX-206")
        for name in ("get_employee_record", "find_related_claims"):
            if not has(review_tool(name), claim_digest=digest):
                missing.append(name)
        return missing

    def unread_articles(self, article_ids: tuple[str, ...]) -> list[str]:
        article_tool = review_tool("read_policy_article")
        return [
            f"read_policy_article {article_id}"
            for article_id in article_ids
            if not self._ledger.has(article_tool, result_digest=article_id)
        ]

    # --- Evaluations ----------------------------------------------------------

    @property
    def evaluations(self) -> tuple[RecordedEvaluation, ...]:
        return tuple(self._evaluations)

    @property
    def latest_evaluation(self) -> RecordedEvaluation | None:
        return self._evaluations[-1] if self._evaluations else None

    def add_evaluation(self, facts_json: str, evaluation: Evaluation) -> None:
        """Host only: the new evaluation replaces every earlier one for saving."""
        self._evaluations.append(RecordedEvaluation(facts_json, evaluation))

    @property
    def host_warnings(self) -> tuple[str, ...]:
        """For the human reviewer only."""
        classifications = [entry.classification for entry in self._evaluations]
        if any(other != classifications[0] for other in classifications[1:]):
            return (
                "item kinds or amounts changed between evaluations in this review; "
                "compare the facts with the claim",
            )
        return ()

    # --- Saving ---------------------------------------------------------------

    @property
    def rejected_saves(self) -> int:
        return self._rejected_saves

    @property
    def pending(self) -> ValidatedDecision | None:
        """The accepted proposal. It is not on disk and is not a review yet."""
        return self._pending

    @property
    def published(self) -> SavedDecision | None:
        return self._published

    def count_rejected_save(self) -> None:
        self._rejected_saves += 1

    def stage(self, pending: ValidatedDecision) -> None:
        """Host only: hold an accepted proposal until the run is verified."""
        self._pending = pending

    def publish(self, verification: RunVerification) -> SavedDecision:
        """Host only: write the pending decision of this verified run, once."""
        if (
            not self.writes_allowed
            or self._pending is None
            or self._published is not None
            or getattr(verification, "session_id", None) != self._session_id
        ):
            raise GateError("NOT_VERIFIED", ["this review has nothing it may publish"])
        self._published = self.gate.publish(self._pending, verification)
        return self._published

    def require_save_allowed(self) -> None:
        if self._pending is not None:
            message = "a decision has already been accepted in this review"
        elif self._rejected_saves >= MAX_REJECTED_SAVES:
            message = f"{MAX_REJECTED_SAVES} save attempts were rejected"
        else:
            return
        raise ToolFailure("SAVE_LIMIT", message, "Do not call save_decision again.")
