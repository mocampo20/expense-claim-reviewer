"""Check a run against what the SDK reported (architecture section 6.1).

Three accounts of the same run must agree: the message stream, what the hooks saw
and the host execution ledger. The agent loop (``agent.py``):

1. passes every SDK message to ``observe`` and stops the run as soon as it returns
   problems (in particular for the ``init`` message);
2. calls ``verify`` once, after the client has disconnected;
3. publishes the pending decision only if ``RunReport.publishable`` is true.

Anything missing or inconsistent is a problem. Verification happens after the
tools ran, which is why ``save_decision`` only stages a decision: a run that
fails here has written nothing to the outbox.

What this cannot show: that the CLI reports honestly, or that the model
understood what it was given. Problems are fixed codes without any content.
"""

import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    ServerToolResultBlock,
    ServerToolUseBlock,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from .config import ReviewSettings
from .hooks import (
    ALLOWED_TOOLS,
    SAVE_DECISION_TOOL,
    ReviewHooks,
    parse_tool_result,
    success_payload,
)
from .inbox_server import SERVER_NAME as INBOX_SERVER_NAME
from .review_context import (
    INBOX_READ_TOOL,
    REVIEW_SERVER_NAME,
    EvidenceSource,
    payload_digest,
    text_digest,
)
from .save_gate import RunVerification

EXPECTED_SERVERS = (INBOX_SERVER_NAME, REVIEW_SERVER_NAME)
EXPECTED_PERMISSION_MODE = "dontAsk"
EXPECTED_KEY_SOURCE = "ANTHROPIC_API_KEY"

# What a plugin diagnostic may repeat. Built-in ids are names the CLI ships with;
# letters and hyphens only, so that nothing shaped like a key or a path passes.
_BUILTIN_PLUGIN_ID = re.compile(r"(?=.{1,60}@)[a-z]+(-[a-z]+)*@builtin")
# Origins the SDK or CLI names for plugins that are somebody's own: no name shown.
_PLUGIN_ORIGINS = ("inline", "skills-dir", "synced")
_PLUGIN_ENTRIES_SHOWN = 20


def describe_plugins(data: dict) -> tuple[str, ...]:
    """Say what ``init`` held in ``plugins``, for a person to investigate.

    Diagnostic only; ``check_init`` alone decides. Shows the type, the count, and
    for each entry either a built-in id or only where it came from. Never a path,
    a version, another plugin's name or any other value.
    """
    if "plugins" not in data:
        return ("plugins field: absent",)
    plugins = data["plugins"]
    if plugins is None:
        return ("plugins field: null",)
    if not isinstance(plugins, list):
        kinds = {dict: "object", str: "string", bool: "boolean"}
        kinds.update({int: "number", float: "number"})
        return (f"plugins field: {kinds.get(type(plugins), 'other type')}",)
    lines = [f"plugins field: list of {len(plugins)}"]
    for number, entry in enumerate(plugins[:_PLUGIN_ENTRIES_SHOWN], start=1):
        lines.append(f"plugin {number}: {_describe_plugin(entry)}")
    if len(plugins) > _PLUGIN_ENTRIES_SHOWN:
        lines.append(f"plugins not shown: {len(plugins) - _PLUGIN_ENTRIES_SHOWN}")
    return tuple(lines)


def _describe_plugin(entry: object) -> str:
    if not isinstance(entry, dict):
        return "not an object"
    source = entry.get("source")
    if not isinstance(source, str):
        return "no source reported (name not shown)"
    if _BUILTIN_PLUGIN_ID.fullmatch(source):
        return source
    origin = source.rpartition("@")[2]
    if origin in _PLUGIN_ORIGINS:
        return f"origin {origin} (name not shown)"
    return "other origin (name not shown)"


def check_init(
    data: object, hooks: ReviewHooks, settings: ReviewSettings
) -> list[str]:
    """Compare the ``init`` message with the configuration. Empty means it matches.

    A missing field is a mismatch.
    """
    if not isinstance(data, dict):
        return ["INIT_MALFORMED"]
    context = hooks.context
    problems = []
    tools = data.get("tools")
    if not (
        isinstance(tools, list)
        and all(isinstance(tool, str) for tool in tools)
        and sorted(tools) == sorted(ALLOWED_TOOLS)
    ):
        problems.append("INIT_TOOLS_DIFFER")
    servers = data.get("mcp_servers")
    try:
        reported = sorted((s["name"], s["status"]) for s in servers)
    except (TypeError, KeyError):
        reported = None
    if reported != sorted((name, "connected") for name in EXPECTED_SERVERS):
        problems.append("INIT_MCP_SERVERS_DIFFER")
    if data.get("plugins") != []:
        problems.append("INIT_PLUGINS_PRESENT")
    if data.get("permissionMode") != EXPECTED_PERMISSION_MODE:
        problems.append("INIT_PERMISSION_MODE_DIFFERS")
    if data.get("apiKeySource") != EXPECTED_KEY_SOURCE:
        problems.append("INIT_AUTHENTICATION_DIFFERS")
    if data.get("model") != settings.model:
        problems.append("INIT_MODEL_DIFFERS")
    if data.get("session_id") != context.session_id:
        problems.append("INIT_SESSION_DIFFERS")
    cwd = data.get("cwd")
    expected = os.path.normcase(str(context.paths.workspace.resolve()))
    if not isinstance(cwd, str) or os.path.normcase(str(Path(cwd))) != expected:
        problems.append("INIT_DIRECTORY_DIFFERS")
    return problems


