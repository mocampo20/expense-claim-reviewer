"""SDK hooks: the ``PreToolUse`` guard, the audit hooks and the evidence adapter.

One ``ReviewHooks`` belongs to one ``ReviewContext``. It keeps, per tool-use id,
what the guard decided and how the call ended, so that ``sdk_evidence.py`` can
compare that with the message stream and the execution ledger.

``PostToolUse`` is also the only caller of ``ReviewContext.record_inbox_result``.

Rules that make this fail closed:

* the guard returns a denial or ``{}``; it never returns "allow", so the SDK's own
  allow-list and ``dontAsk`` mode still apply;
* every matcher uses ``on_failure="block"``;
* an unwritable audit log, or an account from the SDK that does not hold together,
  is a *problem*: it fails the run, and from then on the guard denies every call.

The callbacks never await, so concurrent callbacks cannot interleave.
"""

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from claude_agent_sdk import HookMatcher

from .audit import AuditError, AuditLog
from .records import load_records
from .review_context import INBOX_READ_TOOL, ReviewContext, payload_digest, review_tool
from .review_server import CLAIM_TOOL_NAMES, QUALIFIED_TOOL_NAMES, SAVE_TOOL
from .validators import check_hard_stops

ALLOWED_TOOLS: tuple[str, ...] = (INBOX_READ_TOOL, *QUALIFIED_TOOL_NAMES)
CLAIM_BOUND_TOOLS = frozenset(
    (INBOX_READ_TOOL, *(review_tool(name) for name in CLAIM_TOOL_NAMES))
)
SAVE_DECISION_TOOL = review_tool(SAVE_TOOL)
# Refused in a question turn, which must not change any decision.
DECIDING_TOOLS = frozenset((review_tool("evaluate_claim"), SAVE_DECISION_TOOL))

# Serialized size of one tool input; far above any realistic facts or reply.
MAX_TOOL_INPUT_CHARS = 100_000
HOOK_TIMEOUT_SECONDS = 30.0

_TOOL_USE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_ERROR_CODE = re.compile(r'"code":\s*"([A-Z][A-Z0-9_]{0,59})"')

_LOG = logging.getLogger("expense_reviewer.hooks")

# Fixed texts: nothing from the call is repeated back.
_DENIAL_MESSAGES = {
    "SUBAGENT_CALL": "Subagents are not allowed.",
    "SESSION_MISMATCH": "This call does not belong to this review.",
    "BAD_TOOL_USE_ID": "This call cannot be tracked.",
    "TOOL_NOT_ALLOWED": "This tool is not available in a claim review.",
    "INVALID_INPUT": "The tool input is not valid.",
    "INPUT_TOO_LARGE": "The tool input is too large.",
    "CLAIM_NOT_AUTHORIZED": "Only the claim under review can be accessed. "
    "Use the claim id given in the task.",
    "REPLY_HARD_STOP": "The reply breaks a rule for text shown to employees",
    "RUN_COMPROMISED": "This review can no longer be verified. Stop and report "
    "that the claim was not reviewed.",
    "QUESTION_TURN": "This turn only answers a question. Nothing can be evaluated "
    "or saved.",
    "GUARD_ERROR": "The call could not be checked.",
}


def parse_tool_result(response: object) -> tuple[str, bool] | None:
    """Return (text, is_error) from a recognised MCP result shape, else None.

    The SDK types ``tool_response`` as ``Any`` and stream content as a string or a
    list of blocks. Recognised: the text itself, a list with one text block, or an
    object holding either of those as ``content`` with an optional error flag.
    Anything else is unrecognised and therefore never evidence.
    """
    is_error = False
    if isinstance(response, dict):
        if "content" not in response or set(response) - {
            "content",
            "isError",
            "is_error",
        }:
            return None
        for flag in ("isError", "is_error"):
            value = response.get(flag, False)
            if not isinstance(value, bool):
                return None
            is_error = is_error or value
        response = response["content"]
    if isinstance(response, str):
        return response, is_error
    if isinstance(response, list) and len(response) == 1:
        block = response[0]
        if (
            isinstance(block, dict)
            and set(block) == {"type", "text"}
            and block["type"] == "text"
            and isinstance(block["text"], str)
        ):
            return block["text"], is_error
    return None


def success_payload(text: str, is_error: bool) -> dict[str, Any] | None:
    """The payload of a successful result of ours: not an error, and ``ok`` true."""
    if is_error:
        return None
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if isinstance(payload, dict) and payload.get("ok") is True:
        return payload
    return None


def _error_code(text: object) -> str | None:
    """Only the code of our error envelope; never the message."""
    found = _ERROR_CODE.search(text) if isinstance(text, str) else None
    return found.group(1) if found else None


@dataclass
class ToolCall:
    """What the hooks saw of one tool use."""

    tool_name: str
    input_digest: str | None
    denial: str | None  # the guard's reason code, or None if it let the call pass
    outcome: str | None = None  # "succeeded", "failed" or "unverified"


