"""The employee directory: the supplied records plus administrative changes.

The supplied file is only read. Every administrative change is an append-only
event in the ``admin`` stream; the current state is a replay of those events over
the supplied records. ``sync_effective_file`` writes that state in the supplied
file's own format, which the existing record loaders read. Names and employee
numbers never change, because claims and history refer to them. Nothing is
removed: employees and pre-approvals are only deactivated.
"""

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..models import normalize_name
from ..storage import (
    CorruptFile,
    MissingFile,
    contained_directory,
    load_employee_directory,
    read_json,
    replace_file_atomically,
)
from . import eventlog
from .paths import PortalPaths

ADMIN_STREAM = ("admin",)
ORIGIN_SUPPLIED = "assessment data"
ORIGIN_PORTAL = "portal"
EDITABLE_FIELDS = (
    "grade", "manager", "cost_center", "monthly_cap_usd", "month_to_date_usd",
)
PREAPPROVAL_FIELDS = ("max_usd", "approved_by", "active")
_MONEY_FIELDS = ("monthly_cap_usd", "month_to_date_usd", "max_usd")


@dataclass
class PreApprovalState:
    id: str
    type: str
    max_usd: Decimal
    approved_by: str
    active: bool
    origin: str


@dataclass
class EmployeeState:
    name: str
    employee_id: str
    grade: str
    manager: str
    cost_center: str
    monthly_cap_usd: Decimal
    month_to_date_usd: Decimal
    active: bool
    origin: str
    preapprovals: list[PreApprovalState] = field(default_factory=list)
    # The supplied entry, so that fields the portal does not manage are kept.
    supplied: dict[str, Any] = field(default_factory=dict)

    def preapproval(self, reference: str) -> PreApprovalState | None:
        wanted = reference.strip().upper()
        return next((p for p in self.preapprovals if p.id.upper() == wanted), None)


def _value(name: str, value: Any) -> Any:
    return Decimal(str(value)) if name in _MONEY_FIELDS else value


def _from_supplied(name: str, entry: dict) -> EmployeeState:
    return EmployeeState(
        name=name,
        employee_id=entry["employee_id"],
        grade=entry["grade"],
        manager=entry.get("manager") or "",
        cost_center=entry.get("cost_center") or "",
        monthly_cap_usd=Decimal(str(entry["monthly_cap_usd"])),
        month_to_date_usd=Decimal(str(entry["month_to_date_usd"])),
        active=True,
        origin=ORIGIN_SUPPLIED,
        preapprovals=[
            PreApprovalState(
                id=a["id"],
                type=a["type"],
                max_usd=Decimal(str(a["max_usd"])),
                approved_by=a.get("approved_by") or "",
                active=True,
                origin=ORIGIN_SUPPLIED,
            )
            for a in entry["preapprovals"]
        ],
        supplied=entry,
    )


def employees(paths: PortalPaths) -> dict[str, EmployeeState]:
    """Current state of every employee, active or not, by employee number."""
    # The supplied file passes the same ambiguity rule as intake first.
    names = load_employee_directory(paths.base_employees_file)
    content = read_json(paths.base_employees_file)
    try:
        state = {}
        for name in names.values():
            employee = _from_supplied(name, content[name])
            state[employee.employee_id] = employee
        for event in eventlog.read(paths, ADMIN_STREAM):
            _apply(state, event)
    except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
        raise CorruptFile("the employee records or their changes are not valid") from None
    return state


def _apply(state: dict[str, EmployeeState], event: dict) -> None:
    """Apply one administrative event. Other event types change no record."""
    kind = event["type"]
    if kind == "employee_created":
        changes = {k: _value(k, v) for k, v in event["changes"].items()}
        employee_id = event["employee_id"]
        if employee_id in state:
            raise ValueError("repeated employee number")
        state[employee_id] = EmployeeState(
            name=event["employee"],
            employee_id=employee_id,
            active=True,
            origin=ORIGIN_PORTAL,
            **{name: changes[name] for name in EDITABLE_FIELDS},
        )
        return
    if not kind.startswith(("employee_", "preapproval_")):
        return
    employee = state[event["employee_id"]]
    if kind == "employee_updated":
        for name, value in event["changes"].items():
            if name not in EDITABLE_FIELDS:
                raise ValueError("field cannot change")
            setattr(employee, name, _value(name, value))
    elif kind == "employee_deactivated":
        employee.active = False
    elif kind == "employee_reactivated":
        employee.active = True
    elif kind == "preapproval_created":
        changes = event["changes"]
        employee.preapprovals.append(
            PreApprovalState(
                id=event["preapproval_id"],
                type=changes["type"],
                max_usd=Decimal(changes["max_usd"]),
                approved_by=changes["approved_by"],
                active=True,
                origin=ORIGIN_PORTAL,
            )
        )
    elif kind == "preapproval_updated":
        approval = employee.preapproval(event["preapproval_id"])
        for name, value in event["changes"].items():
            if name not in PREAPPROVAL_FIELDS:
                raise ValueError("field cannot change")
            setattr(approval, name, _value(name, value))
    else:
        raise ValueError("unknown record event")


def find(paths: PortalPaths, employee_id: str) -> EmployeeState | None:
    return employees(paths).get(employee_id)


def find_by_name(paths: PortalPaths, name: str) -> EmployeeState | None:
    wanted = normalize_name(name)
    return next(
        (e for e in employees(paths).values() if normalize_name(e.name) == wanted), None
    )


def _number(value: Decimal) -> int | float:
    # At most 14 significant digits here, which a float writes back exactly.
    return int(value) if value == value.to_integral_value() else float(value)


def _effective_entry(employee: EmployeeState) -> dict[str, Any]:
    entry = {
        key: value
        for key, value in employee.supplied.items()
        if key != "preapprovals"
    }
    entry.update(
        employee_id=employee.employee_id,
        grade=employee.grade,
        manager=employee.manager,
        cost_center=employee.cost_center,
        monthly_cap_usd=_number(employee.monthly_cap_usd),
        month_to_date_usd=_number(employee.month_to_date_usd),
        # A deactivated approval is not on the record the policy engine reads.
        preapprovals=[
            {
                "id": a.id,
                "type": a.type,
                "max_usd": _number(a.max_usd),
                "approved_by": a.approved_by,
            }
            for a in employee.preapprovals
            if a.active
        ],
    )
    return entry


def _plain(value: object) -> int | float:
    if isinstance(value, Decimal):
        return _number(value)
    raise TypeError("not serializable")


def sync_effective_file(paths: PortalPaths) -> None:
    """Write the records the existing services read, if they differ.

    Inactive employees stay in it: their historical claims must stay reviewable
    and their names must stay screened in replies to other employees.
    """
    content = {e.name: _effective_entry(e) for e in employees(paths).values()}
    text = json.dumps(content, ensure_ascii=False, indent=2, default=_plain) + "\n"
    path = contained_directory(paths, paths.reference) / paths.employees_file.name
    try:
        if read_json(path) == json.loads(text, parse_float=Decimal):
            return
    except (MissingFile, CorruptFile):
        pass
    replace_file_atomically(path, text)
