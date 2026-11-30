"""The administrator pages: people, access, pre-approvals, audit and AI costs."""

from decimal import Decimal

import streamlit as st

from expense_reviewer.enterprise import admin_service
from expense_reviewer.enterprise.auth import Role
from expense_reviewer.enterprise.core import Portal
from expense_reviewer.money import format_amount
from expense_reviewer.terminal import safe_text

from .common import act, flash, keep_secret, money, rows, show_secret, token

ROLE_VALUES = [r.value for r in Role]


def _role_label(value: str) -> str:
    return Role(value).label


def _state(active: bool) -> str:
    return "🟢 active" if active else "⚫ inactive"


def _cost(value) -> str:
    return "not reported" if value is None else f"USD {Decimal(str(value)):.4f}"


def _audit_rows(entries) -> None:
    rows(
        [
            {
                "Time (UTC)": e.time, "Area": e.area, "Actor": e.actor,
                "Event": e.event, "Subject": e.subject, "Detail": e.detail,
            }
            for e in entries
        ]
    )


def _confirmed(key: str) -> bool:
    ticked = st.session_state.get(key, False)
    st.session_state[key] = False
    if not ticked:
        flash("error", "Tick the confirmation first.")
    return ticked


def dashboard_page(portal: Portal) -> None:
    st.title("Administration Dashboard")
    data = admin_service.dashboard(portal, token())
    first = st.columns(4)
    first[0].metric("Total employees", data.employees, border=True)
    first[1].metric("Active employees", data.active_employees, border=True)
    first[2].metric("Inactive employees", data.inactive_employees, border=True)
    first[3].metric("Total expense claims", data.claims, border=True)
    second = st.columns(3)
    second[0].metric("AI executions", data.ai.executions, border=True)
    second[1].metric(
        "Estimated AI cost", _cost(data.ai.estimated_usd), border=True
    )
    second[2].metric("Executions without a cost", data.ai.without_cost, border=True)
    st.caption(
        "AI figures cover executions started in this portal, not command-line runs. "
        "Costs are estimates, not invoices."
    )
    if data.unreadable_claims:
        st.warning(f"{data.unreadable_claims} claim file(s) cannot be read.")
    st.subheader("Users by role")
    rows(
        [
            {"Role": role.label, "Active accounts": a, "Inactive accounts": i}
            for role, (a, i) in data.users_by_role.items()
        ]
    )
    st.subheader("Recent audit activity")
    _audit_rows(data.recent)


# --- Employees ----------------------------------------------------------------


def _create_employee(portal: Portal) -> None:
    get = st.session_state.get

    def create() -> None:
        _, password = admin_service.create_employee(
            portal, token(),
            name=get("new_name", ""), grade=get("new_grade"),
            manager=get("new_manager", ""), cost_center=get("new_cost_center", ""),
            monthly_cap_usd=get("new_cap", ""),
            username=get("new_username", ""), role=get("new_role"),
        )
        keep_secret(get("new_username", "").strip().lower(), password)

    if act(create, "Employee and account created."):
        for key in ("new_name", "new_manager", "new_cost_center", "new_cap",
                    "new_username"):
            st.session_state[key] = ""


def _save_employee(portal: Portal, employee_id: str) -> None:
    values = {
        name: st.session_state[f"edit_{name}_{employee_id}"]
        for name in (
            "grade", "manager", "cost_center", "monthly_cap_usd",
            "month_to_date_usd",
        )
    }
    act(
        lambda: admin_service.update_employee(portal, token(), employee_id, values),
        "Saved.",
    )


def _change_employee(portal: Portal, employee_id: str, active: bool, key: str) -> None:
    if not _confirmed(key):
        return
    action = (
        admin_service.reactivate_employee
        if active
        else admin_service.deactivate_employee
    )
    act(
        lambda: action(portal, token(), employee_id),
        "Employee reactivated." if active else "Employee deactivated.",
    )


