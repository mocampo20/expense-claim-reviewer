"""The enterprise expense portal: an optional enhancement of the reviewer.

Run from the project folder:  python -m streamlit run portal.py
Local demo mode:              python -m streamlit run portal.py -- --demo

Demo mode creates accounts with public passwords, for local assessment only. It
uses ``portal_demo_runtime/`` and listens on this computer only.

The assessment application (``app.py`` and the CLI) is unchanged and separate.
The portal keeps its data in ``portal_runtime/`` (or the directory named by
``EXPENSE_PORTAL_RUNTIME_DIR``). Which pages a role sees is a convenience only:
every service call checks the session and its permission again.
"""

import os
import sys
from collections.abc import Mapping

import streamlit as st

from expense_reviewer.config import ConfigError
from expense_reviewer.enterprise import directory, employee_chat, setup_demo
from expense_reviewer.enterprise.auth import AuthError, Permission, Role
from expense_reviewer.enterprise.core import Portal, get_portal
from expense_reviewer.enterprise.paths import (
    RUNTIME_VARIABLE,
    PortalPaths,
    runtime_paths,
)
from expense_reviewer.storage import StorageError, load_employee_directory
from portal_ui import admin, employee, finance
from portal_ui.common import REFUSALS, problem, show_flash

TITLE = "Expense Management Portal"
LOOPBACK_ADDRESSES = ("127.0.0.1", "localhost", "::1")
# label: (the permission the page needs, how to draw it)
PAGES = {
    Role.EMPLOYEE: {
        "My Dashboard": (Permission.CLAIM_VIEW_OWN, employee.dashboard_page),
        "New Claim": (Permission.CLAIM_SUBMIT_OWN, employee.new_claim_page),
        "My Claims": (Permission.CLAIM_VIEW_OWN, employee.my_claims_page),
        "AI Chat": (Permission.CHAT_EMPLOYEE, employee.chat_page),
    },
    Role.FINANCE: {
        "Dashboard": (Permission.CLAIM_VIEW_ALL, finance.dashboard_page),
        "Review Queue": (Permission.CLAIM_VIEW_ALL, finance.queue_page),
        "AI Chat": (Permission.CHAT_FINANCE, finance.chat_page),
    },
    Role.ADMIN: {
        "Dashboard": (Permission.AUDIT_VIEW, admin.dashboard_page),
        "Employees": (Permission.EMPLOYEE_MANAGE, admin.employees_page),
        "Accounts and Roles": (Permission.ACCOUNT_MANAGE, admin.accounts_page),
        "Pre-approvals": (Permission.PREAPPROVAL_MANAGE, admin.preapprovals_page),
        "Audit": (Permission.AUDIT_VIEW, admin.audit_page),
        "AI Monitoring": (Permission.AUDIT_VIEW, admin.monitoring_page),
    },
}


def sign_out(portal: Portal) -> None:
    token = st.session_state.get("auth_token")
    portal.auth.logout(token)
    employee_chat.CONVERSATIONS.forget(token)
    # Nothing typed or previewed may reach whoever signs in next in this tab.
    st.session_state.clear()


def demo_employee_names(portal: Portal) -> list[str]:
    """The supplied employees, without any that the portal added."""
    # The loader behind app.py's employee dropdown, on the supplied file.
    return sorted(load_employee_directory(portal.paths.base_employees_file).values())


def demo_username(portal: Portal, name: str) -> str:
    """The username of this employee's own employee account, or "" if none."""
    employee = directory.find_by_name(portal.paths, name)
    return next(
        (
            account.username
            for account in portal.auth.accounts.load().values()
            if employee is not None
            and account.employee_id == employee.employee_id
            and account.role == Role.EMPLOYEE.value
        ),
        "",
    )


def sign_in(portal: Portal, demo: bool) -> None:
    username = st.session_state.get("login_username", "")
    password = st.session_state.get("login_password", "")
    st.session_state["login_password"] = ""
    chosen = st.session_state.get("login_employee") if demo else None
    if chosen:
        if username.strip():
            st.session_state["login_error"] = (
                "Choose an employee or type a username, not both."
            )
            return
        # Only picks the username: the password is checked as for any sign-in.
        username = demo_username(portal, chosen)
    try:
        token = portal.auth.login(username, password)
    except AuthError as error:
        st.session_state["login_error"] = str(error)
        return
    st.session_state.clear()
    st.session_state["auth_token"] = token