@dataclass(frozen=True)
class RunReport:
    session_id: str
    problems: tuple[str, ...]  # fixed codes; empty means the accounts agree
    proposed: bool  # the host holds a decision accepted in this run
    result_subtype: str | None
    num_turns: int | None
    total_cost_usd: float | None
    # Sanitized lines about a rejected ``init``; they never affect the verdict.
    init_diagnostics: tuple[str, ...] = ()

    @property
    def verified(self) -> bool:
        return not self.problems

    @property
    def publishable(self) -> bool:
        """The run verified and holds an accepted decision. The claim counts as
        reviewed only once that decision has also been published."""
        return self.verified and self.proposed

    def verification(self, model: str) -> RunVerification:
        """The stamp for publication; refused unless the run may publish."""
        if not self.publishable:
            raise ValueError("this run may not publish a decision")
        return RunVerification(
            session_id=self.session_id,
            model=model,
            result_subtype=self.result_subtype,
            num_turns=self.num_turns,
            total_cost_usd=self.total_cost_usd,
        )


@dataclass(frozen=True)
class _Success:
    tool_name: str
    tool_input: dict[str, Any]
    text: str
    payload: dict[str, Any]


class RunMonitor:
    """Collects the SDK messages of one run."""

    def __init__(self, hooks: ReviewHooks, settings: ReviewSettings) -> None:
        self._hooks = hooks
        self._settings = settings
        self._context = hooks.context
        self._uses: dict[str, tuple[str, object]] = {}
        self._results: dict[str, tuple[object, object]] = {}
        self._result_messages: list[ResultMessage] = []
        self._initialized = False
        self._problems: list[str] = []
        self._assistant_errors: list[str] = []
        self._init_diagnostics: tuple[str, ...] = ()

    @property
    def result(self) -> ResultMessage | None:
        """The run's result message, if exactly one arrived."""
        found = self._result_messages
        return found[0] if len(found) == 1 else None

    @property
    def assistant_errors(self) -> tuple[str, ...]:
        """The SDK's error categories seen on assistant messages."""
        return tuple(self._assistant_errors)

    # --- Observing -------------------------------------------------------------

    def observe(self, message: object) -> list[str]:
        """Record a message. Returns the problems it revealed; abort if any."""
        before = len(self._problems), len(self._hooks.problems)
        if isinstance(message, SystemMessage):
            if message.subtype == "init":
                self._initialized = True
                found = check_init(message.data, self._hooks, self._settings)
                self._problems += found
                if "INIT_PLUGINS_PRESENT" in found:
                    self._init_diagnostics = describe_plugins(message.data)
        elif isinstance(message, AssistantMessage):
            self._observe_assistant(message)
        elif isinstance(message, UserMessage):
            self._observe_user(message)
        elif isinstance(message, ResultMessage):
            self._result_messages.append(message)
        return self._problems[before[0] :] + list(self._hooks.problems[before[1] :])

    def _observe_assistant(self, message: AssistantMessage) -> None:
        if not self._initialized:
            self._problems.append("MESSAGE_BEFORE_INIT")
        if message.parent_tool_use_id is not None:
            self._problems.append("SUBAGENT_MESSAGE")
        if message.session_id not in (None, self._context.session_id):
            self._problems.append("MESSAGE_SESSION_DIFFERS")
        if message.error is not None:
            self._problems.append("ASSISTANT_ERROR")
            self._assistant_errors.append(message.error)
        for block in message.content:
            if isinstance(block, (ServerToolUseBlock, ServerToolResultBlock)):
                self._problems.append("SERVER_TOOL_USED")
            elif isinstance(block, ToolUseBlock):
                if block.id in self._uses:
                    self._problems.append("DUPLICATE_TOOL_USE")
                else:
                    self._uses[block.id] = (block.name, block.input)

    def _observe_user(self, message: UserMessage) -> None:
        if message.parent_tool_use_id is not None:
            self._problems.append("SUBAGENT_MESSAGE")
        if isinstance(message.content, str):
            return
        for block in message.content:
            if not isinstance(block, ToolResultBlock):
                continue
            if block.tool_use_id not in self._uses:
                self._problems.append("RESULT_WITHOUT_TOOL_USE")
            elif block.tool_use_id in self._results:
                self._problems.append("DUPLICATE_TOOL_RESULT")
            else:
                self._results[block.tool_use_id] = (block.content, block.is_error)

    # --- Verifying -------------------------------------------------------------

    def verify(self) -> RunReport:
        """Cross-check the three accounts and audit the verdict."""
        problems = list(self._problems)
        if not self._initialized:
            problems.append("INIT_MISSING")
        result = self._check_result(problems)
        successes = self._check_calls(problems)
        self._check_ledger(successes, problems)
        saves = [s for s in successes.values() if s.tool_name == SAVE_DECISION_TOOL]
        if len(saves) != (0 if self._context.pending is None else 1):
            problems.append("SAVE_NOT_CONFIRMED")
        # Last, so that problems the hooks found at any time are included.
        problems += self._hooks.problems
        problems = list(dict.fromkeys(problems))
        if not self._hooks.record_verdict(problems):
            problems.append("AUDIT_FAILED")
        return RunReport(
            session_id=self._context.session_id,
            problems=tuple(dict.fromkeys(problems)),
            proposed=self._context.pending is not None,
            result_subtype=None if result is None else result.subtype,
            num_turns=None if result is None else result.num_turns,
            total_cost_usd=None if result is None else result.total_cost_usd,
            init_diagnostics=self._init_diagnostics,
        )

    def _check_result(self, problems: list[str]) -> ResultMessage | None:
        if len(self._result_messages) != 1:
            problems.append("RESULT_MESSAGE_COUNT")
            return None
        result = self._result_messages[0]
        if (
            result.subtype != "success"
            or result.is_error is not False
            or result.terminal_reason in ("aborted_streaming", "aborted_tools")
            or result.deferred_tool_use is not None
        ):
            problems.append("RUN_DID_NOT_SUCCEED")  # limits, API errors, aborts
        if result.session_id != self._context.session_id:
            problems.append("RESULT_SESSION_DIFFERS")
        cost = result.total_cost_usd
        if not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
            problems.append("COST_UNKNOWN")
        elif cost > float(self._settings.max_budget_usd):
            problems.append("BUDGET_EXCEEDED")
        return result

    def _check_calls(self, problems: list[str]) -> dict[str, _Success]:
        """Match the stream with the hooks. Returns the confirmed successes."""
        calls = self._hooks.calls
        if set(calls) - set(self._uses):
            problems.append("HOOK_CALL_NOT_IN_STREAM")
        successes: dict[str, _Success] = {}
        for call_id, (name, tool_input) in self._uses.items():
            call = calls.get(call_id)
            if call is not None and call.tool_name != name:
                problems.append("TOOL_NAME_DIFFERS")
            if call_id not in self._results:
                problems.append("TOOL_RESULT_MISSING")
                continue
            content, is_error = self._results[call_id]
            parsed = None if is_error else parse_tool_result(content)
            payload = None if parsed is None else success_payload(*parsed)
            if payload is None:
                if not is_error and parsed is None:
                    problems.append("UNRECOGNIZED_STREAM_RESULT")
                if call is not None and call.outcome == "succeeded":
                    problems.append("OUTCOME_DIFFERS")
                continue
            # A success in the stream needs the same story from the hooks.
            if name not in ALLOWED_TOOLS:
                problems.append("UNAUTHORIZED_TOOL_SUCCEEDED")
            elif call is None:
                problems.append("SUCCESS_WITHOUT_HOOKS")
            elif call.denial is not None:
                problems.append("DENIED_CALL_SUCCEEDED")
            elif call.outcome != "succeeded":
                problems.append("SUCCESS_NOT_SEEN_BY_HOOKS")
            elif call.input_digest != _safe_digest(tool_input):
                problems.append("TOOL_INPUT_DIFFERS")
            else:
                successes[call_id] = _Success(name, tool_input, parsed[0], payload)
        return successes

    def _check_ledger(
        self, successes: dict[str, _Success], problems: list[str]
    ) -> None:
        """Every ledger entry needs its own SDK success, and the reverse."""
        unmatched = dict(successes)
        handler_results: Counter = Counter()
        handler_ids: dict[tuple[str, str | None], list[str]] = {}
        for call_id, success in successes.items():
            if success.tool_name != INBOX_READ_TOOL:
                key = (success.tool_name, text_digest(success.text))
                handler_ids.setdefault(key, []).append(call_id)
        for entry in self._context.ledger.entries:
            if entry.source is EvidenceSource.EXTERNAL_RESULT:
                success = unmatched.get(entry.tool_use_id)
                if not (
                    success is not None
                    and entry.tool_name == success.tool_name == INBOX_READ_TOOL
                    and payload_digest(success.payload) == entry.output_digest
                    and success.payload.get("claim_digest") == entry.result_digest
                    and success.tool_input.get("claim_id") == entry.claim_id
                    == self._context.claim_id
                ):
                    problems.append("LEDGER_ENTRY_NOT_IN_STREAM")
                    continue
                del unmatched[entry.tool_use_id]
            else:
                # Handlers get no tool-use id: match one to one on the exact text.
                key = (entry.tool_name, entry.output_digest)
                if handler_results[key] >= len(handler_ids.get(key, ())):
                    problems.append("LEDGER_ENTRY_NOT_IN_STREAM")
                    continue
                del unmatched[handler_ids[key][handler_results[key]]]
                handler_results[key] += 1
        if unmatched:
            problems.append("SUCCESS_NOT_IN_LEDGER")


def _safe_digest(value: object) -> str | None:
    try:
        return payload_digest(value)
    except (TypeError, ValueError, RecursionError):
        return None
