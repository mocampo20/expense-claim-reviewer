"""The readable tool trace shown during a review.

It is built from the SDK message stream, so during the run it is what the SDK
reports; verification happens afterwards. Sanitizing follows the audit log's
allow-list: tool inputs go through ``audit.sanitize_input`` and a result is
reduced to its outcome and error code. Model text, claim text, replies, amounts
and tool results are never shown here.
"""

import re

from claude_agent_sdk import (
    AssistantMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from .audit import OTHER, sanitize_input
from .hooks import ALLOWED_TOOLS, ReviewHooks, parse_tool_result, success_payload

_TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,99}")
_ERROR_CODE = re.compile(r'"code":\s*"([A-Z][A-Z0-9_]{0,59})"')
_SCHEMA_REJECTION = "Input validation error"


def _tool_label(name: object) -> str:
    if name in ALLOWED_TOOLS:
        _, server, tool = name.split("__")
        return f"{server}.{tool}"
    if isinstance(name, str) and _TOOL_NAME.fullmatch(name):
        return f"{name} (not allowed)"
    return f"{OTHER} (not allowed)"


def _value(name: str, value: object) -> str:
    if isinstance(value, list):
        return "[" + ",".join(str(entry) for entry in value) + "]"
    text = str(value)
    if text.startswith("[withheld"):
        return "[withheld]"
    if name == "claim_digest" and text != OTHER:
        return text[:12] + "..."
    return text


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    parsed = parse_tool_result(content)
    return "" if parsed is None else parsed[0]


class ToolTrace:
    """Turns SDK messages into trace lines. Calls are numbered as they appear."""

    def __init__(self, hooks: ReviewHooks) -> None:
        self._hooks = hooks
        self._numbers: dict[str, tuple[int, str]] = {}

    def lines(self, message: object) -> list[str]:
        if not isinstance(message, (AssistantMessage, UserMessage)):
            return []
        if isinstance(message.content, str):
            return []
        found = []
        for block in message.content:
            if isinstance(block, ToolUseBlock):
                found.append(self._call(block))
            elif isinstance(block, ToolResultBlock):
                found.append(self._result(block))
        return found

    def _call(self, block: ToolUseBlock) -> str:
        number, label = len(self._numbers) + 1, _tool_label(block.name)
        self._numbers[block.id] = (number, label)
        clean = sanitize_input(block.input, self._hooks.context.claim_id)
        arguments = " ".join(f"{k}={_value(k, v)}" for k, v in clean.items())
        return f"  #{number} call   {label} {arguments}".rstrip()

    def _result(self, block: ToolResultBlock) -> str:
        number, label = self._numbers.get(block.tool_use_id, ("?", "unknown call"))
        return f"  #{number} result {label}: {self._outcome(block)}"

    def _outcome(self, block: ToolResultBlock) -> str:
        parsed = None if block.is_error else parse_tool_result(block.content)
        if parsed is not None and success_payload(*parsed) is not None:
            return "ok"
        call = self._hooks.calls.get(block.tool_use_id)
        if call is not None and call.denial is not None:
            return f"denied by the guard ({call.denial})"
        text = _text_of(block.content)
        code = _ERROR_CODE.search(text)
        if code:
            return f"error {code.group(1)}"
        if _SCHEMA_REJECTION in text:
            return "rejected by the input schema"
        return "error" if block.is_error else "unrecognized result"