def open_portal(environ: Mapping[str, str], demo: bool) -> Portal:
    """Public demo accounts exist, and work, only in local demo mode."""
    if demo:
        if st.get_option("server.address") not in LOOPBACK_ADDRESSES:
            raise ConfigError(
                "demo mode is local only: the server address must be 127.0.0.1"
            )
        environ = {
            **environ,
            RUNTIME_VARIABLE: environ.get(RUNTIME_VARIABLE)
            or str(setup_demo.PUBLIC_DEMO_RUNTIME_DIR),
        }
    paths: PortalPaths = runtime_paths(environ)
    if not demo and setup_demo.is_public_demo_runtime(paths):
        raise ConfigError(
            "this runtime directory has public demo accounts and opens in demo "
            "mode only"
        )
    portal = get_portal(paths)
    if demo:
        setup_demo.initialize_public_demo(portal)
    return portal


def show_demo_credentials(employee_count: int) -> None:
    """The fixed public values only; no stored account is read."""
    st.subheader("Demo Credentials")
    st.markdown(
        f"**Any of the {employee_count} sample employees:** choose a name under "
        "**Employee**, leave **Username** empty and enter the password "
        f"`{setup_demo.PUBLIC_DEMO_EMPLOYEE_PASSWORD}`.\n\n"
        "**Administrator or Finance:** leave **Employee** unselected and type the "
        "username and password below. The `employee` username still signs in as "
        f"{setup_demo.PUBLIC_DEMO_EMPLOYEE}."
    )
    st.table(
        [
            {"Role": role.label, "Username": username, "Password": password}
            for username, password, _, role in setup_demo.PUBLIC_DEMO_ACCOUNTS
        ],
        hide_index=True,
    )
    st.warning(
        "**Public demo credentials, for local assessment only.** "
        "Never use them in production."
    )


def login_page(portal: Portal, demo: bool) -> None:
    _, middle, _ = st.columns([1, 2, 1])
    with middle:
        st.title(TITLE)
        st.caption("AI-assisted expense claims with human authorization.")
        notice = st.session_state.pop("session_notice", None)
        if notice:
            st.warning(notice)
        names = demo_employee_names(portal) if demo else []
        with st.form("login"):
            if demo:
                st.selectbox(
                    "Employee", names, index=None,
                    placeholder="Choose an employee", key="login_employee",
                )
            st.text_input("Username", key="login_username")
            st.text_input("Password", type="password", key="login_password")
            st.form_submit_button(
                "Sign in", type="primary", on_click=sign_in, args=(portal, demo)
            )
        if demo:
            show_demo_credentials(len(names))
        error = st.session_state.pop("login_error", None)
        if error:
            st.error(error)
        if not portal.auth.accounts.load():
            st.info("No accounts exist yet. Create local demo accounts with:")
            st.code(
                "python -m expense_reviewer.enterprise.setup_demo --import-samples",
                language=None,
            )


def main() -> None:
    st.set_page_config(page_title=TITLE, page_icon="🧾", layout="wide")
    # Only the argument after "--" turns demo mode on; there is no other switch.
    demo = "--demo" in sys.argv[1:]
    try:
        portal = open_portal(os.environ, demo)
        token = st.session_state.get("auth_token")
        user = None
        if token:
            try:
                user = portal.auth.user(token)
            except AuthError as error:
                employee_chat.CONVERSATIONS.forget(token)
                st.session_state.clear()
                st.session_state["session_notice"] = str(error)
        if user is None:
            login_page(portal, demo)
            return
    except (ConfigError, StorageError) as error:
        problem("The portal cannot start.", str(error))
        return

    pages = {
        label: page
        for label, (permission, page) in PAGES[user.role].items()
        if user.can(permission)
    }
    with st.sidebar:
        st.header(TITLE)
        st.write("Signed in as")
        st.text(f"{user.display_name}\n{user.username} · {user.role.label}")
        chosen = st.radio("Navigation", list(pages), key="portal_page")
        st.divider()
        st.button("Sign out", key="sign_out", on_click=sign_out, args=(portal,))
        st.caption(
            "AI output is a recommendation. Only decisions published by Finance are "
            "decisions. Nothing is paid or sent."
        )
    show_flash()
    try:
        pages[chosen](portal)
    except REFUSALS as error:
        problem("This cannot be shown.", str(error))
    except Exception as error:  # the type only: the text may hold private data
        problem("This page could not be shown.", type(error).__name__)


main()
