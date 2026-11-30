"""What an administrator may do: employees, accounts, pre-approvals, monitoring.

An administrator has no finance permission: nothing here reads an AI
recommendation's content or records a decision. Records are never deleted, and
every change is an append-only event with the values it replaced. Passwords and
hashes appear in no event.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from ..models import MAX_TEXT_LENGTH, normalize_name, validate_claim_id
from ..money import format_amount, parse_amount_text
from ..records import normalize_reference
from ..storage import ClaimStore, StorageError, contained_directory
from . import directory, eventlog, finance_service, workflow
from .auth import (
    AUTH_STREAM,
    ROLE_PERMISSIONS,
    Account,
    AuthError,
    Permission,
    Role,
    User,
    generate_password,
    hash_password,
)
from .core import Portal, ServiceError
from .directory import ADMIN_STREAM, EmployeeState

GRADES = ("L1", "L2", "L3")
DEFAULT_CAPS = {"L1": "1500", "L2": "2500", "L3": "4000"}
PREAPPROVAL_TYPES = ("equipment", "client_entertainment", "travel_business_class")
_PREAPPROVAL_ID = re.compile(r"PA-[0-9]{1,10}")
_EMPLOYEE_NUMBER = re.compile(r"E-([0-9]{1,8})")
_NAME_WORD = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*\.?")
# Employee and manager names are screened word by word in replies to employees,
# so a name made of ordinary reply words would block legitimate replies.
_RESERVED_NAME_WORDS = frozenset(
    "admin administrator claim claims compliance controller dear expense finance "
    "hello manager operations policy review reviewer team the usd".split()
)


def _admin(portal: Portal, token: str, permission: Permission) -> User:
    return portal.auth.require(token, permission)


def _record(portal: Portal, user: User, kind: str, **details: object) -> None:
    portal.append(ADMIN_STREAM, {"type": kind, "actor": user.username, **details})
    directory.sync_effective_file(portal.paths)


# --- Validation ---------------------------------------------------------------


def _text(label: str, value: str, *, required: bool = True) -> str:
    cleaned = " ".join((value or "").split())
    if required and not cleaned:
        raise ServiceError(f"{label} is required.")
    if len(cleaned) > MAX_TEXT_LENGTH or not cleaned.isprintable():
        raise ServiceError(f"{label} is not valid text.")
    return cleaned


def _person_name(label: str, value: str) -> str:
    name = _text(label, value)
    words = name.split()
    if (
        not 2 <= len(words) <= 6
        or len(name) > 80
        or not all(_NAME_WORD.fullmatch(word) for word in words)
    ):
        raise ServiceError(f"{label} must be a first and last name.")
    reserved = {w.casefold().rstrip(".") for w in words} & _RESERVED_NAME_WORDS
    if reserved:
        raise ServiceError(f"{label} cannot contain '{sorted(reserved)[0]}'.")
    return name


def _money(label: str, value: str, *, zero: bool = False) -> str:
    text = (value or "").strip()
    if zero and text in ("0", "0.0", "0.00"):
        return "0.00"
    try:
        return format_amount(parse_amount_text(text))
    except ValueError as error:
        raise ServiceError(f"{label}: {error}.") from None


def _employee_fields(values: dict[str, str]) -> dict[str, str]:
    cleaned = {}
    if "grade" in values:
        if values["grade"] not in GRADES:
            raise ServiceError(f"Grade must be one of {', '.join(GRADES)}.")
        cleaned["grade"] = values["grade"]
    if "manager" in values:
        manager = " ".join((values["manager"] or "").split())
        cleaned["manager"] = _person_name("Manager", manager) if manager else ""
    if "cost_center" in values:
        cleaned["cost_center"] = _text(
            "Cost center", values["cost_center"], required=False
        )
    if "monthly_cap_usd" in values:
        cleaned["monthly_cap_usd"] = _money("Monthly cap", values["monthly_cap_usd"])
    if "month_to_date_usd" in values:
        cleaned["month_to_date_usd"] = _money(
            "Month to date", values["month_to_date_usd"], zero=True
        )
    return cleaned


def _known(portal: Portal, employee_id: str) -> EmployeeState:
    employee = directory.find(portal.paths, employee_id)
    if employee is None:
        raise ServiceError("There is no such employee.")
    return employee


def _role(value: str) -> Role:
    try:
        return Role(value)
    except ValueError:
        raise ServiceError("Choose a supported role.") from None


# --- Employees ----------------------------------------------------------------


@dataclass(frozen=True)
class AccountView:
    """An account without its credential."""

    username: str
    display_name: str
    role: Role
    active: bool
    employee_id: str | None
    created_at: str


def _account_view(account: Account) -> AccountView:
    return AccountView(
        account.username, account.display_name, Role(account.role), account.active,
        account.employee_id, account.created_at,
    )


def list_employees(portal: Portal, token: str) -> list[EmployeeState]:
    _admin(portal, token, Permission.EMPLOYEE_MANAGE)
    return sorted(directory.employees(portal.paths).values(), key=lambda e: e.name)


def list_accounts(portal: Portal, token: str) -> list[AccountView]:
    _admin(portal, token, Permission.ACCOUNT_MANAGE)
    return [_account_view(a) for _, a in sorted(portal.auth.accounts.load().items())]


def create_employee(
    portal: Portal,
    token: str,
    *,
    name: str,
    grade: str,
    manager: str,
    cost_center: str,
    monthly_cap_usd: str,
    username: str,
    role: str,
) -> tuple[str, str]:
    """A new directory record with its account.

    Returns the employee number and a one-time password, which is not kept.
    """
    user = _admin(portal, token, Permission.EMPLOYEE_MANAGE)
    _admin(portal, token, Permission.ACCOUNT_MANAGE)
    chosen_role = _role(role)
    clean_name = _person_name("Name", name)
    changes = _employee_fields(
        {
            "grade": grade,
            "manager": manager,
            "cost_center": cost_center,
            "monthly_cap_usd": monthly_cap_usd or DEFAULT_CAPS.get(grade, ""),
            "month_to_date_usd": "0",
        }
    )
    with portal.lock:
        employees = directory.employees(portal.paths)
        if any(
            normalize_name(e.name) == normalize_name(clean_name)
            for e in employees.values()
        ):
            raise ServiceError("An employee with this name already exists.")
        numbers = (_EMPLOYEE_NUMBER.fullmatch(i) for i in employees)
        highest = max((int(m.group(1)) for m in numbers if m), default=100)
        employee_id = f"E-{highest + 1}"
        password = generate_password()
        # The account is checked and made first: its rules may refuse it.
        portal.auth.new_account(
            (username or "").strip().lower(), clean_name, chosen_role,
            employee_id, password,
        )
        _record(
            portal, user, "employee_created",
            employee=clean_name, employee_id=employee_id, changes=changes,
        )
        _record(
            portal, user, "account_created",
            username=(username or "").strip().lower(), role=chosen_role.value,
            employee_id=employee_id,
        )
    return employee_id, password


def update_employee(
    portal: Portal, token: str, employee_id: str, values: dict[str, str]
) -> list[str]:
    """Change administrative fields. Returns the names of those that changed."""
    user = _admin(portal, token, Permission.EMPLOYEE_MANAGE)
    if set(values) - set(directory.EDITABLE_FIELDS):
        raise ServiceError("The name and employee number cannot change.")
    cleaned = _employee_fields(values)
    with portal.lock:
        employee = _known(portal, employee_id)

        def current(name: str) -> str:
            value = getattr(employee, name)
            return format_amount(value) if isinstance(value, Decimal) else value

        def differs(name: str, value: str) -> bool:
            old = getattr(employee, name)
            return (
                old != Decimal(value) if isinstance(old, Decimal) else old != value
            )

        changes = {k: v for k, v in cleaned.items() if differs(k, v)}
        if changes:
            _record(
                portal, user, "employee_updated", employee_id=employee_id,
                changes=changes, previous={k: current(k) for k in changes},
            )
    return sorted(changes)


def deactivate_employee(portal: Portal, token: str, employee_id: str) -> None:
    """A logical delete: the record and all history stay; access ends."""
    user = _admin(portal, token, Permission.EMPLOYEE_MANAGE)
    with portal.lock:
        if not _known(portal, employee_id).active:
            raise ServiceError("This employee is already inactive.")
        portal.auth.check_keeps_an_administrator(employee_id)
        _record(portal, user, "employee_deactivated", employee_id=employee_id)
        for account in portal.auth.accounts.load().values():
            if account.employee_id == employee_id and account.active:
                portal.auth.change_account(account.username, active=False)
                _record(
                    portal, user, "account_deactivated", username=account.username
                )


def reactivate_employee(portal: Portal, token: str, employee_id: str) -> None:
    user = _admin(portal, token, Permission.EMPLOYEE_MANAGE)
    with portal.lock:
        if _known(portal, employee_id).active:
            raise ServiceError("This employee is already active.")
        _record(portal, user, "employee_reactivated", employee_id=employee_id)
        for account in portal.auth.accounts.load().values():
            if account.employee_id == employee_id and not account.active:
                portal.auth.change_account(account.username, active=True)
                _record(
                    portal, user, "account_reactivated", username=account.username
                )


# --- Accounts -----------------------------------------------------------------


def create_account(
    portal: Portal,
    token: str,
    *,
    username: str,
    display_name: str,
    role: str,
    employee_id: str | None = None,
) -> str:
    """An account for an existing employee, or for staff without a record."""
    user = _admin(portal, token, Permission.ACCOUNT_MANAGE)
    chosen_role = _role(role)
    name = (username or "").strip().lower()
    with portal.lock:
        if employee_id is not None:
            employee = _known(portal, employee_id)
            if not employee.active:
                raise ServiceError("Reactivate the employee first.")
            display_name = employee.name
        password = generate_password()
        portal.auth.new_account(
            name, _text("Display name", display_name), chosen_role,
            employee_id, password,
        )
        _record(
            portal, user, "account_created", username=name, role=chosen_role.value,
            employee_id=employee_id,
        )
    return password


def _account(portal: Portal, username: str) -> Account:
    account = portal.auth.accounts.load().get(username)
    if account is None:
        raise ServiceError("There is no such account.")
    return account


def set_role(portal: Portal, token: str, username: str, role: str) -> None:
    user = _admin(portal, token, Permission.ACCOUNT_MANAGE)
    chosen = _role(role)
    with portal.lock:
        account = _account(portal, username)
        if account.role == chosen.value:
            raise ServiceError("The account already has this role.")
        if chosen is Role.EMPLOYEE and account.employee_id is None:
            raise ServiceError("The employee role needs an employee record.")
        portal.auth.change_account(username, role=chosen.value)
        _record(
            portal, user, "role_changed", username=username,
            role=chosen.value, previous=account.role,
        )


def set_account_active(
    portal: Portal, token: str, username: str, active: bool
) -> None:
    user = _admin(portal, token, Permission.ACCOUNT_MANAGE)
    with portal.lock:
        account = _account(portal, username)
        if account.active == active:
            raise ServiceError("Nothing to change.")
        if active and account.employee_id is not None:
            if not _known(portal, account.employee_id).active:
                raise ServiceError("Reactivate the employee first.")
        portal.auth.change_account(username, active=active)
        _record(
            portal, user,
            "account_reactivated" if active else "account_deactivated",
            username=username,
        )


def reset_password(portal: Portal, token: str, username: str) -> str:
    """Returns a one-time password. Only its hash is kept."""
    user = _admin(portal, token, Permission.ACCOUNT_MANAGE)
    with portal.lock:
        _account(portal, username)
        password = generate_password()
        portal.auth.change_account(username, password_hash=hash_password(password))
        _record(portal, user, "password_reset", username=username)
    return password


def role_permissions(portal: Portal, token: str) -> dict[Role, list[str]]:
    _admin(portal, token, Permission.ACCOUNT_MANAGE)
    return {
        role: [p.value for p in Permission if p in ROLE_PERMISSIONS[role]]
        for role in Role
    }


# --- Pre-approvals ------------------------------------------------------------


def list_preapprovals(
    portal: Portal, token: str
) -> list[tuple[EmployeeState, directory.PreApprovalState]]:
    _admin(portal, token, Permission.PREAPPROVAL_MANAGE)
    return sorted(
        (
            (employee, approval)
            for employee in directory.employees(portal.paths).values()
            for approval in employee.preapprovals
        ),
        key=lambda pair: pair[1].id,
    )


def create_preapproval(
    portal: Portal,
    token: str,
    *,
    employee_id: str,
    kind: str,
    max_usd: str,
    approved_by: str,
    preapproval_id: str = "",
) -> str:
    user = _admin(portal, token, Permission.PREAPPROVAL_MANAGE)
    if kind not in PREAPPROVAL_TYPES:
        raise ServiceError("Choose a pre-approval type that the policy knows.")
    changes = {
        "type": kind,
        "max_usd": _money("Maximum amount", max_usd),
        "approved_by": _text("Approved by", approved_by),
    }
    with portal.lock:
        if not _known(portal, employee_id).active:
            raise ServiceError("Reactivate the employee first.")
        # Ids are unique across all employees, active or not.
        taken = {
            normalize_reference(a.id)
            for e in directory.employees(portal.paths).values()
            for a in e.preapprovals
        }
        chosen = normalize_reference(preapproval_id or "")
        if not chosen:
            numbers = (int(i[3:]) for i in taken if _PREAPPROVAL_ID.fullmatch(i))
            chosen = f"PA-{max(numbers, default=5000) + 1}"
        if not _PREAPPROVAL_ID.fullmatch(chosen):
            raise ServiceError("A pre-approval number looks like PA-1234.")
        if chosen in taken:
            raise ServiceError("This pre-approval number is already used.")
        _record(
            portal, user, "preapproval_created", employee_id=employee_id,
            preapproval_id=chosen, changes=changes,
        )
    return chosen


def update_preapproval(
    portal: Portal,
    token: str,
    *,
    employee_id: str,
    preapproval_id: str,
    max_usd: str | None = None,
    approved_by: str | None = None,
    active: bool | None = None,
) -> bool:
    """Type, number and employee are fixed. Returns whether anything changed."""
    user = _admin(portal, token, Permission.PREAPPROVAL_MANAGE)
    with portal.lock:
        approval = _known(portal, employee_id).preapproval(preapproval_id)
        if approval is None:
            raise ServiceError("There is no such pre-approval.")
        changes: dict = {}
        previous: dict = {}
        if max_usd is not None:
            amount = _money("Maximum amount", max_usd)
            if Decimal(amount) != approval.max_usd:
                changes["max_usd"] = amount
                previous["max_usd"] = format_amount(approval.max_usd)
        if approved_by is not None:
            name = _text("Approved by", approved_by)
            if name != approval.approved_by:
                changes["approved_by"] = name
                previous["approved_by"] = approval.approved_by
        if active is not None and active != approval.active:
            changes["active"] = active
            previous["active"] = approval.active
        if changes:
            _record(
                portal, user, "preapproval_updated", employee_id=employee_id,
                preapproval_id=approval.id, changes=changes, previous=previous,
            )
    return bool(changes)


# --- Monitoring ---------------------------------------------------------------


@dataclass(frozen=True)
class AiCosts:
    executions: int
    estimated_usd: Decimal  # of the executions that reported a cost
    without_cost: int


def _costs(executions: list[dict]) -> AiCosts:
    reported = [
        Decimal(str(e["cost_usd"])) for e in executions if e.get("cost_usd") is not None
    ]
    return AiCosts(
        len(executions),
        sum(reported, Decimal("0")),
        len(executions) - len(reported),
    )


def ai_monitoring(portal: Portal, token: str) -> tuple[AiCosts, list[dict]]:
    _admin(portal, token, Permission.AUDIT_VIEW)
    entries = finance_service.executions(portal)
    return _costs(entries), entries


@dataclass(frozen=True)
class AuditEntry:
    time: str
    area: str
    actor: str
    event: str
    subject: str
    detail: str


# Fields that a summary may show. Comment, response and information text are not
# among them, and no event holds a credential.
_SHOWN = {
    "auth": ("permission",),
    "admin": ("role", "previous", "changes", "preapproval_id"),
    "claim": (
        "decision", "authorized_amount_usd", "ai_decision", "ai_revision",
        "differs_from_ai", "justification", "decision_id", "visibility",
        "supplement_id",
    ),
    "ai": ("kind", "state", "published_revision", "cost_usd"),
}


def _entry(area: str, event: dict, subject: str) -> AuditEntry:
    detail = "; ".join(
        f"{name}={json.dumps(event[name], ensure_ascii=False, default=str)}"
        for name in _SHOWN[area]
        if event.get(name) not in (None, "", {})
    )
    return AuditEntry(
        event["time"], area, str(event.get("actor", "")), event["type"], subject, detail
    )


def _audit_feed(portal: Portal) -> list[AuditEntry]:
    entries = [_entry("auth", e, "") for e in portal.events(*AUTH_STREAM)]
    entries += [
        _entry("admin", e, str(e.get("employee_id") or e.get("username") or ""))
        for e in portal.events(*ADMIN_STREAM)
    ]
    for claim_id in eventlog.substreams(portal.paths, workflow.CLAIMS):
        entries += [
            _entry("claim", e, claim_id) for e in portal.events(workflow.CLAIMS, claim_id)
        ]
    entries += [
        _entry("ai", e, str(e.get("claim_id") or ""))
        for e in portal.events(*finance_service.AI_STREAM)
    ]
    return sorted(entries, key=lambda e: e.time, reverse=True)


def audit_feed(portal: Portal, token: str) -> list[AuditEntry]:
    """Newest first. Events within one second keep their stream's order."""
    _admin(portal, token, Permission.AUDIT_VIEW)
    return _audit_feed(portal)


