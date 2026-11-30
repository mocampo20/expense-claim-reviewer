"""Schemas (Claim, Facts, Evaluation, decisions), validation and warnings.

For claims, two levels of problem are kept apart:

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
    PrivateAttr,
    ValidationError,
    model_validator,
)

from .money import CENT, format_amount, parse_decimal_text, validate_amount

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

MAX_SUPPLEMENT_LENGTH = 1000
MAX_SUPPLEMENTS = 10


class Supplement(BaseModel):
    """Information a chat user added after intake, kept exactly as confirmed.

    It is an assertion, never a record: ``verified`` cannot be true, and it
    changes no claim field (so not ``receipt`` either).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: Annotated[str, Field(pattern=r"^S[1-9][0-9]?$")]
    text: Annotated[str, Field(min_length=1, max_length=MAX_SUPPLEMENT_LENGTH)]
    source: Literal["chat_user"]
    verified: Literal[False]
    confirmed_at: Annotated[str, AfterValidator(_check_timestamp)]
    # What the user was looking at when adding it.
    decision_revision: Annotated[int, Field(ge=0)]
    session_id: Annotated[str, Field(max_length=MAX_TEXT_LENGTH)]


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

    # Not a claim field: never serialized into the claim file. Only the claim
    # store sets it, from the separate supplement file.
    _supplements: tuple[Supplement, ...] = PrivateAttr(default=())

    @property
    def supplements(self) -> tuple[Supplement, ...]:
        return self._supplements

    def with_supplements(self, supplements: Collection[Supplement]) -> "Claim":
        combined = self.model_copy()
        combined._supplements = tuple(supplements)
        return combined

    @property
    def stated_texts(self) -> tuple[str, ...]:
        """Everything somebody typed about this claim. All of it is untrusted."""
        original = (
            self.description, self.vendor, self.category, self.pre_approval or ""
        )
        return (*original, *(entry.text for entry in self._supplements))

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


# --- Facts: an extractor's structured reading of one claim --------------------

MAX_ITEMS = 100


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


# Verbatim or free text that may be as long as a description.
LongText = Annotated[
    str, Field(max_length=MAX_DESCRIPTION_LENGTH), AfterValidator(_not_blank)
]
DecimalText = Annotated[Decimal, BeforeValidator(parse_decimal_text)]
IsoDate = Annotated[date, BeforeValidator(_parse_expense_date)]
DayCount = Annotated[int, Field(ge=1, le=366)]

# Kinds that EX-205 lists as never reimbursable.
PROHIBITED_KINDS = (
    "gym_wellness",
    "groceries_household",
    "fine_penalty",
    "gift_card_cash",
    "personal_travel",
    "family_entertainment",
)


class MealDetails(_Strict):
    """A detail the claim does not give stays None; it must not be guessed."""

    meal_date: IsoDate | None = None
    # Includes the employee.
    people_count: Annotated[int, Field(ge=1, le=1000)] | None = None
    # Names of the other people, not including the employee.
    attendees: Annotated[list[RequiredText], Field(max_length=MAX_ITEMS)] = []
    guest_organisation: RequiredText | None = None
    business_purpose: LongText | None = None
    # None means the claim says nothing about alcohol.
    alcohol: Literal["none", "itemised", "not_itemised"] | None = None


class Night(_Strict):
    date: IsoDate | None = None
    rate: DecimalText  # in the claim currency


class HotelDetails(_Strict):
    city: RequiredText | None = None
    nights: Annotated[list[Night], Field(min_length=1, max_length=366)] | None = None


class PerDiemDetails(_Strict):
    start: IsoDate | None = None
    end: IsoDate | None = None
    days: DayCount | None = None
    overnight: bool | None = None


class FlightDetails(_Strict):
    cabin: Literal["economy", "premium_economy", "business", "first"] | None = None
    duration_hours: DecimalText | None = None


class ParkingDetails(_Strict):
    days: DayCount | None = None


