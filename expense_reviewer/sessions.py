"""Which SDK session belongs to which claim, and whether it may be resumed.

One record per claim: ``sessions/claims/<claim_id>.json``. The conversation itself
is the CLI's transcript under the application's ``CLAUDE_CONFIG_DIR``
(``sessions/claude/``). Both are git-ignored.

Every follow-up **forks** the recorded session under a new id chosen by the host.
The record moves to the new id only after the turn is verified, so a failed turn
is left on a branch that is never resumed. Its transcript stays on disk: this is
not deletion, and it does not undo an API request.

A session record carries **no evidence**: no ledger, evaluation or proposal. Each
turn gathers its own.

The transcript format belongs to the CLI. What is read from it here (JSON lines
with ``type``, ``sessionId`` and ``message.content``) has not been confirmed
against a transcript of a live run. Anything unexpected refuses the resume; it
never leads to a new session being used in its place.
"""

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

import claude_agent_sdk
from claude_agent_sdk import project_key_for_directory
from claude_agent_sdk._cli_version import __cli_version__
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import Paths, ReviewSettings
from .engine import claim_digest
from .models import Claim, format_timestamp, validate_claim_id
from .prompts import review_prompt
from .storage import (
    ClaimStore,
    DecisionStore,
    StorageError,
    contained_directory,
    is_verified_record,
    original_claim_sha256,
    replace_file_atomically,
)

# Far above any realistic conversation about one claim.
MAX_TRANSCRIPT_BYTES = 32 * 1024 * 1024
MAX_RECORD_BYTES = 1024 * 1024

TurnKind = Literal["review", "informational", "reevaluation", "adopted"]

_RUN_REVIEW = "Run the review command for this claim to start a new session."
_ADOPT = (
    "If the current decision comes from a verified run whose transcript is still "
    "here, run chat with --adopt-review-session to continue from that run."
)
# What --adopt-review-session may repair. Anything else needs a person.
ADOPTABLE = frozenset(("SESSION_MISSING", "SESSION_CORRUPT", "SESSION_STALE"))


class SessionError(Exception):
    """No session may be resumed. The message is safe to show."""

    def __init__(self, code: str, message: str, hint: str = _RUN_REVIEW) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.hint = code, message, hint


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


Count = Annotated[int, Field(ge=0)]
Cost = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
SessionId = Annotated[
    str,
    Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]


class Turn(_Strict):
    """One verified turn. Its session was forked from the one before it."""

    session_id: SessionId
    kind: TurnKind
    completed_at: str
    reported_cost_usd: Cost | None


class SessionRecord(_Strict):
    schema_version: Literal[1]
    claim_id: str
    employee: str
    original_claim_sha256: Digest
    origin: Literal["review", "adopted_from_review_record"]
    origin_session_id: SessionId
    # The only session that may be resumed: the last verified one.
    session_id: SessionId
    transcript_sha256: Digest
    model: str
    cwd: str
    config_dir: str
    sdk_version: str | None  # None: adopted, and the run did not record it
    cli_version: str | None
    # The verified decision this conversation belongs to.
    decision_revision: Annotated[int, Field(ge=1)]
    decision_sha256: Digest
    decision_session_id: SessionId
    turns: Annotated[list[Turn], Field(min_length=1)]
    # Sum of what the SDK reported, including failed turns. Not an invoice.
    reported_cost_usd: Cost
    turns_without_cost: Count


@dataclass(frozen=True)
class OpenSession:
    """A session that passed every check, with the claim as it stands now."""

    record: SessionRecord
    claim: Claim
    revision: int
    # Whether the claim holds information the current decision was not made with.
    claim_changed_since_decision: bool


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# --- Files --------------------------------------------------------------------


def record_path(paths: Paths, claim_id: str) -> Path:
    validate_claim_id(claim_id)
    return contained_directory(paths, paths.session_records) / f"{claim_id}.json"


def transcript_path(paths: Paths, session_id: str) -> Path:
    """Where the CLI keeps a session started in our working directory.

    Both the directory and the project key are derived, never taken from a record.
    """
    if str(uuid.UUID(session_id)) != session_id:
        raise ValueError("not a session id")
    projects = contained_directory(paths, paths.claude_config) / "projects"
    key = project_key_for_directory(paths.workspace.resolve())
    return projects / key / f"{session_id}.jsonl"