def employees_page(portal: Portal) -> None:
    st.title("Employee Management")
    show_secret()
    employees = admin_service.list_employees(portal, token())
    accounts = {
        a.employee_id: a
        for a in admin_service.list_accounts(portal, token())
        if a.employee_id
    }
    search = st.text_input("Search by name or employee number", key="employee_search")
    wanted = search.strip().casefold()
    rows(
        [
            {
                "Number": e.employee_id, "Name": e.name, "State": _state(e.active),
                "Grade": e.grade, "Manager": e.manager,
                "Account": accounts[e.employee_id].username
                if e.employee_id in accounts else "—",
                "Role": accounts[e.employee_id].role.label
                if e.employee_id in accounts else "—",
                "Source": e.origin,
            }
            for e in employees
            if wanted in f"{e.name} {e.employee_id}".casefold()
        ]
    )
    st.subheader("View or modify an employee")
    by_id = {e.employee_id: e for e in employees}
    chosen = st.selectbox(
        "Employee", list(by_id), key="employee_chosen",
        format_func=lambda i: safe_text(f"{i} · {by_id[i].name}"),
    )
    employee = by_id[chosen]
    st.text(f"{employee.name} · {chosen} · {_state(employee.active)}")
    with st.form(f"edit_employee_{chosen}"):
        left, right = st.columns(2)
        left.selectbox(
            "Grade", admin_service.GRADES,
            index=admin_service.GRADES.index(employee.grade)
            if employee.grade in admin_service.GRADES else None,
            key=f"edit_grade_{chosen}",
        )
        right.text_input("Manager", value=employee.manager, key=f"edit_manager_{chosen}")
        left.text_input(
            "Cost center", value=employee.cost_center, key=f"edit_cost_center_{chosen}"
        )
        right.text_input(
            "Monthly cap (USD)", value=format_amount(employee.monthly_cap_usd),
            key=f"edit_monthly_cap_usd_{chosen}",
        )
        left.text_input(
            "Month to date (USD)", value=format_amount(employee.month_to_date_usd),
            key=f"edit_month_to_date_usd_{chosen}",
        )
        st.caption(
            "Grade, cap and month-to-date are used by the policy engine in later "
            "reviews. Name and number cannot change."
        )
        st.form_submit_button(
            "Save changes", on_click=_save_employee, args=(portal, chosen)
        )
    key = f"confirm_employee_{chosen}"
    if employee.active:
        st.checkbox(
            "Confirm: deactivate this employee. They can no longer sign in; claims "
            "and history are kept.",
            key=key,
        )
        st.button(
            "Deactivate employee", key="deactivate_employee",
            on_click=_change_employee, args=(portal, chosen, False, key),
        )
    else:
        st.checkbox("Confirm: reactivate this employee and their account.", key=key)
        st.button(
            "Reactivate employee", key="reactivate_employee",
            on_click=_change_employee, args=(portal, chosen, True, key),
        )

    st.subheader("Create an employee")
    with st.form("create_employee"):
        left, right = st.columns(2)
        left.text_input("First and last name", key="new_name")
        right.text_input("Username", key="new_username")
        left.selectbox("Grade", admin_service.GRADES, key="new_grade")
        right.selectbox(
            "Role", ROLE_VALUES, format_func=_role_label, key="new_role"
        )
        left.text_input("Manager (optional)", key="new_manager")
        right.text_input("Cost center (optional)", key="new_cost_center")
        left.text_input("Monthly cap in USD (blank: grade default)", key="new_cap")
        st.form_submit_button(
            "Create employee", type="primary", on_click=_create_employee,
            args=(portal,),
        )


# --- Accounts and roles -------------------------------------------------------


def _set_role(portal: Portal, username: str, key: str) -> None:
    if _confirmed(key):
        role = st.session_state[f"role_{username}"]
        act(
            lambda: admin_service.set_role(portal, token(), username, role),
            "Role changed. The account must sign in again.",
        )


def _set_access(portal: Portal, username: str, active: bool, key: str) -> None:
    if _confirmed(key):
        act(
            lambda: admin_service.set_account_active(portal, token(), username, active),
            "Account access updated.",
        )


def _reset_password(portal: Portal, username: str, key: str) -> None:
    if _confirmed(key):
        act(
            lambda: keep_secret(
                username, admin_service.reset_password(portal, token(), username)
            ),
            "Password reset. Existing sessions of the account ended.",
        )


def _create_account(portal: Portal) -> None:
    get = st.session_state.get

    def create() -> None:
        username = get("account_username", "").strip().lower()
        password = admin_service.create_account(
            portal, token(), username=username,
            display_name=get("account_display", ""), role=get("account_role"),
            employee_id=get("account_employee"),
        )
        keep_secret(username, password)

    if act(create, "Account created."):
        st.session_state["account_username"] = ""
        st.session_state["account_display"] = ""


