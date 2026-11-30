"""Helpers shared by the portal pages."""

from collections.abc import Callable
from typing import Any

import streamlit as st

from app import field_table, plain_table, problem
from expense_reviewer.enterprise.auth import AuthError
from expense_reviewer.enterprise.core import ServiceError
from expense_reviewer.enterprise.workflow import Status
from expense_reviewer.money import format_amount
from expense_reviewer.storage import StorageError
from expense_reviewer.terminal import safe_text

__all__ = [
    "act", "badge", "field_table", "flash", "money", "plain_table", "problem",
    "rows", "show_flash", "show_secret", "text_block", "token", "keep_secret",
]

REFUSALS = (AuthError, ServiceError, StorageError)

BADGES = {
    Status.SUBMITTED: "⚪ Submitted",
    Status.UNDER_REVIEW: "🔵 Under Review",
    Status.PENDING_HUMAN_REVIEW: "🟡 Pending Human Review",
    Status.NEEDS_INFORMATION: "🟠 Needs Information",
    Status.INFORMATION_SUBMITTED: "📨 Information Submitted",
    Status.APPROVED: "🟢 Approved",
    Status.REJECTED: "🔴 Rejected",
    Status.ESCALATED: "🟣 Escalated",
}


def badge(status: Status) -> str:
    return BADGES[status]


def money(amount, currency: str = "USD") -> str:
    return "—" if amount is None else f"{currency} {format_amount(amount)}"


def token() -> str | None:
    return st.session_state.get("auth_token")


def rows(items: list[dict]) -> None:
    """A table whose text cells are made safe to display."""
    plain_table(
        [
            {k: safe_text(v) if isinstance(v, str) else v for k, v in item.items()}
            for item in items
        ]
    )


def text_block(label: str, text: str) -> None:
    st.write(label)
    st.code(text or " ", language=None, wrap_lines=True)


def flash(level: str, title: str, details: tuple[str, ...] = ()) -> None:
    """A message for the next drawing of the page."""
    st.session_state.setdefault("flash", []).append((level, title, tuple(details)))


def show_flash() -> None:
    for level, title, details in st.session_state.pop("flash", []):
        if level == "error":
            problem(title, *details)
        else:
            getattr(st, level)(title)
            for detail in details:
                st.text(safe_text(detail))


def act(action: Callable[[], Any], success: str | None = None) -> bool:
    """Call a service from a callback and report a refusal instead of failing."""
    try:
        action()
    except REFUSALS as error:
        problems = getattr(error, "problems", None) or [str(error)]
        flash("error", "The action was not carried out.", tuple(problems))
        return False
    if success:
        flash("success", success)
    return True


def keep_secret(username: str, password: str) -> None:
    st.session_state["one_time_password"] = (username, password)


def show_secret() -> None:
    """A generated password, shown on one drawing of the page only."""
    secret = st.session_state.pop("one_time_password", None)
    if secret:
        st.warning(
            "One-time display. Copy this password now and hand it over securely; "
            "only its hash is stored."
        )
        st.code(f"username: {secret[0]}\npassword: {secret[1]}", language=None)
