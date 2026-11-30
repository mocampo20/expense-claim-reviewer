"""The error envelope shared by both MCP servers (architecture section 5).

Messages are written for the model. They never contain stack traces, file paths,
secrets, other people's data or the text of an unexpected exception.
"""

import json


class ToolFailure(Exception):
    """An expected failure that is safe to describe to the model."""

    def __init__(self, code: str, message: str, hint: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.hint = hint

    def to_json(self) -> str:
        error = {"code": self.code, "message": self.message, "hint": self.hint}
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)


def invalid_arguments(message: str) -> ToolFailure:
    return ToolFailure(
        "INVALID_ARGUMENTS", message, "Send only the arguments in the tool's schema."
    )


def internal_error() -> ToolFailure:
    return ToolFailure(
        "INTERNAL_ERROR",
        "the tool could not complete the request",
        "Do not assume it succeeded.",
    )