def accounts_page(portal: Portal) -> None:
    st.title("Accounts, Roles and Permissions")
    show_secret()
    accounts = admin_service.list_accounts(portal, token())
    rows(
        [
            {
                "Username": a.username, "Name": a.display_name, "Role": a.role.label,
                "State": _state(a.active), "Employee": a.employee_id or "—",
                "Created": a.created_at,
            }
            for a in accounts
        ]
    )
    st.subheader("Manage account access")
    by_name = {a.username: a for a in accounts}
    chosen = st.selectbox("Account", list(by_name), key="account_chosen")
    account = by_name[chosen]
    key = f"confirm_account_{chosen}"
    st.checkbox("Confirm the change to this account", key=key)
    st.selectbox(
        "Role", ROLE_VALUES, index=ROLE_VALUES.index(account.role.value),
        format_func=_role_label, key=f"role_{chosen}",
    )
    first, second, third = st.columns(3)
    first.button(
        "Assign role", key="assign_role", on_click=_set_role, args=(portal, chosen, key)
    )
    second.button(
        "Deactivate account" if account.active else "Activate account",
        key="toggle_account", on_click=_set_access,
        args=(portal, chosen, not account.active, key),
    )
    third.button(
        "Reset password", key="reset_password", on_click=_reset_password,
        args=(portal, chosen, key),
    )
    st.subheader("Create an account")
    employees = {
        e.employee_id: e
        for e in admin_service.list_employees(portal, token())
        if e.active and e.employee_id not in {a.employee_id for a in accounts}
    }
    with st.form("create_account"):
        st.selectbox(
            "Existing employee without an account (blank for staff accounts)",
            [None, *employees], key="account_employee",
            format_func=lambda i: "none" if i is None
            else safe_text(f"{i} · {employees[i].name}"),
        )
        st.text_input("Username", key="account_username")
        st.text_input("Display name (staff accounts)", key="account_display")
        st.selectbox("Role", ROLE_VALUES, format_func=_role_label, key="account_role")
        st.form_submit_button("Create account", on_click=_create_account, args=(portal,))
    st.subheader("Role permissions")
    st.caption("The three roles and their permissions are fixed.")
    for role, permissions in admin_service.role_permissions(portal, token()).items():
        with st.expander(role.label):
            st.text("\n".join(f"- {p}" for p in permissions))


# --- Pre-approvals ------------------------------------------------------------


def _create_preapproval(portal: Portal) -> None:
    get = st.session_state.get

    def create() -> None:
        number = admin_service.create_preapproval(
            portal, token(), employee_id=get("pa_employee"), kind=get("pa_type"),
            max_usd=get("pa_max", ""), approved_by=get("pa_by", ""),
            preapproval_id=get("pa_number", ""),
        )
        flash("success", f"Pre-approval {number} created.")

    if act(create):
        for key in ("pa_max", "pa_by", "pa_number"):
            st.session_state[key] = ""


def _update_preapproval(
    portal: Portal, employee_id: str, number: str, key: str, toggle: bool | None
) -> None:
    if not _confirmed(key):
        return
    changes = (
        {"active": toggle}
        if toggle is not None
        else {
            "max_usd": st.session_state[f"pa_edit_max_{number}"],
            "approved_by": st.session_state[f"pa_edit_by_{number}"],
        }
    )
    act(
        lambda: admin_service.update_preapproval(
            portal, token(), employee_id=employee_id, preapproval_id=number, **changes
        ),
        "Pre-approval updated.",
    )