def tool_audit(portal: Portal, token: str, claim_id: str) -> list[dict]:
    """The existing sanitized tool-call log of one claim."""
    _admin(portal, token, Permission.AUDIT_VIEW)
    try:
        validate_claim_id(claim_id)
        path = contained_directory(portal.paths, portal.paths.audit) / f"{claim_id}.jsonl"
        if not path.is_file() or path.is_symlink():
            return []
        return [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    except (OSError, ValueError, StorageError):
        raise ServiceError("The tool audit log cannot be read.") from None


def audited_claims(portal: Portal, token: str) -> list[str]:
    _admin(portal, token, Permission.AUDIT_VIEW)
    directory_path = portal.paths.audit
    if not directory_path.is_dir():
        return []
    return sorted(p.stem for p in directory_path.glob("*.jsonl"))


@dataclass(frozen=True)
class AdminDashboard:
    employees: int
    active_employees: int
    inactive_employees: int
    users_by_role: dict[Role, tuple[int, int]]  # active, inactive
    claims: int
    unreadable_claims: int
    ai: AiCosts
    recent: list[AuditEntry]


def dashboard(portal: Portal, token: str) -> AdminDashboard:
    _admin(portal, token, Permission.AUDIT_VIEW)
    employees = directory.employees(portal.paths).values()
    accounts = portal.auth.accounts.load().values()
    counts = Counter((a.role, a.active) for a in accounts)
    claims, problems = ClaimStore(portal.paths).load_all()
    active = sum(e.active for e in employees)
    return AdminDashboard(
        employees=len(employees),
        active_employees=active,
        inactive_employees=len(employees) - active,
        users_by_role={
            r: (counts[(r.value, True)], counts[(r.value, False)]) for r in Role
        },
        claims=len(claims),
        unreadable_claims=len(problems),
        ai=_costs(finance_service.executions(portal)),
        recent=_audit_feed(portal)[:15],
    )
