"""What the Streamlit interface (``app.py``) needs from the application.

This module imports no Streamlit and holds no financial rule. It reads claims and
decisions through the stores, saves claims through the intake functions of the
CLI, and starts live requests through ``run_review`` and ``run_follow_up``.

A live request runs on its own thread. Streamlit interrupts a page script when
the user clicks or navigates; the request must not be interrupted, repeated or
forgotten because of that. ``LiveRequests`` allows one at a time in this server
process.
"""

import asyncio
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import config, review_cli, sessions
from .agent import ReviewOutcome, RunStatus, run_follow_up, run_review
from .cli import _canonical_employee, _not_in_future, _save_submission
from .config import PROJECT_ROOT, ConfigError, Paths, ReviewSettings
from .engine import PURPOSE_ADVISORY
from .models import Claim, describe_errors, field_error, review_warnings
from .money import format_amount, parse_amount_text
from .review_context import ReviewContext, TurnMode
from .save_gate import GateError
from .storage import (
    ClaimStore,
    DecisionStore,
    SaveResult,
    StorageError,
    load_employee_directory,
    load_reference_keys,
    read_json,
)
from .terminal import safe_text
from .tool_errors import ToolFailure

_LOG = logging.getLogger("expense_reviewer.ui_service")

RUNTIME_VARIABLE = "EXPENSE_UI_RUNTIME_DIR"
DEFAULT_RUNTIME_DIR = PROJECT_ROOT / "ui_runtime"
# Committed files that nothing here may write into.
PROTECTED_DIRECTORIES = (PROJECT_ROOT / "results", PROJECT_ROOT / "data")

DECISIONS = ("approve", "reject", "needs_info", "escalate")
DESCRIPTION_REQUIRED = "Description is required."
_REVIEWED = "reviewed: "
_UNREADABLE = (StorageError, OSError, TypeError, KeyError, ValueError, ArithmeticError)


def runtime_paths(environ: Mapping[str, str]) -> Paths:
    """The UI's runtime directory: its own, unless the user chose another."""
    chosen = environ.get(RUNTIME_VARIABLE)
    directory = Path(chosen) if chosen else DEFAULT_RUNTIME_DIR
    directory = directory.resolve()
    for protected in PROTECTED_DIRECTORIES:
        if directory.is_relative_to(protected.resolve()):
            raise ConfigError(
                f"{RUNTIME_VARIABLE} must not be inside {protected.name}/"
            )
    return Paths(runtime_dir=directory)


# --- Reading ------------------------------------------------------------------


@dataclass(frozen=True)
class SavedView:
    """A claim's saved state. ``decision`` is set only if it is verified."""

    status: str
    revision: int | None = None
    decision: dict | None = None
    record: dict | None = None

    @property
    def outcome(self) -> str | None:
        return None if self.decision is None else self.decision["decision"]

    @property
    def amount(self) -> Decimal | None:
        if self.decision is None:
            return None
        return Decimal(self.decision["approved_amount_usd"])


def saved_view(paths: Paths, claim_id: str) -> SavedView:
    status = ClaimStore(paths).review_status(claim_id)
    if not status.startswith(_REVIEWED):
        return SavedView(status)
    try:
        revision, decision, record = DecisionStore(paths).load_current(claim_id)
        view = SavedView(status, revision, decision, record)
        if not view.amount.is_finite() or view.outcome not in DECISIONS:
            raise ValueError
    except _UNREADABLE:
        return SavedView("decision unreadable")
    return view


@dataclass(frozen=True)
class ReviewerNotes:
    """A saved revision's notes for the finance reviewer, grouped for display."""

    warnings: tuple[str, ...]
    purpose_notes: tuple[str, ...]  # advisory: not policy findings
    quoted_purposes: tuple[str, ...]  # as extracted from the claim; untrusted


def reviewer_notes(record: Mapping[str, Any]) -> ReviewerNotes:
    """Read a review record. Records saved before purposes existed have none."""
    warnings = [str(w) for w in record.get("reviewer_warnings") or []]
    items = (record.get("facts") or {}).get("items") or []
    return ReviewerNotes(
        tuple(w for w in warnings if not w.startswith(PURPOSE_ADVISORY)),
        tuple(
            w.removeprefix(PURPOSE_ADVISORY)
            for w in warnings
            if w.startswith(PURPOSE_ADVISORY)
        ),
        tuple(
            f"{item.get('description')}: {item['business_purpose_quote']}"
            for item in items
            if item.get("business_purpose_quote")
        ),
    )


