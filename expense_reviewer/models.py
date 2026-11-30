"""Claim schema, structural validation and review-time warnings.

Two levels of problem are kept apart:

* A *structural error* makes the claim unusable (bad type, missing field, invalid
  date or amount). Validation fails and nothing is saved.
* A *warning* is something the review must deal with (unsupported currency, blank
  description, future expense date). The claim is accepted despite it.

The schema does not check that the employee exists, so that stored claims stay
readable if the directory changes. Intake enforces that rule before saving.
"""

import json
import re
import secrets
from collections.abc import Collection
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
)

from .money import format_amount, validate_amount

MAX_TEXT_LENGTH = 200
MAX_DESCRIPTION_LENGTH = 5000

_CLAIM_ID = re.compile(r"CLM-[A-Z0-9-]{4,40}")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ISO_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(\.[0-9]{3}([0-9]{3})?)?(Z|[+-][0-9]{2}:[0-9]{2})"
)


# --- Field validators ---------------------------------------------------------


def validate_claim_id(value: str) -> str:
    """Accept only ids that are also safe file names (no separators or dots)."""
    if not isinstance(value, str) or not _CLAIM_ID.fullmatch(value):
        raise ValueError(
            "must be 'CLM-' followed by 4 to 40 uppercase letters, digits or hyphens"
        )
    return value


def _parse_expense_date(value: object) -> date:
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError("must be a valid date written as YYYY-MM-DD")


def _parse_timestamp(value: str) -> datetime:
    """Parse a timestamp to UTC. Python 3.10 does not understand a 'Z' suffix."""
    try:
        if _ISO_TIMESTAMP.fullmatch(value):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise ValueError(
        "must be a valid date and time with a timezone, such as 2026-03-02T09:10:00Z"
    )


def _check_timestamp(value: str) -> str:
    _parse_timestamp(value)
    return value


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


RequiredText = Annotated[
    str, Field(max_length=MAX_TEXT_LENGTH), AfterValidator(_not_blank)
]


# --- Claim --------------------------------------------------------------------


class Claim(BaseModel):
    """One expense claim, in the format of ``data/claims.json``.

    The model keeps text exactly as received (intake replaces only the employee
    name with its directory spelling). ``submitted_at`` stays a string so that an
    imported timestamp is preserved character for character.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: Annotated[str, AfterValidator(validate_claim_id)]
    employee: RequiredText
    submitted_at: Annotated[str, AfterValidator(_check_timestamp)]
    expense_date: Annotated[date, BeforeValidator(_parse_expense_date)]
    category: RequiredText
    vendor: RequiredText
    amount: Annotated[Decimal, BeforeValidator(validate_amount)]
    currency: RequiredText
    receipt: Literal["attached", "missing"]
    pre_approval: Annotated[str, Field(max_length=MAX_TEXT_LENGTH)] | None = None
    description: Annotated[str, Field(max_length=MAX_DESCRIPTION_LENGTH)]

    @property
    def submitted_on(self) -> date:
        """UTC calendar date of submission."""
        return _parse_timestamp(self.submitted_at).date()

    def to_json(self) -> str:
        """Serialize with fields in schema order and the amount exact.

        ``json`` cannot write a Decimal as a number without going through float,
        so this flat object is rendered field by field.
        """
        lines = []
        for name, value in self:
            if isinstance(value, Decimal):
                rendered = format_amount(value)
            elif isinstance(value, date):
                rendered = json.dumps(value.isoformat())
            else:
                rendered = json.dumps(value, ensure_ascii=False)
            lines.append(f"  {json.dumps(name)}: {rendered}")
        return "{\n" + ",\n".join(lines) + "\n}\n"


def generate_claim_id(now: datetime) -> str:
    """Return a new id: ``CLM-<UTC date>-<random hex>``."""
    day = now.astimezone(timezone.utc).strftime("%Y%m%d")
    return f"CLM-{day}-{secrets.token_hex(4).upper()}"


def format_timestamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- Reporting problems -------------------------------------------------------


def describe_errors(error: ValidationError) -> list[str]:
    """Turn a validation error into short messages that omit field values."""
    messages = []
    for detail in error.errors(include_url=False, include_input=False):
        field = ".".join(str(part) for part in detail["loc"]) or "claim"
        message = detail["msg"].removeprefix("Value error, ")
        messages.append(f"{field}: {message}")
    return messages


def field_error(name: str, value: object) -> str | None:
    """Return the structural error for one field, or None if it is valid."""
    try:
        Claim.model_validate({name: value})
    except ValidationError as error:
        for detail in error.errors(include_url=False, include_input=False):
            if detail["loc"] and detail["loc"][0] == name:
                return detail["msg"].removeprefix("Value error, ")
    return None


def normalize_name(name: str) -> str:
    """Trim, collapse whitespace and fold case, for comparing names."""
    return " ".join(name.split()).casefold()


def review_warnings(claim: Claim, supported_currencies: Collection[str]) -> list[str]:
    """Return the problems that the review, not intake, must resolve."""
    warnings = []
    if claim.currency not in supported_currencies:
        warnings.append("currency has no exchange rate")
    if not claim.description.strip():
        warnings.append("description is blank")
    if claim.expense_date > claim.submitted_on:
        warnings.append("expense_date is after the submission date")
    return warnings