def _first_prompt(entries: list[dict]) -> str | None:
    """The text of the first message a user (here: this application) sent."""
    for entry in entries:
        if entry.get("type") != "user" or entry.get("isMeta"):
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            texts = [
                block.get("text")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            content = "".join(texts) if all(isinstance(t, str) for t in texts) else None
        return content if isinstance(content, str) else None
    return None


def inspect_transcript(paths: Paths, session_id: str, claim_id: str) -> str:
    """The digest of a usable transcript of this claim, or SessionError.

    Usable: JSON lines holding a conversation of this session whose **first**
    message is this claim's review prompt. A fork carries its history, so a
    session of another claim, and a new empty session that only received a
    follow-up, both fail that last test.
    """
    missing = SessionError(
        "TRANSCRIPT_MISSING",
        "the SDK transcript of the session is not available, so it cannot be resumed",
    )
    corrupt = SessionError(
        "TRANSCRIPT_CORRUPT", "the SDK transcript of the session cannot be read"
    )
    try:
        path = transcript_path(paths, session_id)
        if path.resolve() != path:
            raise corrupt
        if not path.is_file():
            raise missing
        if path.stat().st_size > MAX_TRANSCRIPT_BYTES:
            raise corrupt
        content = path.read_bytes()
        entries = [
            json.loads(line)
            for line in content.decode("utf-8").split("\n")
            if line.strip()
        ]
    except (OSError, StorageError, ValueError, RecursionError):
        raise corrupt from None
    if not all(isinstance(entry, dict) for entry in entries):
        raise corrupt
    own = {e.get("type") for e in entries if e.get("sessionId") == session_id}
    if not {"user", "assistant"} <= own:
        raise corrupt
    if _first_prompt(entries) != review_prompt(claim_id):
        raise SessionError(
            "TRANSCRIPT_NOT_THIS_CLAIM",
            "the transcript does not begin with the review of this claim",
        )
    return hashlib.sha256(content).hexdigest()


def load_record(paths: Paths, claim_id: str) -> SessionRecord:
    corrupt = SessionError(
        "SESSION_CORRUPT", "the session record of this claim is not valid", _ADOPT
    )
    try:
        path = record_path(paths, claim_id)
        if path.is_symlink():
            raise corrupt
        if not path.exists():
            raise SessionError(
                "SESSION_MISSING",
                "no follow-up session is saved for this claim",
                f"{_ADOPT} Otherwise: {_RUN_REVIEW}",
            )
        if path.stat().st_size > MAX_RECORD_BYTES:
            raise corrupt
        record = SessionRecord.model_validate_json(path.read_bytes())
    except (OSError, StorageError, ValueError, ValidationError):
        raise corrupt from None
    if record.claim_id != claim_id:
        raise SessionError(
            "SESSION_CLAIM_MISMATCH", "the session record belongs to another claim"
        )
    return record


def _write(paths: Paths, record: SessionRecord) -> SessionRecord:
    try:
        replace_file_atomically(
            record_path(paths, record.claim_id), record.model_dump_json(indent=2) + "\n"
        )
    except (OSError, StorageError):
        raise SessionError(
            "SESSION_NOT_SAVED", "the session record cannot be written", _ADOPT
        ) from None
    return record


# --- The claim and its verified decision --------------------------------------


def _load_claim(paths: Paths, claim_id: str) -> Claim:
    try:
        return ClaimStore(paths).load(claim_id)
    except (StorageError, OSError):
        raise SessionError(
            "CLAIM_UNREADABLE",
            "the claim or its supplemental information cannot be read",
            "A person must inspect the files in inbox/.",
        ) from None


def _verified_decision(paths: Paths, claim_id: str) -> tuple[int, dict]:
    """The current revision and its review record, only if verified."""
    unusable = SessionError(
        "DECISION_UNUSABLE",
        "there is no readable, verified decision for this claim",
    )
    try:
        current = DecisionStore(paths).load_current(claim_id)
    except (StorageError, OSError, ValueError):
        raise unusable from None
    if current is None or not is_verified_record(current[2], claim_id):
        raise unusable
    return current[0], current[2]


def _evaluated_digest(review_record: dict) -> object:
    evaluation = review_record.get("evaluation")
    return evaluation.get("claim_digest") if isinstance(evaluation, dict) else None


# --- Opening ------------------------------------------------------------------


def open_session(paths: Paths, claim_id: str, settings: ReviewSettings) -> OpenSession:
    """Every precondition of a resume. Reads only; raises SessionError."""
    validate_claim_id(claim_id)
    claim = _load_claim(paths, claim_id)
    record = load_record(paths, claim_id)
    if (
        record.employee != claim.employee
        or record.original_claim_sha256 != original_claim_sha256(claim)
    ):
        raise SessionError(
            "SESSION_CLAIM_CHANGED",
            "the stored claim is not the one this session reviewed",
        )
    if record.cwd != str(paths.workspace.resolve()) or record.config_dir != str(
        paths.claude_config.resolve()
    ):
        raise SessionError(
            "SESSION_LOCATION_CHANGED",
            "the session was created in another directory; the SDK keys "
            "transcripts by directory",
            "Move the files back, or run the review command again.",
        )
    if record.model != settings.model:
        raise SessionError(
            "SESSION_MODEL_DIFFERS",
            "REVIEW_MODEL differs from the model of this session",
            f"Set REVIEW_MODEL to the session's model, or: {_RUN_REVIEW}",
        )
    revision, review_record = _verified_decision(paths, claim_id)
    if (
        revision != record.decision_revision
        or review_record.get("deliverable_sha256") != record.decision_sha256
        or review_record["verification"]["session_id"] != record.decision_session_id
    ):
        raise SessionError(
            "SESSION_STALE",
            "the session record does not belong to the current verified decision",
            _ADOPT,
        )
    if inspect_transcript(paths, record.session_id, claim_id) != record.transcript_sha256:
        raise SessionError(
            "TRANSCRIPT_CHANGED",
            "the transcript changed after its last verified turn, so it may hold "
            "something unverified",
        )
    return OpenSession(
        record,
        claim,
        revision,
        _evaluated_digest(review_record) != claim_digest(claim),
    )


# --- Recording ----------------------------------------------------------------


def record_review(
    paths: Paths,
    claim_id: str,
    session_id: str,
    settings: ReviewSettings,
    cost: float | None,
    clock: Callable[[], datetime] = _utc_now,
) -> SessionRecord:
    """Start the claim's session from a review that was verified and published.

    ``session_id`` is the one the SDK reported. It replaces any earlier session
    of this claim.
    """
    claim = _load_claim(paths, claim_id)
    revision, review_record = _verified_decision(paths, claim_id)
    if review_record["verification"]["session_id"] != session_id:
        raise SessionError(
            "SESSION_STALE", "the current decision comes from another run", _ADOPT
        )
    transcript = inspect_transcript(paths, session_id, claim_id)
    turn = Turn(
        session_id=session_id,
        kind="review",
        completed_at=format_timestamp(clock()),
        reported_cost_usd=cost,
    )
    return _write(
        paths,
        SessionRecord(
            schema_version=1,
            claim_id=claim_id,
            employee=claim.employee,
            original_claim_sha256=original_claim_sha256(claim),
            origin="review",
            origin_session_id=session_id,
            session_id=session_id,
            transcript_sha256=transcript,
            model=settings.model,
            cwd=str(paths.workspace.resolve()),
            config_dir=str(paths.claude_config.resolve()),
            sdk_version=claude_agent_sdk.__version__,
            cli_version=__cli_version__,
            decision_revision=revision,
            decision_sha256=review_record["deliverable_sha256"],
            decision_session_id=session_id,
            turns=[turn],
            reported_cost_usd=cost or 0.0,
            turns_without_cost=int(cost is None),
        ),
    )


def adopt_review_session(
    paths: Paths,
    claim_id: str,
    settings: ReviewSettings,
    *,
    write: bool = True,
    clock: Callable[[], datetime] = _utc_now,
) -> SessionRecord:
    """Rebuild a missing or outdated record from the current verified decision.

    For a review made before sessions were saved, or one whose record was lost.
    Every value comes from the verified review record, the claim, today's paths or
    the transcript itself; unknown SDK versions stay None. The transcript must be
    present under our own directory. Its digest is taken now, so this cannot show
    that it is unchanged since the run. Turns after that run are not included.
    """
    try:
        open_session(paths, claim_id, settings)
    except SessionError as error:
        if error.code not in ADOPTABLE:
            raise
    else:
        raise SessionError(
            "ADOPT_NOT_NEEDED",
            "a usable session record already exists",
            "Run chat without --adopt-review-session.",
        )
    claim = _load_claim(paths, claim_id)
    revision, review_record = _verified_decision(paths, claim_id)
    stamp = review_record["verification"]
    session_id = stamp["session_id"]
    try:
        if str(uuid.UUID(session_id)) != session_id:
            raise ValueError
    except ValueError:
        raise SessionError(
            "DECISION_UNUSABLE", "the review record holds no usable session id"
        ) from None
    if stamp.get("model") != settings.model:
        raise SessionError(
            "SESSION_MODEL_DIFFERS",
            "REVIEW_MODEL differs from the model of the verified run",
            f"Set REVIEW_MODEL to that model, or: {_RUN_REVIEW}",
        )
    if _evaluated_digest(review_record) != claim_digest(claim):
        raise SessionError(
            "SESSION_CLAIM_CHANGED",
            "the claim changed after the verified decision was made",
        )
    transcript = inspect_transcript(paths, session_id, claim_id)
    cost = stamp.get("total_cost_usd")
    # The review record was read with exact decimals.
    cost = None if cost is None or not 0 <= float(cost) < float("inf") else float(cost)
    record = SessionRecord(
        schema_version=1,
        claim_id=claim_id,
        employee=claim.employee,
        original_claim_sha256=original_claim_sha256(claim),
        origin="adopted_from_review_record",
        origin_session_id=session_id,
        session_id=session_id,
        transcript_sha256=transcript,
        model=settings.model,
        cwd=str(paths.workspace.resolve()),
        config_dir=str(paths.claude_config.resolve()),
        sdk_version=None,
        cli_version=None,
        decision_revision=revision,
        decision_sha256=review_record["deliverable_sha256"],
        decision_session_id=session_id,
        turns=[
            Turn(
                session_id=session_id,
                kind="adopted",
                completed_at=format_timestamp(clock()),
                reported_cost_usd=cost,
            )
        ],
        reported_cost_usd=cost or 0.0,
        turns_without_cost=int(cost is None),
    )
    return _write(paths, record) if write else record


def require_head(paths: Paths, parent: SessionRecord) -> SessionRecord:
    """The record as stored now, provided no other turn has moved it."""
    current = load_record(paths, parent.claim_id)
    if current.session_id != parent.session_id:
        raise SessionError(
            "SESSION_MOVED",
            "another turn changed this claim's session while this one ran",
            "Run one chat per claim at a time.",
        )
    return current


def commit_turn(
    paths: Paths,
    parent: SessionRecord,
    session_id: str,
    transcript_sha256: str,
    kind: TurnKind,
    cost: float | None,
    *,
    decision: tuple[int, str] | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> SessionRecord:
    """Move the record to a verified turn's session. ``decision`` is the
    (revision, deliverable digest) that turn published, if it published one."""
    current = require_head(paths, parent)
    turn = Turn(
        session_id=session_id,
        kind=kind,
        completed_at=format_timestamp(clock()),
        reported_cost_usd=cost,
    )
    changes = {
        "session_id": session_id,
        "transcript_sha256": transcript_sha256,
        "turns": [*current.turns, turn],
        "reported_cost_usd": current.reported_cost_usd + (cost or 0.0),
        "turns_without_cost": current.turns_without_cost + (cost is None),
    }
    if decision is not None:
        changes["decision_revision"], changes["decision_sha256"] = decision
        changes["decision_session_id"] = session_id
    return _write(paths, SessionRecord(**{**dict(current), **changes}))


def note_failed_turn(paths: Paths, parent: SessionRecord, cost: float | None) -> bool:
    """Count a failed turn's cost. The session to resume does **not** change."""
    try:
        current = require_head(paths, parent)
        changes = {
            "reported_cost_usd": current.reported_cost_usd + (cost or 0.0),
            "turns_without_cost": current.turns_without_cost + (cost is None),
        }
        _write(paths, SessionRecord(**{**dict(current), **changes}))
    except SessionError:
        return False
    return True


def published_digest(paths: Paths, claim_id: str) -> tuple[int, str]:
    """The (revision, deliverable digest) of the current verified decision."""
    revision, review_record = _verified_decision(paths, claim_id)
    return revision, review_record["deliverable_sha256"]
