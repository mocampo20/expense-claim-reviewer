"""Sanitized audit log: ``logs/audit/<claim_id>.jsonl``, one object per line.

The log says what was attempted and how it ended. It is **not** evidence: nothing
reads it back to allow an evaluation or a save (that is the execution ledger).

Sanitizing is by allow-list. A value is written only when it belongs to a closed
set or has a narrow machine-made shape; anything else is reduced to its size.
Claim text, facts, search queries, replies, amounts, employee data, tool results,
error messages and credentials are never written.
"""

import json
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, get_args

from .config import Paths
from .models import DecisionName, EscalationTarget, Flag, format_timestamp
from .models import validate_claim_id
from .policy_index import ARTICLE_IDS
from .storage import StorageError, append_line, contained_directory

OTHER = "[other]"

EVENTS = frozenset(
    (
        "attempted",  # PreToolUse saw the call
        "denied",  # the guard refused it
        "succeeded",  # a result that reports success
        "failed",  # an error result or a failed call
        "evidence_accepted",
        "evidence_rejected",
        "inconsistent",  # the SDK's account does not hold together
        "run_verified",
        "run_unverified",
        "halted",  # the host stopped the run
        "published",  # a verified decision was written
        "publish_failed",  # a verified decision could not be written
        "resume_requested",  # a follow-up turn resumes an earlier session
        "resume_unproven",  # the new transcript did not show the earlier history
        "answered",  # a verified follow-up answer; nothing was published
        "answer_withheld",
    )
)

_TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,99}")
_TOOL_USE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_SESSION_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,59}")
_EVALUATION_ID = re.compile(r"EVAL-[0-9A-F]{4,64}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class AuditError(Exception):
    """A record could not be written. The caller must fail closed."""


def _matching(pattern: re.Pattern[str], value: object) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and pattern.fullmatch(value) else OTHER


def _one_of(allowed: tuple[str, ...], value: object) -> str:
    return value if isinstance(value, str) and value in allowed else OTHER


def _each_of(allowed: tuple[str, ...], value: object) -> object:
    if not isinstance(value, list):
        return OTHER
    return [_one_of(allowed, entry) for entry in value[:20]]


def _size(value: object) -> str:
    """Describe a withheld value without any of it."""
    try:
        length = len(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError, RecursionError):
        return "[withheld]"
    return f"[withheld: {length} characters]"


_CHECKED_FIELDS: dict[str, Callable[[object], object]] = {
    "article_id": lambda value: _one_of(ARTICLE_IDS, value),
    "decision": lambda value: _one_of(get_args(DecisionName), value),
    "escalate_to": lambda value: _one_of(get_args(EscalationTarget), value),
    "flags": lambda value: _each_of(get_args(Flag), value),
    "policy_refs": lambda value: _each_of(ARTICLE_IDS, value),
    "evaluation_id": lambda value: _matching(_EVALUATION_ID, value),
    "claim_digest": lambda value: _matching(_DIGEST, value),
}
# Named so that a reader sees they were sent; their content is never written.
_WITHHELD_FIELDS = (
    "query",
    "facts",
    "reply_to_employee",
    "escalation_reason",
    "approved_amount_usd",
    "amount",
    "currency",
)


def sanitize_input(tool_input: object, bound_claim_id: str) -> dict[str, Any]:
    """The only form in which a tool input may be logged."""
    if not isinstance(tool_input, dict):
        return {"input": OTHER}
    clean: dict[str, Any] = {}
    unknown = 0
    for name, value in tool_input.items():
        if name == "claim_id":
            # Another id is not repeated: it may be another employee's claim.
            clean[name] = bound_claim_id if value == bound_claim_id else OTHER
        elif name in _CHECKED_FIELDS:
            clean[name] = _CHECKED_FIELDS[name](value)
        elif name in _WITHHELD_FIELDS:
            clean[name] = _size(value)
        else:
            unknown += 1  # even the name could carry text
    if unknown:
        clean["unknown_fields"] = unknown
    return clean


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AuditLog:
    """The log of one review. Written by host code only."""

    def __init__(
        self,
        paths: Paths,
        session_id: str,
        claim_id: str,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        validate_claim_id(claim_id)
        self._paths = paths
        self._session_id = session_id
        self._claim_id = claim_id
        self._clock = clock

    def record(
        self,
        event: str,
        *,
        tool: object = None,
        tool_use_id: object = None,
        tool_input: object = None,
        code: object = None,
        duration_ms: object = None,
    ) -> None:
        """Append one record, or raise AuditError."""
        if event not in EVENTS:
            raise ValueError(f"unknown audit event: {event}")
        entry: dict[str, Any] = {
            "time": format_timestamp(self._clock()),
            "session_id": _matching(_SESSION_ID, self._session_id),
            "claim_id": self._claim_id,
            "event": event,
        }
        if tool is not None:
            entry["tool"] = _matching(_TOOL_NAME, tool)
        if tool_use_id is not None:
            entry["tool_use_id"] = _matching(_TOOL_USE_ID, tool_use_id)
        if tool_input is not None:
            entry["input"] = sanitize_input(tool_input, self._claim_id)
        if code is not None:
            entry["code"] = _matching(_CODE, code)
        if type(duration_ms) is int and duration_ms >= 0:
            entry["duration_ms"] = duration_ms
        try:
            directory = contained_directory(self._paths, self._paths.audit)
            append_line(
                directory / f"{self._claim_id}.jsonl",
                json.dumps(entry, ensure_ascii=True),
            )
        except (OSError, StorageError):
            raise AuditError("the audit log cannot be written") from None
