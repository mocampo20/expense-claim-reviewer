"""Read-only reference data: employees, past claims and exchange rates.

Only the fields the policy needs are kept; notes and other personal details in
the directory are not loaded. Manager names are kept apart from the employee
records, only so that replies can be screened for them. Nothing here writes to
``data/``.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, TypeVar

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    ValidationError,
)

from .config import Paths
from .models import IsoDate, RequiredText, describe_errors, normalize_name
from .money import validate_amount, validate_non_negative
from .storage import CorruptFile, load_employee_directory, read_json

# Technical bound: it keeps every conversion within Decimal precision.
_MAX_RATE = Decimal(1_000_000)

Money = Annotated[Decimal, BeforeValidator(validate_non_negative)]
PositiveMoney = Annotated[Decimal, BeforeValidator(validate_amount)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)


class PreApproval(_Record):
    id: RequiredText
    type: RequiredText
    max_usd: Money


def normalize_reference(reference: str) -> str:
    """Pre-approval ids are compared ignoring case and outer space."""
    return reference.strip().upper()


def _unique_ids(approvals: list[PreApproval]) -> list[PreApproval]:
    if len({normalize_reference(a.id) for a in approvals}) != len(approvals):
        raise ValueError("contains a repeated pre-approval id")
    return approvals


class EmployeeRecord(_Record):
    employee_id: RequiredText
    grade: RequiredText
    monthly_cap_usd: Money
    month_to_date_usd: Money
    preapprovals: Annotated[list[PreApproval], AfterValidator(_unique_ids)]

    def preapproval(self, reference: str) -> PreApproval | None:
        """Find an approval on this record only."""
        wanted = normalize_reference(reference)
        for approval in self.preapprovals:
            if normalize_reference(approval.id) == wanted:
                return approval
        return None


class PastClaim(_Record):
    id: RequiredText
    employee: RequiredText
    expense_date: IsoDate
    vendor: RequiredText
    amount: PositiveMoney
    currency: RequiredText
    category: str
    status: str


def normalize_currency(code: str) -> str:
    return code.strip().upper()


@dataclass(frozen=True)
class Records:
    """A snapshot of the reference data."""

    employees: Mapping[str, EmployeeRecord]  # keyed by normalized name
    past_claims: tuple[PastClaim, ...]
    fx_rates: Mapping[str, Decimal]  # currency code to USD
    # Normalized. For screening replies only; no tool returns them.
    manager_names: frozenset[str] = frozenset()

    def employee(self, name: str) -> EmployeeRecord | None:
        """Exact match after normalization; there is no partial matching."""
        return self.employees.get(normalize_name(name))

    def rate(self, currency: str) -> Decimal | None:
        """Return None for a currency without a rate; one is never invented."""
        return self.fx_rates.get(normalize_currency(currency))

    def claims_on(self, employee: str, expense_date: date) -> list[PastClaim]:
        """The employee's own past claims with this expense date, any status."""
        name = normalize_name(employee)
        return [
            claim
            for claim in self.past_claims
            if claim.expense_date == expense_date
            and normalize_name(claim.employee) == name
        ]


R = TypeVar("R", bound=_Record)


def _parse(model: type[R], content: Any, source: str) -> R:
    try:
        return model.model_validate(content)
    except ValidationError as error:
        details = "; ".join(describe_errors(error))
        raise CorruptFile(f"{source}: invalid record ({details})") from None


def _load_employees(paths: Paths) -> dict[str, EmployeeRecord]:
    path = paths.employees_file
    # The same name lookup as intake, including its ambiguity rule.
    directory = load_employee_directory(path)
    content = read_json(path)
    return {
        key: _parse(EmployeeRecord, content[name], path.name)
        for key, name in directory.items()
    }


def _load_past_claims(paths: Paths) -> tuple[PastClaim, ...]:
    path = paths.past_claims_file
    content = read_json(path)
    if not isinstance(content, list):
        raise CorruptFile(f"{path.name}: expected a JSON array")
    claims = tuple(_parse(PastClaim, entry, path.name) for entry in content)
    if len({claim.id for claim in claims}) != len(claims):
        raise CorruptFile(f"{path.name}: contains a repeated claim id")
    return claims


def _load_fx_rates(paths: Paths) -> dict[str, Decimal]:
    """Metadata keys such as ``_about`` are not currencies."""
    path = paths.fx_rates_file
    content = read_json(path)
    if not isinstance(content, dict):
        raise CorruptFile(f"{path.name}: expected a JSON object")
    rates: dict[str, Decimal] = {}
    for key, value in content.items():
        if key.startswith("_"):
            continue
        code = normalize_currency(key)
        rate = Decimal(value) if type(value) is int else value
        if not (
            isinstance(rate, Decimal) and rate.is_finite() and 0 < rate < _MAX_RATE
        ):
            raise CorruptFile(f"{path.name}: invalid exchange rate")
        if code in rates:
            raise CorruptFile(f"{path.name}: contains a repeated currency")
        rates[code] = rate
    return rates


def _load_manager_names(paths: Paths) -> frozenset[str]:
    entries = read_json(paths.employees_file).values()
    names = (entry.get("manager") for entry in entries)
    return frozenset(
        normalize_name(name) for name in names if isinstance(name, str) and name.strip()
    )


def load_records(paths: Paths) -> Records:
    """Load all reference data. Fails closed on any unreadable or invalid file."""
    return Records(
        employees=_load_employees(paths),
        past_claims=_load_past_claims(paths),
        fx_rates=_load_fx_rates(paths),
        manager_names=_load_manager_names(paths),
    )