@dataclass(frozen=True)
class Overview:
    claims: tuple[tuple[Claim, SavedView], ...]
    problems: tuple[str, ...]  # claim files that cannot be read

    @property
    def total(self) -> int:
        return len(self.claims)

    @property
    def reviewed(self) -> int:
        return sum(view.decision is not None for _, view in self.claims)

    @property
    def pending(self) -> int:
        return sum(view.status == "not reviewed" for _, view in self.claims)

    @property
    def needs_attention(self) -> int:
        """Claims with a decision file that cannot be trusted."""
        return self.total - self.reviewed - self.pending

    def count(self, decision: str) -> int:
        return sum(view.outcome == decision for _, view in self.claims)

    @property
    def recommended_usd(self) -> Decimal:
        amounts = (view.amount for _, view in self.claims if view.decision)
        return sum(amounts, Decimal("0.00"))


def overview(paths: Paths) -> Overview:
    claims, problems = ClaimStore(paths).load_all()
    return Overview(
        tuple((claim, saved_view(paths, claim.id)) for claim in claims),
        tuple(safe_text(problem) for problem in problems),
    )


# --- Intake -------------------------------------------------------------------


@dataclass(frozen=True)
class Submission:
    claim: Claim | None
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def _claim_warnings(paths: Paths, claim: Claim) -> tuple[str, ...]:
    try:
        currencies = load_reference_keys(paths.fx_rates_file)
    except StorageError as error:
        return (f"claim not checked for review problems ({error})",)
    return tuple(review_warnings(claim, currencies))


def form_choices(paths: Paths) -> tuple[list[str], list[str]]:
    """The employee names on record and the currencies with an exchange rate."""
    employees = load_employee_directory(paths.employees_file).values()
    return sorted(employees), sorted(load_reference_keys(paths.fx_rates_file))


def number_text(value: float | None) -> str:
    """A numeric widget's value as the text the amount rules read.

    ``repr`` keeps every digit the number holds, so nothing is rounded here: an
    amount with too many decimals is still refused.
    """
    return "" if value is None else format(Decimal(repr(value)), "f")


def submit_claim(paths: Paths, answers: Mapping[str, str | None]) -> Submission:
    """Validate form text with the CLI's intake rules, then save it.

    A manually entered claim also needs a description. The ``Claim`` schema does
    not require one, so imported and stored claims without it stay valid.
    Every problem is reported at once. Nothing is saved if there is any.
    """
    try:
        directory = load_employee_directory(paths.employees_file)
    except StorageError as error:
        return Submission(None, (str(error),))
    text = {name: (value or "").strip() for name, value in answers.items()}
    parsers = {
        "employee": lambda value: _canonical_employee(value, directory),
        "expense_date": _not_in_future,
        "category": str,
        "vendor": str,
        "amount": parse_amount_text,
        "currency": str.upper,
        "receipt": str,
        "pre_approval": lambda value: value or None,
        "description": str,
    }
    fields: dict[str, Any] = {}
    errors = []
    for name, parse in parsers.items():
        try:
            fields[name] = parse(text.get(name, ""))
        except ValueError as error:
            errors.append(f"{name}: {error}")
            continue
        problem = field_error(name, fields[name])
        if problem is not None:
            errors.append(f"{name}: {problem}")
    if not text.get("description"):
        errors.append(DESCRIPTION_REQUIRED)
    if errors:
        return Submission(None, tuple(errors))
    try:
        claim = _save_submission(ClaimStore(paths), fields)
    except ValidationError as error:
        return Submission(None, tuple(describe_errors(error)))
    except StorageError as error:
        return Submission(None, (str(error),))
    return Submission(claim, warnings=_claim_warnings(paths, claim))


@dataclass(frozen=True)
class ImportReport:
    imported: int = 0
    unchanged: int = 0
    errors: tuple[str, ...] = ()


def import_samples(paths: Paths) -> ImportReport:
    """Copy the original sample claims into the inbox; the file is only read."""
    try:
        items = read_json(paths.data_dir / "claims.json")
        directory = load_employee_directory(paths.employees_file)
    except StorageError as error:
        return ImportReport(errors=(str(error),))
    if not isinstance(items, list):
        return ImportReport(errors=("claims.json: expected a list of claims",))
    store = ClaimStore(paths)
    results, errors = [], []
    for position, item in enumerate(items, start=1):
        try:
            claim = Claim.model_validate(item)
            employee = _canonical_employee(claim.employee, directory)
            results.append(store.save(claim.model_copy(update={"employee": employee})))
        except ValidationError as error:
            errors.append(f"item {position}: {'; '.join(describe_errors(error))}")
        except (ValueError, StorageError) as error:
            errors.append(f"item {position}: {error}")
    return ImportReport(
        results.count(SaveResult.CREATED),
        results.count(SaveResult.UNCHANGED),
        tuple(errors),
    )