class _Item(_Strict):
    description: RequiredText
    # In the claim currency. None only when the claim does not itemise it.
    amount: DecimalText | None
    # Verbatim claim text that supports the classification.
    quote: LongText
    # Verbatim description or supplement text that states why the expense was for
    # work. None if neither says. Optional, so earlier facts stay valid.
    business_purpose_quote: LongText | None = None


class MealItem(_Item):
    kind: Literal["business_meal"]
    details: MealDetails


class HotelItem(_Item):
    kind: Literal["hotel"]
    details: HotelDetails


class PerDiemItem(_Item):
    kind: Literal["per_diem"]
    details: PerDiemDetails


class FlightItem(_Item):
    kind: Literal["flight"]
    details: FlightDetails


class ParkingItem(_Item):
    kind: Literal["airport_parking"]
    details: ParkingDetails


class PlainItem(_Item):
    """A kind that needs no details."""

    kind: Literal[
        "alcohol",
        "client_entertainment",
        "ground_transport",
        "equipment",
        "software",
        "other",
        "gym_wellness",
        "groceries_household",
        "fine_penalty",
        "gift_card_cash",
        "personal_travel",
        "family_entertainment",
    ]
    details: None = None


Item = Annotated[
    MealItem | HotelItem | PerDiemItem | FlightItem | ParkingItem | PlainItem,
    Field(discriminator="kind"),
]


class TripwireNote(_Strict):
    term: RequiredText
    quote: LongText
    explanation: LongText


class Facts(_Strict):
    """What the claim text says. It has no authority over records: the employee,
    total, currency, dates and receipt status always come from files."""

    items: Annotated[list[Item], Field(min_length=1, max_length=MAX_ITEMS)]
    injection_quote: LongText | None = None
    tripwire_notes: Annotated[list[TripwireNote], Field(max_length=MAX_ITEMS)] = []


# --- Evaluation: the policy engine's output -----------------------------------

DecisionName = Literal["approve", "reject", "needs_info", "escalate"]
EscalationTarget = Literal["manager", "finance-controller", "compliance", "none"]
Flag = Literal[
    "alcohol_excluded",
    "over_limit",
    "duplicate",
    "late_submission",
    "split_purchase",
    "missing_receipt",
    "invalid_preapproval",
    "prohibited_item",
    "double_claim",
    "monthly_cap_exceeded",
    "injection_attempt",
]
PolicyRef = Literal[
    "EX-200", "EX-201", "EX-202", "EX-203", "EX-204", "EX-205", "EX-206"
]
CheckName = Literal[
    "prohibited_item",
    "duplicate",
    "late_filing",
    "split_purchase",
    "documentation",
    "amount",
    "monthly_cap",
    "approve",
]


class CheckResult(_Strict):
    """One executed check. Checks that did not run are not listed."""

    step: Annotated[int, Field(ge=1, le=8)]
    check: CheckName
    result: Literal["passed", "settled"]
    detail: str


class CalculationLine(_Strict):
    """How one item, or one hotel night, contributes to the amount."""

    item_index: int
    kind: str
    label: str
    amount: Decimal  # in ``currency``
    currency: str
    rate: Decimal
    amount_usd: Decimal
    limit_usd: Decimal | None
    reimbursable_usd: Decimal
    note: str


def check_escalation(decision: str, target: str, reason: str | None) -> None:
    """A target and a one-line reason belong to escalations, and only to them."""
    escalated = decision == "escalate"
    if escalated != (target != "none"):
        raise ValueError("escalation target does not match the decision")
    if escalated:
        if not reason or not reason.strip() or len(reason.splitlines()) != 1:
            raise ValueError("an escalation needs a one-line reason")
    elif reason is not None:
        raise ValueError("only an escalation may have a reason")