def preapprovals_page(portal: Portal) -> None:
    st.title("Pre-approval Management")
    st.caption(
        "Changes apply to later AI reviews. The supplied assessment data is not "
        "modified. Records are deactivated, never deleted."
    )
    pairs = admin_service.list_preapprovals(portal, token())
    rows(
        [
            {
                "Number": a.id, "Employee": f"{e.employee_id} · {e.name}",
                "Type": a.type, "Maximum": money(a.max_usd),
                "Approved by": a.approved_by, "State": _state(a.active),
                "Source": a.origin,
            }
            for e, a in pairs
        ]
    )
    if pairs:
        st.subheader("Update a pre-approval")
        by_number = {a.id: (e, a) for e, a in pairs}
        number = st.selectbox("Pre-approval", list(by_number), key="pa_chosen")
        employee, approval = by_number[number]
        st.text_input(
            "Maximum (USD)", value=format_amount(approval.max_usd),
            key=f"pa_edit_max_{number}",
        )
        st.text_input(
            "Approved by", value=approval.approved_by, key=f"pa_edit_by_{number}"
        )
        key = f"confirm_pa_{number}"
        st.checkbox("Confirm the change to this pre-approval", key=key)
        first, second = st.columns(2)
        first.button(
            "Save changes", key="save_preapproval", on_click=_update_preapproval,
            args=(portal, employee.employee_id, number, key, None),
        )
        second.button(
            "Deactivate" if approval.active else "Activate",
            key="toggle_preapproval", on_click=_update_preapproval,
            args=(portal, employee.employee_id, number, key, not approval.active),
        )
    st.subheader("Create a pre-approval")
    employees = {
        e.employee_id: e
        for e in admin_service.list_employees(portal, token())
        if e.active
    }
    with st.form("create_preapproval"):
        st.selectbox(
            "Employee", list(employees), key="pa_employee",
            format_func=lambda i: safe_text(f"{i} · {employees[i].name}"),
        )
        st.selectbox("Type", admin_service.PREAPPROVAL_TYPES, key="pa_type")
        st.text_input("Maximum (USD)", key="pa_max")
        st.text_input("Approved by", key="pa_by")
        st.text_input("Number (blank: next free PA number)", key="pa_number")
        st.form_submit_button(
            "Create pre-approval", type="primary", on_click=_create_preapproval,
            args=(portal,),
        )


# --- Audit and monitoring -----------------------------------------------------


def audit_page(portal: Portal) -> None:
    st.title("Audit Activity")
    entries = admin_service.audit_feed(portal, token())
    areas = {
        "All": lambda e: True,
        "Authentication": lambda e: e.area == "auth",
        "Employee administration": lambda e: e.area == "admin",
        "Claim lifecycle": lambda e: e.area == "claim",
        "Human decisions": lambda e: e.event == "decision",
        "Publications": lambda e: e.event == "publication",
        "AI executions": lambda e: e.area == "ai",
    }
    left, right = st.columns(2)
    area = left.selectbox("Activity", list(areas), key="audit_area")
    search = right.text_input(
        "Search actor, subject or event", key="audit_search"
    ).strip().casefold()
    found = [
        e for e in entries
        if areas[area](e) and search in f"{e.actor} {e.subject} {e.event}".casefold()
    ]
    st.caption(f"{len(found)} event(s), newest first. Showing at most 500.")
    _audit_rows(found[:500])
    st.subheader("Agent tool-call log (sanitized)")
    claims = admin_service.audited_claims(portal, token())
    if not claims:
        st.caption("No agent run has been logged yet.")
        return
    claim_id = st.selectbox("Claim", claims, key="audit_claim")
    if st.toggle("Show the tool-call log", key="show_tool_log"):
        rows(
            [
                {
                    k: str(e.get(k, ""))
                    for k in ("time", "event", "tool", "code", "session_id")
                }
                for e in admin_service.tool_audit(portal, token(), claim_id)
            ]
        )


def monitoring_page(portal: Portal) -> None:
    st.title("AI Monitoring")
    costs, executions = admin_service.ai_monitoring(portal, token())
    columns = st.columns(3)
    columns[0].metric("AI executions", costs.executions, border=True)
    columns[1].metric("Estimated cost", _cost(costs.estimated_usd), border=True)
    columns[2].metric("Without a reported cost", costs.without_cost, border=True)
    st.caption(
        "Executions started in this portal. Costs are the CLI's estimates, not "
        "invoices; a run without one may still be billed."
    )
    if not executions:
        st.info("No AI execution has been recorded.")
        return
    kinds = sorted({e["kind"] for e in executions})
    rows(
        [
            {
                "Kind": kind,
                "Executions": sum(e["kind"] == kind for e in executions),
                "Estimated cost": _cost(
                    sum(
                        (
                            Decimal(str(e["cost_usd"])) for e in executions
                            if e["kind"] == kind and e.get("cost_usd") is not None
                        ),
                        Decimal("0"),
                    )
                ),
            }
            for kind in kinds
        ]
    )
    st.subheader("Execution history")
    rows(
        [
            {
                "Started": e["started_at"], "Kind": e["kind"], "By": e["actor"],
                "Claim": e.get("claim_id") or "—", "Result": e["state"],
                "Estimated cost": _cost(e.get("cost_usd")),
                "Turns": str(e.get("turns") or "—"),
            }
            for e in reversed(executions)
        ]
    )