# --- Live requests ------------------------------------------------------------


def live_settings() -> ReviewSettings:
    """The same settings and environment checks as the CLI. Raises ConfigError."""
    settings = config.load_settings(os.environ, env_file=config.ENV_FILE)
    config.require_no_conflicting_variables(os.environ)
    return settings


class RequestKind(Enum):
    REVIEW = TurnMode.REVIEW
    QUESTION = TurnMode.QUESTION
    REEVALUATION = TurnMode.REEVALUATION


PHASES = {
    "accepted": "Request accepted; checking the configuration and the claim",
    "agent_started": "Agent started; the prompt was sent to the Claude API",
    "verifying": "The run ended; verifying it",
    "publishing": "Publishing through the save gate",
}
# The two line shapes that ``ToolTrace`` writes.
_CALL_LINE = re.compile(r"#(\d+) call\s+(\S+(?: \(not allowed\))?)(?: .*)?")
_RESULT_LINE = re.compile(r"#(\d+|\?) result (.+?): (.+)")


class Level(Enum):
    PHASE = "phase"
    CALL = "call"
    SUCCESS = "success"
    ERROR = "error"
    RETRY = "retry"


@dataclass(frozen=True)
class ProgressEvent:
    elapsed: float  # seconds since the request was accepted
    level: Level
    text: str  # a fixed phrase or a sanitized trace line


@dataclass
class LiveRequest:
    """One live request: what was asked and, once ``done``, how it ended."""

    runtime_dir: Path
    claim_id: str
    kind: RequestKind
    question: str | None = None
    events: list[ProgressEvent] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    # Tools whose latest result failed, to recognise another attempt.
    failed_tools: set[str] = field(default_factory=set)
    outcome: ReviewOutcome | None = None
    # Set instead of ``outcome`` when the run did not return one. Safe to show.
    error: str | None = None
    finished: threading.Event = field(default_factory=threading.Event)

    @property
    def done(self) -> bool:
        return self.finished.is_set()

    @property
    def elapsed(self) -> float:
        end = time.monotonic() if self.ended is None else self.ended
        return end - self.started

    @property
    def phase(self) -> str:
        """The latest phase reached."""
        phases = [e.text for e in list(self.events) if e.level is Level.PHASE]
        return phases[-1] if phases else PHASES["accepted"]

    def add(self, level: Level, text: str) -> None:
        self.events.append(ProgressEvent(self.elapsed, level, text))

    def reach(self, phase: str) -> None:
        self.add(Level.PHASE, PHASES[phase])

    def show(self, line: str) -> None:
        """Take one sanitized trace line, as the agent produces it.

        A call of a tool whose last result failed is marked as another attempt.
        That is all the host can observe about a recovery.
        """
        line = line.strip()
        call = _CALL_LINE.fullmatch(line)
        if call:
            tool = call.group(2)
            if tool in self.failed_tools:
                self.failed_tools.discard(tool)
                self.add(Level.RETRY, f"The agent calls {tool} again after an error")
            self.add(Level.CALL, line)
            return
        result = _RESULT_LINE.fullmatch(line)
        if result and result.group(3) == "ok":
            self.failed_tools.discard(result.group(2))
            self.add(Level.SUCCESS, line)
            return
        if result:
            self.failed_tools.add(result.group(2))
        self.add(Level.ERROR, line)


class State(Enum):
    """How a request stands. The value is the label shown."""

    RUNNING = "Execution in progress"
    PUBLISHED = "Verified decision published"
    ANSWERED = "Answer delivered after verification and screening"
    WITHHELD = "Answer withheld by the wording checks"
    UNVERIFIED = "Verification failed"
    NOT_PUBLISHED = "Verified, but publication failed"
    FAILED = "Execution failed"


_STATES = {
    RunStatus.PUBLISHED: State.PUBLISHED,
    RunStatus.ANSWERED: State.ANSWERED,
    RunStatus.ANSWER_WITHHELD: State.WITHHELD,
    RunStatus.UNVERIFIED: State.UNVERIFIED,
    RunStatus.NOT_PUBLISHED: State.NOT_PUBLISHED,
}


def request_state(request: LiveRequest) -> State:
    if not request.done:
        return State.RUNNING
    if request.outcome is None:
        return State.FAILED
    return _STATES.get(request.outcome.status, State.FAILED)