class ReviewHooks:
    def __init__(self, context: ReviewContext, audit: AuditLog | None = None) -> None:
        self.context = context
        self.audit = audit or AuditLog(
            context.paths, context.session_id, context.claim_id
        )
        self._calls: dict[str, ToolCall] = {}
        self._problems: list[str] = []

    @property
    def calls(self) -> dict[str, ToolCall]:
        return dict(self._calls)

    @property
    def problems(self) -> tuple[str, ...]:
        """Codes of everything that makes this run unverifiable."""
        return tuple(self._problems)

    def matchers(self) -> dict[str, list[HookMatcher]]:
        """The ``ClaudeAgentOptions.hooks`` value. No matcher filters by tool name."""

        def blocking(callback):
            return HookMatcher(
                matcher=None,
                hooks=[callback],
                timeout=HOOK_TIMEOUT_SECONDS,
                on_failure="block",
            )

        return {
            # Two matchers: they run concurrently and do not depend on each other.
            "PreToolUse": [blocking(self.guard), blocking(self.audit_attempt)],
            "PostToolUse": [blocking(self.post_tool_use)],
            "PostToolUseFailure": [blocking(self.post_tool_use_failure)],
        }

    def halt(self, code: str) -> None:
        """Host only: the run is being stopped. The guard denies every later call
        and the run can no longer verify."""
        self._problems.append(code)
        self._write("halted", code=code)

    def record_event(self, event: str, code: str | None = None) -> bool:
        """Host only: audit a publication event. False if it could not be written."""
        return self._write(event, code=code)

    def record_verdict(self, problems: list[str]) -> bool:
        """Log the result of verifying a run. False if it could not be written."""
        try:
            if not problems:
                self.audit.record("run_verified")
            for code in problems:
                self.audit.record("run_unverified", code=code)
        except AuditError:
            self._flag("AUDIT_FAILED")
            return False
        return True

    # --- Shared -------------------------------------------------------------

    def _flag(self, code: str, tool_use_id: object = None) -> None:
        self._problems.append(code)
        _LOG.warning("review cannot be verified: %s", code)
        if code != "AUDIT_FAILED":
            self._write("inconsistent", tool_use_id=tool_use_id, code=code)

    def _write(self, event: str, **fields: Any) -> bool:
        try:
            self.audit.record(event, **fields)
        except AuditError:
            self._flag("AUDIT_FAILED")
            return False
        return True

    # --- PreToolUse ----------------------------------------------------------

    def _denial(self, data: dict, tool_use_id: object) -> tuple[str | None, str]:
        """Return (reason code, extra safe detail); (None, "") lets the call pass."""
        if self._problems:
            return "RUN_COMPROMISED", ""
        if data.get("agent_id") is not None:
            return "SUBAGENT_CALL", ""
        if data.get("session_id") != self.context.session_id:
            return "SESSION_MISMATCH", ""
        if tool_use_id is None:
            return "BAD_TOOL_USE_ID", ""
        tool_name = data.get("tool_name")
        if tool_name not in ALLOWED_TOOLS:
            return "TOOL_NOT_ALLOWED", ""
        if tool_name in DECIDING_TOOLS and not self.context.writes_allowed:
            return "QUESTION_TURN", ""
        tool_input = data.get("tool_input")
        if not isinstance(tool_input, dict):
            return "INVALID_INPUT", ""
        if len(json.dumps(tool_input, ensure_ascii=False)) > MAX_TOOL_INPUT_CHARS:
            return "INPUT_TOO_LARGE", ""
        if tool_name in CLAIM_BOUND_TOOLS:
            if tool_input.get("claim_id") != self.context.claim_id:
                return "CLAIM_NOT_AUTHORIZED", ""
        if tool_name == SAVE_DECISION_TOOL:
            reply = tool_input.get("reply_to_employee")
            if not isinstance(reply, str):
                return "INVALID_INPUT", ""
            broken = check_hard_stops(
                self.context.load_claim(), load_records(self.context.paths), reply
            )
            if broken:  # rule codes and fixed texts; they never quote the reply
                return "REPLY_HARD_STOP", "; ".join(broken)
        return None, ""

    async def guard(self, data: dict, tool_use_id: str | None, _context: Any) -> dict:
        """Deny what must not run. ``{}`` means no opinion."""
        tool_name, call_id, digest = None, None, None
        try:
            tool_name = data.get("tool_name")
            offered = data.get("tool_use_id")
            if (
                isinstance(offered, str)
                and _TOOL_USE_ID.fullmatch(offered)
                and tool_use_id in (None, offered)
            ):
                call_id = offered
            if call_id in self._calls:
                self._flag("REUSED_TOOL_USE_ID", call_id)
            code, detail = self._denial(data, call_id)
            if code is None:
                digest = payload_digest(data["tool_input"])
        except Exception as error:  # a guard that cannot decide must deny
            _LOG.error("guard crashed: %s", type(error).__name__)
            code, detail = "GUARD_ERROR", ""

        if call_id is not None and call_id not in self._calls:
            self._calls[call_id] = ToolCall(str(tool_name), digest, code)
        if code is None:
            return {}

        # A refused save is still an attempt: it counts against the save limit.
        if tool_name == SAVE_DECISION_TOOL and self.context.pending is None:
            self.context.count_rejected_save()
        self._write(
            "denied",
            tool=tool_name,
            tool_use_id=call_id,
            tool_input=data.get("tool_input") if isinstance(data, dict) else None,
            code=code,
        )
        message = _DENIAL_MESSAGES[code]
        if detail:
            message = f"{message}: {detail}"
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"{code}: {message}",
            }
        }

    async def audit_attempt(
        self, data: dict, tool_use_id: str | None, _context: Any
    ) -> dict:
        """Log that a call was attempted. Raising blocks the call."""
        try:
            self.audit.record(
                "attempted",
                tool=data.get("tool_name"),
                tool_use_id=data.get("tool_use_id"),
                tool_input=data.get("tool_input"),
            )
        except AuditError:
            self._flag("AUDIT_FAILED")
            raise
        return {}

    # --- PostToolUse and PostToolUseFailure -----------------------------------

    def _finished_call(
        self, data: dict, tool_use_id: str | None
    ) -> tuple[str, ToolCall] | None:
        """The allowed, unfinished call this event is about; None flags a problem."""
        call_id = data.get("tool_use_id")
        call = self._calls.get(call_id) if isinstance(call_id, str) else None
        if call is None:
            problem = "RESULT_WITHOUT_ATTEMPT"
        elif tool_use_id not in (None, call_id):
            problem = "TOOL_USE_ID_MISMATCH"
        elif data.get("session_id") != self.context.session_id:
            problem = "SESSION_MISMATCH"
        elif data.get("agent_id") is not None:
            problem = "SUBAGENT_CALL"
        elif call.denial is not None:
            problem = "DENIED_CALL_HAS_RESULT"
        elif data.get("tool_name") != call.tool_name:
            problem = "TOOL_NAME_CHANGED"
        elif payload_digest(data.get("tool_input")) != call.input_digest:
            problem = "TOOL_INPUT_CHANGED"
        elif call.outcome is not None:
            problem = "DUPLICATE_RESULT"
        else:
            return call_id, call
        self._flag(problem, call_id)
        return None

    async def post_tool_use(
        self, data: dict, tool_use_id: str | None, _context: Any
    ) -> dict:
        try:
            self._accept_result(data, tool_use_id)
        except Exception as error:
            _LOG.error("result hook crashed: %s", type(error).__name__)
            self._flag("HOOK_ERROR")
        return {}

    def _accept_result(self, data: dict, tool_use_id: str | None) -> None:
        found = self._finished_call(data, tool_use_id)
        if found is None:
            return
        call_id, call = found
        fields = {
            "tool": call.tool_name,
            "tool_use_id": call_id,
            "duration_ms": data.get("duration_ms"),
        }
        parsed = parse_tool_result(data.get("tool_response"))
        if parsed is None:
            call.outcome = "unverified"
            self._flag("UNRECOGNIZED_RESULT", call_id)
            return
        text, is_error = parsed
        if success_payload(text, is_error) is None:
            call.outcome = "failed"
            self._write("failed", code=_error_code(text), **fields)
            return
        # Logged first: without an audit record there is no evidence.
        if not self._write("succeeded", **fields):
            call.outcome = "unverified"
            return
        call.outcome = "succeeded"
        if call.tool_name != INBOX_READ_TOOL:
            return  # the in-process handler has already recorded its own evidence
        if self.context.record_inbox_result(text, is_error=False, tool_use_id=call_id):
            self._write("evidence_accepted", **fields)
        else:
            call.outcome = "unverified"
            self._write("evidence_rejected", **fields)
            self._flag("INBOX_RESULT_REJECTED", call_id)

    async def post_tool_use_failure(
        self, data: dict, tool_use_id: str | None, _context: Any
    ) -> dict:
        """A failed call is never evidence."""
        try:
            call_id = data.get("tool_use_id")
            call = self._calls.get(call_id) if isinstance(call_id, str) else None
            fields = {
                "tool": data.get("tool_name"),
                "tool_use_id": call_id,
                "duration_ms": data.get("duration_ms"),
            }
            if call is None or call.denial is not None:
                # The CLI may report calls it refused itself; they changed nothing.
                self._write("failed", code=_error_code(data.get("error")), **fields)
                return {}
            found = self._finished_call(data, tool_use_id)
            if found is not None:
                found[1].outcome = "failed"
                self._write("failed", code=_error_code(data.get("error")), **fields)
        except Exception as error:
            _LOG.error("failure hook crashed: %s", type(error).__name__)
            self._flag("HOOK_ERROR")
        return {}