class Evaluation(_Strict):
    evaluation_id: str
    claim_digest: str
    settled_by: CheckName
    decision: DecisionName
    approved_amount_usd: Decimal
    # The converted claim total, if an executed check needed it.
    claimed_amount_usd: Decimal | None
    # The step 6 result, if step 6 ran. It is not a recommendation by itself.
    reimbursable_amount_usd: Decimal | None
    escalate_to: EscalationTarget
    escalation_reason: str | None
    flags: tuple[Flag, ...]
    policy_refs: tuple[PolicyRef, ...]
    missing_items: tuple[str, ...]
    calculation_lines: tuple[CalculationLine, ...]
    check_trace: tuple[CheckResult, ...]
    reply_requirements: tuple[str, ...]
    review_warnings: tuple[str, ...]

    @model_validator(mode="after")
    def _enforce_invariants(self) -> "Evaluation":
        """Refuse a forbidden result even if a check is wrong."""
        if self.decision == "approve":
            if self.claimed_amount_usd is None or not (
                0 < self.approved_amount_usd <= self.claimed_amount_usd
            ):
                raise ValueError(
                    "an approval must be above zero and at most the claimed amount"
                )
        elif self.approved_amount_usd != 0:
            raise ValueError("only an approval may have an amount")

        check_escalation(self.decision, self.escalate_to, self.escalation_reason)

        if "prohibited_item" in self.flags and self.decision != "reject":
            raise ValueError("a prohibited item can only be rejected")
        return self


# --- Decisions: the untrusted proposal and the saved deliverable --------------

MAX_REPLY_LENGTH = 4000
MAX_REASON_LENGTH = 500

ReplyText = Annotated[
    str, Field(max_length=MAX_REPLY_LENGTH), AfterValidator(_not_blank)
]


class DecisionProposal(_Strict):
    """A decision someone, normally the model, asks to save. Nothing in it is
    trusted: the save gate compares it with its own evaluation."""

    evaluation_id: Annotated[str, Field(max_length=MAX_TEXT_LENGTH)]
    claim_id: Annotated[str, AfterValidator(validate_claim_id)]
    decision: DecisionName
    # A decimal string such as "198.00"; floats and ints are refused.
    approved_amount_usd: DecimalText
    policy_refs: Annotated[list[PolicyRef], Field(max_length=20)]
    flags: Annotated[list[Flag], Field(max_length=20)]
    reply_to_employee: ReplyText
    escalate_to: EscalationTarget
    escalation_reason: (
        Annotated[str, Field(max_length=MAX_REASON_LENGTH)] | None
    ) = None


class Deliverable(_Strict):
    """The saved decision: the seven policy fields, plus ``escalation_reason``
    for an escalation only. It holds no internal evaluation metadata."""

    claim_id: Annotated[str, AfterValidator(validate_claim_id)]
    decision: DecisionName
    approved_amount_usd: Decimal
    policy_refs: tuple[PolicyRef, ...]
    flags: tuple[Flag, ...]
    reply_to_employee: ReplyText
    escalate_to: EscalationTarget
    escalation_reason: str | None = None

    @model_validator(mode="after")
    def _enforce_invariants(self) -> "Deliverable":
        amount = self.approved_amount_usd
        if not amount.is_finite() or amount != amount.quantize(CENT):
            raise ValueError("the amount must have at most two decimal places")
        if self.decision == "approve":
            if amount <= 0:
                raise ValueError("an approval must be above zero")
        elif amount != 0:
            raise ValueError("only an approval may have an amount")
        check_escalation(self.decision, self.escalate_to, self.escalation_reason)
        return self

    def to_json(self) -> str:
        """Keys in policy order; the amount is a JSON number with two decimals."""
        lines = []
        for name, value in self:
            if name == "escalation_reason" and value is None:
                continue
            if isinstance(value, Decimal):
                rendered = format_amount(value.quantize(CENT))
            else:
                rendered = json.dumps(value, ensure_ascii=False)
            lines.append(f"  {json.dumps(name)}: {rendered}")
        return "{\n" + ",\n".join(lines) + "\n}\n"