def _run_coroutine(coroutine: Coroutine) -> Any:
    """Run on a new event loop. On Windows it must be able to start processes."""
    if sys.platform == "win32":
        loop: asyncio.AbstractEventLoop = asyncio.ProactorEventLoop()
    else:
        loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coroutine)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            asyncio.set_event_loop(None)
            loop.close()


def _perform(paths: Paths, request: LiveRequest) -> ReviewOutcome:
    """One call of the existing orchestration: no retry and no new rule."""
    settings = live_settings()
    context = ReviewContext.start(paths, request.claim_id, mode=request.kind.value)
    shared = {
        "transport": review_cli.transport_factory(),
        "show": request.show,
        "progress": request.reach,
    }
    if request.kind is RequestKind.REVIEW:
        return _run_coroutine(run_review(context, settings, **shared))
    return _run_coroutine(
        run_follow_up(context, settings, question=request.question, **shared)
    )


def _describe_failure(error: Exception) -> str:
    if isinstance(error, ConfigError):
        return f"Configuration: {error}"
    if isinstance(error, sessions.SessionError):
        return (
            f"Session {error.code}: {error.message}. No new session was started."
        )
    if isinstance(error, ToolFailure):
        return error.message
    if isinstance(error, GateError):
        return f"{error.code}: {'; '.join(error.messages)}"
    # The type only: the text may hold private data.
    return f"The request stopped unexpectedly ({type(error).__name__})."


class LiveRequests:
    """The live requests of this server process, shared by every browser tab.

    Finished requests are kept in memory for display only. The conversation the
    model resumes is the SDK transcript that ``sessions`` manages.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: list[LiveRequest] = []

    @property
    def running(self) -> LiveRequest | None:
        with self._lock:
            return self._running()

    def _running(self) -> LiveRequest | None:
        return next((r for r in self._requests if not r.done), None)

    def start(
        self,
        paths: Paths,
        claim_id: str,
        kind: RequestKind,
        question: str | None = None,
        on_finish: Callable[[LiveRequest], object] | None = None,
    ) -> LiveRequest | None:
        """Start one request, or return None while another is still running.

        ``on_finish`` is called once, on the worker thread, with the ended
        request, before it is reported as done. It cannot change the outcome.
        """
        with self._lock:
            if self._running() is not None:
                return None
            request = LiveRequest(paths.runtime_dir, claim_id, kind, question)
            request.reach("accepted")
            # Not a daemon: stopping the server must not cut off a publication.
            worker = threading.Thread(
                target=self._work,
                args=(paths, request, on_finish),
                name="live-request",
            )
            worker.start()
            self._requests.append(request)
            return request

    @staticmethod
    def _work(
        paths: Paths,
        request: LiveRequest,
        on_finish: Callable[[LiveRequest], object] | None = None,
    ) -> None:
        try:
            request.outcome = _perform(paths, request)
        except Exception as error:
            request.error = _describe_failure(error)
        finally:
            if request.outcome is None and request.error is None:
                request.error = "The request was interrupted."
            request.ended = time.monotonic()
            if on_finish is not None:
                # ``request_state`` needs the request to count as ended.
                ended = replace(request, finished=threading.Event())
                ended.finished.set()
                try:
                    on_finish(ended)
                except Exception as error:  # the type only
                    _LOG.error("request not recorded: %s", type(error).__name__)
            request.finished.set()

    def history(
        self, paths: Paths, claim_id: str, *kinds: RequestKind
    ) -> list[LiveRequest]:
        """This claim's requests of the given kinds, oldest first."""
        with self._lock:
            return [
                r
                for r in self._requests
                if r.runtime_dir == paths.runtime_dir
                and r.claim_id == claim_id
                and r.kind in kinds
            ]


# Streamlit re-executes ``app.py`` on every interaction, but imports this module
# once, so there is one registry per server process.
REQUESTS = LiveRequests()


def usage_summary(outcome: ReviewOutcome) -> list[tuple[str, str]]:
    """Execution metadata as the SDK reported it."""
    usage = outcome.usage
    if usage is None:
        return [("Cost", "not reported; a request that was sent may be billed")]

    def shown(value: object) -> str:
        return "not reported" if value is None else str(value)

    cost = usage.total_cost_usd
    return [
        (
            "Estimated cost (not an invoice)",
            "not reported" if cost is None else f"USD {cost:.4f}",
        ),
        ("Turns", shown(usage.num_turns)),
        ("Duration (ms)", shown(usage.duration_ms)),
        ("API time (ms)", shown(usage.duration_api_ms)),
        *((name, str(count)) for name, count in usage.tokens),
    ]


def amount_text(amount: Decimal) -> str:
    return f"USD {format_amount(amount)}"
