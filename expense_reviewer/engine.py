"""Deterministic policy engine for EX-200 to EX-206.

``evaluate(claim, facts, records)`` is pure: no files, clock, model or network.
``facts`` says what the claim text describes; every record, rate, date and total
comes from the claim and the reference data. The free-text description is read
here only to find a pre-approval number and to match quotes.

The checks in ``CHECKS`` run in the order fixed by EX-200. The first one that
settles the claim ends the evaluation: no later check runs, for any purpose.

EX-200 citation strategy: EX-200 is cited exactly when its first-check-wins rule
ends the evaluation while a later settling check is still unrun, that is, when
steps 1 to 6 settle the claim. It depends only on which check settled, never on
what a later check would have found. It is not cited for step 7 or 8, where every
settling check has run.

Choices the policy leaves open are documented in section 9 of
``docs/architecture.md``; their codes (A1, B6, C4...) appear in comments below.
"""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from functools import cached_property

from pydantic import ValidationError

from .models import (
    PROHIBITED_KINDS,
    CalculationLine,
    CheckResult,
    Claim,
    Evaluation,
    Facts,
    FlightItem,
    HotelItem,
    MealItem,
    ParkingItem,
    PerDiemItem,
    describe_errors,
    normalize_name,
)
from .money import convert_to_usd, format_amount
from .records import PastClaim, PreApproval, Records, normalize_currency

# --- Policy figures (USD) -----------------------------------------------------

FILING_DEADLINE_DAYS = 60  # EX-204
RECEIPT_THRESHOLD = Decimal("25.00")  # EX-204
EQUIPMENT_APPROVAL_FROM = Decimal("150.00")  # EX-203, EX-205
EQUIPMENT_MAXIMUM = Decimal("1000.00")  # EX-203
ENTERTAINMENT_APPROVAL_OVER = Decimal("200.00")  # EX-201
MEAL_LIMIT_PER_PERSON = Decimal("75.00")  # EX-201
HOTEL_LIMIT = Decimal("220.00")  # EX-202
HIGH_COST_HOTEL_LIMIT = Decimal("320.00")  # EX-202
PER_DIEM_RATE = Decimal("60.00")  # EX-202
PARKING_LIMIT_PER_DAY = Decimal("25.00")  # EX-202
BUSINESS_CLASS_MIN_HOURS = Decimal("6")  # EX-202
GRADE_CAPS = {  # EX-205; the employee record is authoritative (B10)
    "L1": Decimal("1500"),
    "L2": Decimal("2500"),
    "L3": Decimal("4000"),
}
HIGH_COST_CITIES = frozenset(
    {"london", "new york", "new york city", "san francisco", "singapore",
     "zurich", "zürich"}
)

ZERO = Decimal("0.00")

# [Interpretation] C11 and C12, not policy text: these kinds need a stated work
# purpose before approval. For other reimbursable kinds a missing purpose only
# warns the reviewer. No article states this requirement.
PURPOSE_REQUIRED_KINDS = frozenset({"other", "client_entertainment"})
# A single word cannot state a reason. This is a floor, not a test of meaning.
MIN_PURPOSE_WORDS = 2
# Starts every reviewer note about a business purpose, to set it apart.
PURPOSE_ADVISORY = "Business purpose note (advisory, not a policy violation): "

# The article whose rules govern each reimbursable kind.
_KIND_ARTICLE = {
    "business_meal": "EX-201",
    "alcohol": "EX-201",
    "client_entertainment": "EX-201",
    "flight": "EX-202",
    "hotel": "EX-202",
    "per_diem": "EX-202",
    "ground_transport": "EX-202",
    "airport_parking": "EX-202",
    "equipment": "EX-203",
    "other": "EX-204",  # C11: no category rule exists
}
# C4: these need a receipt at any amount. Equipment under $150 does too.
_ALWAYS_NEEDS_RECEIPT = frozenset({"hotel", "airport_parking", "ground_transport"})
_APPROVAL_ARTICLE = {
    "equipment": "EX-203",
    "client_entertainment": "EX-201",
    "travel_business_class": "EX-202",
}
_APPROVAL_LABEL = {
    "equipment": "equipment",
    "client_entertainment": "client entertainment",
    "travel_business_class": "business class travel",
}

_MEAL_OCCASION = re.compile(r"\b(breakfast|brunch|lunch|dinner|supper)s?\b", re.I)
_MONTHS = (
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
)

_PREAPPROVAL_ID = re.compile(
    r"(?<![A-Za-z0-9-])PA-[0-9]+(?![A-Za-z0-9]|-[A-Za-z0-9])", re.IGNORECASE
)


class FactsError(ValueError):
    """The facts are malformed or contradict the claim. No decision is made."""

    def __init__(self, code: str, messages: list[str]) -> None:
        super().__init__(f"{code}: {'; '.join(messages)}")
        self.code = code
        self.messages = messages


def _usd(amount: Decimal) -> str:
    return f"USD {format_amount(amount)}"


# --- Fact validation ----------------------------------------------------------


def parse_facts(data: object) -> Facts:
    """Validate untrusted structured data against the Facts schema."""
    try:
        return Facts.model_validate(data)
    except ValidationError as error:
        raise FactsError("INVALID_FACTS", describe_errors(error)) from None


def _check_quotes(claim: Claim, facts: Facts) -> None:
    texts = claim.stated_texts
    quotes = [(f"items.{i}.quote", item.quote) for i, item in enumerate(facts.items)]
    quotes += [
        (f"tripwire_notes.{i}.quote", note.quote)
        for i, note in enumerate(facts.tripwire_notes)
    ]
    if facts.injection_quote is not None:
        quotes.append(("injection_quote", facts.injection_quote))
    missing = [
        f"{name}: not found verbatim in the claim"
        for name, quote in quotes
        if not any(quote in text for text in texts)
    ]
    # A purpose must come from what was written about the expense: the category,
    # vendor and pre-approval fields cannot supply it.
    purpose_texts = (claim.description, *(entry.text for entry in claim.supplements))
    missing += [
        f"items.{i}.business_purpose_quote: not found verbatim in the description "
        "or a supplement"
        for i, item in enumerate(facts.items)
        if item.business_purpose_quote is not None
        and not any(item.business_purpose_quote in text for text in purpose_texts)
    ]
    if missing:
        raise FactsError("QUOTE_NOT_IN_CLAIM", missing)


def _check_sums(claim: Claim, facts: Facts) -> None:
    """Items must add up to the claim; unknown amounts may leave a remainder."""
    known = sum((i.amount for i in facts.items if i.amount is not None), ZERO)
    complete = all(item.amount is not None for item in facts.items)
    if known > claim.amount or (complete and known != claim.amount):
        raise FactsError(
            "ITEMS_DO_NOT_SUM",
            [
                f"item amounts total {format_amount(known)}, "
                f"the claim is {format_amount(claim.amount)}"
            ],
        )


def _check_consistency(claim: Claim, facts: Facts) -> None:
    problems = []
    ranges = []
    for index, item in enumerate(facts.items):
        if isinstance(item, HotelItem) and item.details.nights is not None:
            nights = item.details.nights
            total = sum((night.rate for night in nights), ZERO)
            if item.amount is not None and total != item.amount:
                problems.append(f"items.{index}: night rates do not add up to the item")
            elif total > claim.amount:
                problems.append(f"items.{index}: night rates exceed the claim")
            dates = [night.date for night in nights if night.date is not None]
            if len(set(dates)) != len(dates):
                problems.append(f"items.{index}: a night is listed twice")
        elif isinstance(item, MealItem):
            details = item.details
            if (
                details.people_count is not None
                and len(details.attendees) > details.people_count - 1
            ):
                problems.append(
                    f"items.{index}: more other attendees than people_count allows"
                )
        elif isinstance(item, PerDiemItem):
            start, end = item.details.start, item.details.end
            if start is not None and end is not None and start <= end:
                if any(start <= other_end and end >= other_start
                       for other_start, other_end in ranges):
                    problems.append(f"items.{index}: per-diem days overlap")
                ranges.append((start, end))

    meals = [item for item in facts.items if isinstance(item, MealItem)]
    has_alcohol_item = any(item.kind == "alcohol" for item in facts.items)
    if has_alcohol_item and meals and all(
        meal.details.alcohol == "none" for meal in meals
    ):
        problems.append("an alcohol item contradicts meals that state no alcohol")
    if not has_alcohol_item and any(
        meal.details.alcohol == "itemised" for meal in meals
    ):
        problems.append("itemised alcohol needs a separate alcohol item")
    if problems:
        raise FactsError("INVALID_FACTS", problems)


def validate_facts(claim: Claim, facts: Facts) -> None:
    """Check the facts against the claim itself. Uses no records or rates."""
    _check_quotes(claim, facts)
    _check_sums(claim, facts)
    _check_consistency(claim, facts)


# --- Record lookups, also used by the review tools ----------------------------


def cited_reference(claim: Claim) -> tuple[str | None, str | None]:
    """The pre-approval the claim cites (B6), with a reviewer warning or None.

    It is the claim's field, or else exactly one id in the description and the
    supplements. A cited id proves nothing: it is checked against the record.
    """
    supplied = (claim.pre_approval or "").strip()
    texts = (claim.description, *(entry.text for entry in claim.supplements))
    mentioned = sorted(
        {m.upper() for text in texts for m in _PREAPPROVAL_ID.findall(text)}
    )
    if supplied:
        if any(reference != supplied.upper() for reference in mentioned):
            return supplied, (
                "the description mentions a different pre-approval from the "
                "claim field; only the field was tested"
            )
        return supplied, None
    if len(mentioned) > 1:
        return None, "the description mentions several pre-approvals; none was assumed"
    return (mentioned[0] if mentioned else None), None


def same_vendor_same_day(claim: Claim, records: Records) -> list[PastClaim]:
    """The employee's own past claims at this vendor on this date (B3, B4)."""
    vendor = normalize_name(claim.vendor)
    return [
        past
        for past in records.claims_on(claim.employee, claim.expense_date)
        if normalize_name(past.vendor) == vendor
    ]


def find_duplicates(claim: Claim, records: Records) -> list[PastClaim]:
    """Same employee, vendor, date, amount and own currency (EX-205, EX-206)."""
    currency = normalize_currency(claim.currency)
    return [
        past
        for past in same_vendor_same_day(claim, records)
        if past.amount == claim.amount
        and normalize_currency(past.currency) == currency
    ]


def past_amounts_usd(
    history: list[PastClaim], records: Records
) -> list[Decimal] | None:
    """Each past claim in USD; None if any currency has no rate."""
    amounts = []
    for past in history:
        rate = records.rate(past.currency)
        if rate is None:
            return None
        amounts.append(convert_to_usd(past.amount, rate))
    return amounts


# --- Evaluation state ---------------------------------------------------------


@dataclass(frozen=True)
class _Settled:
    decision: str
    detail: str
    refs: frozenset[str]
    flags: frozenset[str] = frozenset()
    approved: Decimal = ZERO
    escalate_to: str = "none"
    reason: str | None = None
    missing: tuple[str, ...] = ()
    replies: tuple[str, ...] = ()


@dataclass
class _Context:
    """Inputs plus what executed checks have established.

    Conversions and lookups happen only when a running check asks for them.
    """

    claim: Claim
    facts: Facts
    records: Records
    flags: set[str] = field(default_factory=set)
    # Articles behind the amount and accepted pre-approvals, for steps 6 to 8.
    amount_refs: set[str] = field(default_factory=set)
    accepted: dict[str, PreApproval] = field(default_factory=dict)
    lines: list[CalculationLine] = field(default_factory=list)
    # By item index: the meal it belongs to; and each meal's unused limit (C20).
    meal_of: dict[int, tuple] = field(default_factory=dict)
    meal_remaining: dict[tuple, Decimal] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    claimed_usd: Decimal | None = None
    reimbursable_usd: Decimal | None = None

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    @property
    def is_foreign(self) -> bool:
        return normalize_currency(self.claim.currency) != "USD"

    def usd(self, amount: Decimal) -> Decimal | None:
        """Convert an amount in the claim currency; None without a rate."""
        rate = self.records.rate(self.claim.currency)
        return None if rate is None else convert_to_usd(amount, rate)

    def claim_total_usd(self) -> Decimal | None:
        self.claimed_usd = self.usd(self.claim.amount)
        return self.claimed_usd

    def items_of(self, kind: str) -> list:
        return [item for item in self.facts.items if item.kind == kind]

    # Same vendor, same day (EX-203, EX-205)

    @cached_property
    def vendor_day_history(self) -> list[PastClaim]:
        return same_vendor_same_day(self.claim, self.records)

    @property
    def vendor_day_is_foreign(self) -> bool:
        return self.is_foreign or any(
            normalize_currency(past.currency) != "USD"
            for past in self.vendor_day_history
        )

    def vendor_day_amounts(self) -> list[Decimal] | None:
        """This claim, then each past claim, in USD; None if any has no rate."""
        own = self.claim_total_usd()
        past = past_amounts_usd(self.vendor_day_history, self.records)
        return None if own is None or past is None else [own, *past]

    @cached_property
    def vendor_day_total(self) -> Decimal | None:
        amounts = self.vendor_day_amounts()
        return None if amounts is None else sum(amounts, ZERO)

    # Pre-approvals (EX-206, B6)

    @cached_property
    def cited_reference(self) -> str | None:
        reference, warning = cited_reference(self.claim)
        if warning is not None:
            self.warn(warning)
        return reference

    def approval_problem(self, kind: str, amount_usd: Decimal | None) -> str | None:
        """Why the cited reference is not valid for ``kind``, or None if it is.

        With an unknown amount, the maximum cannot be tested.
        """
        reference = self.cited_reference
        if reference is None:
            return "no pre-approval was cited"
        record = self.records.employee(self.claim.employee)
        approval = None if record is None else record.preapproval(reference)
        if approval is None:
            return "the cited pre-approval is not on this employee's record"
        if approval.type != kind:
            return "the cited pre-approval has the wrong type"
        if amount_usd is not None and approval.max_usd < amount_usd:
            return "the cited pre-approval maximum is below the amount"
        return None

    def accept_approval(self, kind: str) -> None:
        record = self.records.employee(self.claim.employee)
        self.accepted[kind] = record.preapproval(self.cited_reference)
        self.warn("earlier use of the accepted pre-approval cannot be checked")

    def warn_other_approval(self, kind: str, amount_usd: Decimal | None) -> None:
        """For the reviewer only: no approval is ever substituted (B6)."""
        record = self.records.employee(self.claim.employee)
        if record is None or amount_usd is None:
            return
        if any(a.type == kind and a.max_usd >= amount_usd for a in record.preapprovals):
            self.warn(
                "the record holds another approval that would cover this amount; "
                "it was not applied because the claim does not cite it"
            )

    # Per diem (EX-202)

    def covered_by_per_diem(self, meal: MealItem) -> bool:
        day = meal.details.meal_date
        return day is not None and any(
            item.details.overnight is True
            and item.details.start is not None
            and item.details.end is not None
            and item.details.start <= day <= item.details.end
            for item in self.items_of("per_diem")
        )


# --- Step 1: prohibited items -------------------------------------------------


def _check_prohibited(ctx: _Context) -> _Settled | str:
    """EX-205 items, plus software (EX-203, A2): any one rejects everything (A6)."""
    found = [
        item
        for item in ctx.facts.items
        if item.kind in PROHIBITED_KINDS or item.kind == "software"
    ]
    if not found:
        return "no prohibited item"
    software = [item for item in found if item.kind == "software"]
    refs = set()
    if software:
        refs.add("EX-203")
    if len(software) < len(found):
        refs.add("EX-205")
    names = ", ".join(item.description for item in found)
    replies = [f"name what is never reimbursable: {names}"]
    if software:
        replies.append("direct software and subscriptions to IT")
    return _Settled(
        "reject",
        f"never reimbursable: {', '.join(sorted({item.kind for item in found}))}",
        refs=frozenset(refs),
        flags=frozenset({"prohibited_item"}),
        replies=tuple(replies),
    )


# --- Step 2: duplicates -------------------------------------------------------


def _vendor_key(vendor: str) -> str:
    return "".join(ch for ch in vendor.casefold() if ch.isalnum())


def _check_duplicate(ctx: _Context) -> _Settled | str:
    """Same employee, vendor, date, amount and own currency (EX-205, EX-206)."""
    claim = ctx.claim
    currency = normalize_currency(claim.currency)
    same_money = [
        past
        for past in ctx.records.claims_on(claim.employee, claim.expense_date)
        if past.amount == claim.amount
        and normalize_currency(past.currency) == currency
    ]
    matches = find_duplicates(claim, ctx.records)
    if matches:
        ids = ", ".join(past.id for past in matches)
        return _Settled(
            "reject",
            f"repeats earlier claim {ids}",
            refs=frozenset({"EX-205"}),
            flags=frozenset({"duplicate"}),
            replies=(f"point to the employee's own earlier claim: {ids}",),
        )
    key = _vendor_key(claim.vendor)
    for past in same_money:
        other = _vendor_key(past.vendor)
        if key and other and (key in other or other in key):
            ctx.warn(
                f"possible duplicate of {past.id}: same date and amount, "
                "similar vendor name"
            )
    return "no duplicate"


# --- Step 3: late filing ------------------------------------------------------


def _check_late(ctx: _Context) -> _Settled | str:
    gap = (ctx.claim.submitted_on - ctx.claim.expense_date).days
    if gap <= FILING_DEADLINE_DAYS:
        return f"submitted {gap} days after the expense date"
    return _Settled(
        "escalate",
        f"submitted {gap} days after the expense date",
        refs=frozenset({"EX-204"}),
        flags=frozenset({"late_submission"}),
        escalate_to="finance-controller",
        reason=(
            f"Submitted {gap} days after the expense date; "
            f"the limit is {FILING_DEADLINE_DAYS} days."
        ),
        replies=(
            "say that a finance controller will decide whether to make an exception",
        ),
    )


# --- Step 4: split purchases --------------------------------------------------


def _check_split(ctx: _Context) -> _Settled | str:
    """Applies to equipment; same-day history counts in any category (C1)."""
    if not ctx.items_of("equipment"):
        return "not an equipment purchase"
    if not ctx.vendor_day_history:
        return "no other purchase at this vendor on this date"
    amounts = ctx.vendor_day_amounts()
    if amounts is None:
        ctx.warn("a split purchase cannot be tested without an exchange rate")
        return "cannot be determined without an exchange rate"
    if any(amount >= EQUIPMENT_APPROVAL_FROM for amount in amounts):
        return "not every purchase is under the equipment threshold"  # C3
    total = sum(amounts, ZERO)
    if total <= EQUIPMENT_APPROVAL_FROM:  # C2: "over" is strict
        return f"same-day total {_usd(total)} is not over the threshold"

    refs = {"EX-203", "EX-205"}
    if ctx.vendor_day_is_foreign:
        refs.add("EX-206")
    if ctx.cited_reference is not None:
        if ctx.approval_problem("equipment", total) is None:
            ctx.accept_approval("equipment")
            ctx.amount_refs.add("EX-206")
            return f"a valid pre-approval covers the same-day total {_usd(total)}"
        refs.add("EX-206")  # a pre-approval was tested
    ids = ", ".join(past.id for past in ctx.vendor_day_history)
    return _Settled(
        "escalate",
        f"same-day total {_usd(total)} with {ids}, each purchase under the threshold",
        refs=frozenset(refs),
        flags=frozenset({"split_purchase"}),
        escalate_to="compliance",
        reason=(
            f"Same-vendor, same-day purchases total {_usd(total)}, each under "
            f"{_usd(EQUIPMENT_APPROVAL_FROM)}, with no covering pre-approval."
        ),
        replies=(
            "say that the claim needs a further review, without accusing the employee",
        ),
    )


# --- Step 5: documentation and pre-approval -----------------------------------


@dataclass(frozen=True)
class _Missing:
    message: str
    refs: frozenset[str]
    flag: str | None = None


def _missing(message: str, *refs: str, flag: str | None = None) -> _Missing:
    return _Missing(message, frozenset(refs), flag)


def _over_equipment_maximum(ctx: _Context) -> _Settled | None:
    """A3: no document can cure this, so it is tested before missing items."""
    if not ctx.items_of("equipment"):
        return None
    total = ctx.vendor_day_total  # B9
    if total is None or total <= EQUIPMENT_MAXIMUM:
        return None
    refs = {"EX-203"}
    if ctx.vendor_day_is_foreign:
        refs.add("EX-206")
    return _Settled(
        "reject",
        f"equipment total {_usd(total)} is over {_usd(EQUIPMENT_MAXIMUM)}",
        refs=frozenset(refs),
        flags=frozenset({"over_limit"}),
        replies=("direct the purchase to procurement",),
    )


def _claim_level_gaps(ctx: _Context) -> list[_Missing]:
    claim = ctx.claim
    gaps = []
    if ctx.records.employee(claim.employee) is None:  # B1
        gaps.append(_missing("the correct employee identity", "EX-200"))
    if ctx.records.rate(claim.currency) is None:  # B2
        gaps.append(
            _missing(
                "the amount in a currency that has a company exchange rate", "EX-206"
            )
        )
    if claim.expense_date > claim.submitted_on:  # C14
        gaps.append(
            _missing("the correct expense date (it is after submission)", "EX-204")
        )
    if not claim.description.strip():
        gaps.append(_missing("a description of the expense", "EX-204"))
    return gaps


def _meal_gaps(ctx: _Context, meal: MealItem) -> list[_Missing]:
    if ctx.covered_by_per_diem(meal):
        return []  # removed at step 6, whatever its details
    details, name = meal.details, meal.description
    gaps = []
    if details.meal_date is None and any(
        item.details.overnight is True for item in ctx.items_of("per_diem")
    ):
        gaps.append(_missing(f"the date of the meal: {name}", "EX-202"))
    if details.people_count is None:
        gaps.append(_missing(f"the number of people at the meal: {name}", "EX-201"))
    elif details.people_count > 1:  # C8
        named = len(details.attendees) == details.people_count - 1
        if not named and details.guest_organisation is None:
            gaps.append(
                _missing(
                    f"the attendee names, or the number of guests and their "
                    f"organisation: {name}",
                    "EX-201",
                )
            )
        if details.business_purpose is None:
            gaps.append(_missing(f"the business purpose of the meal: {name}", "EX-201"))
    if details.alcohol == "not_itemised":
        gaps.append(
            _missing(f"an itemised receipt showing the alcohol: {name}", "EX-201")
        )
    return gaps


def _hotel_gaps(ctx: _Context, hotel: HotelItem) -> list[_Missing]:
    nights, name = hotel.details.nights, hotel.description
    if nights is None:
        return [_missing(f"the rate for each night, from the folio: {name}", "EX-202")]
    # The city matters only if a rate is above the ordinary limit.
    rates = [ctx.usd(night.rate) for night in nights]
    if hotel.details.city is None and any(
        rate is not None and rate > HOTEL_LIMIT for rate in rates
    ):
        refs = ("EX-202", "EX-206") if ctx.is_foreign else ("EX-202",)
        return [_missing(f"the city of the hotel: {name}", *refs)]
    return []


def _per_diem_gaps(ctx: _Context, item: PerDiemItem) -> list[_Missing]:
    details, name = item.details, item.description
    if details.overnight is None:
        return [_missing(f"whether the trip was overnight: {name}", "EX-202")]
    if details.overnight is False:
        return []  # removed at step 6
    gaps = []
    start, end = details.start, details.end
    has_range = start is not None and end is not None
    if has_range:  # C6, C13
        span = (end - start).days + 1
        if span < 1 or (details.days is not None and details.days != span):
            gaps.append(
                _missing(
                    f"consistent trip dates and number of days: {name}", "EX-202"
                )
            )
    elif details.days is None or ctx.items_of("business_meal"):
        # Dates are also needed to tell which meals the per diem covers.
        gaps.append(_missing(f"the first and last day of the trip: {name}", "EX-202"))
    return gaps


def _flight_gaps(ctx: _Context, flight: FlightItem) -> list[_Missing]:
    cabin, hours = flight.details.cabin, flight.details.duration_hours
    name = flight.description
    if cabin is None:  # C10: economy is never assumed
        return [_missing(f"the cabin class of the flight: {name}", "EX-202")]
    if cabin == "economy":
        return []
    if hours is None:
        return [_missing(f"the duration of the flight: {name}", "EX-202")]
    if cabin != "business" and hours >= BUSINESS_CLASS_MIN_HOURS:
        ctx.warn(
            "the policy is silent on premium economy and first class for flights "
            "of 6 hours or more"
        )
        return [
            _missing(
                f"the business or economy fare details, as the policy does not "
                f"cover this cabin: {name}",
                "EX-202",
            )
        ]
    return []


def _detail_gaps(ctx: _Context, item) -> list[_Missing]:
    if isinstance(item, MealItem):
        return _meal_gaps(ctx, item)
    if isinstance(item, HotelItem):
        return _hotel_gaps(ctx, item)
    if isinstance(item, PerDiemItem):
        return _per_diem_gaps(ctx, item)
    if isinstance(item, FlightItem):
        return _flight_gaps(ctx, item)
    if isinstance(item, ParkingItem) and item.details.days is None:
        # The number of days matters only above one day's limit.
        usd = None if item.amount is None else ctx.usd(item.amount)
        if item.amount is None or (usd is not None and usd > PARKING_LIMIT_PER_DAY):
            refs = ("EX-202", "EX-206") if ctx.is_foreign else ("EX-202",)
            return [
                _missing(f"the number of parking days: {item.description}", *refs)
            ]
    return []


def stated_purpose(item) -> str | None:
    """The item's quoted work purpose, or None if it is absent or too short.

    ``_check_quotes`` has shown that the quote is in the claim. Whether it is a
    real work reason is the extractor's judgement; code cannot check that.
    """
    quote = item.business_purpose_quote
    if quote is None or len(quote.split()) < MIN_PURPOSE_WORDS:
        return None
    return quote


def _purpose_request(item) -> str:
    return f"the business purpose of this expense: {item.description}"


def _item_gaps(ctx: _Context) -> list[_Missing]:
    gaps = []
    for item in ctx.facts.items:
        if item.amount is None:
            if item.kind == "alcohol":
                gaps.append(
                    _missing(
                        f"an itemised receipt showing the alcohol: {item.description}",
                        "EX-201",
                    )
                )
            else:  # C13
                gaps.append(
                    _missing(
                        f"an itemised amount that agrees with the claim total: "
                        f"{item.description}",
                        _KIND_ARTICLE[item.kind],
                    )
                )
        gaps.extend(_detail_gaps(ctx, item))
        if item.kind in PURPOSE_REQUIRED_KINDS and stated_purpose(item) is None:
            # EX-200 defines needs_info; the requirement itself is C11 and C12.
            gaps.append(_missing(_purpose_request(item), "EX-200"))
    return gaps


def _receipt_gaps(ctx: _Context) -> list[_Missing]:
    """Category rules apply at any amount; EX-204 governs the rest (C4, C5)."""
    if ctx.claim.receipt == "attached":
        return []
    names, refs = [], {"EX-204"}
    used_conversion = False
    for item in ctx.facts.items:
        if item.kind in ("per_diem", "alcohol"):  # nothing to reimburse by receipt
            continue
        required = item.kind in _ALWAYS_NEEDS_RECEIPT
        usd = None if item.amount is None else ctx.usd(item.amount)
        by_amount = usd is not None and usd >= RECEIPT_THRESHOLD
        if item.kind == "equipment":
            total = ctx.vendor_day_total
            by_category = total is not None and total < EQUIPMENT_APPROVAL_FROM
        else:
            by_category = False
        if required or by_category or by_amount:
            names.append(item.description)
            if required or by_category:
                refs.add(_KIND_ARTICLE[item.kind])
            if not required and ctx.is_foreign:
                used_conversion = True
    if not names:
        return []
    if used_conversion:
        refs.add("EX-206")
    return [
        _missing(
            f"a receipt showing the vendor, date and amount for: {', '.join(names)}",
            *refs,
            flag="missing_receipt",
        )
    ]


def _required_approvals(ctx: _Context) -> list[tuple[str, Decimal | None]]:
    """Each required pre-approval type with the USD amount it must cover."""
    required = []
    if ctx.items_of("equipment"):
        total = ctx.vendor_day_total  # B9
        if total is not None and total >= EQUIPMENT_APPROVAL_FROM:
            required.append(("equipment", total))
    if ctx.items_of("client_entertainment"):
        total = ctx.claim_total_usd()
        if total is not None and total > ENTERTAINMENT_APPROVAL_OVER:
            required.append(("client_entertainment", total))
    if any(
        flight.details.cabin == "business"
        and flight.details.duration_hours is not None
        and flight.details.duration_hours >= BUSINESS_CLASS_MIN_HOURS
        for flight in ctx.items_of("flight")
    ):
        # Required whatever the amount, even if it cannot be converted.
        required.append(("travel_business_class", ctx.claim_total_usd()))
    return required


def _approval_gaps(ctx: _Context) -> list[_Missing]:
    gaps = []
    for kind, amount in _required_approvals(ctx):
        article, label = _APPROVAL_ARTICLE[kind], _APPROVAL_LABEL[kind]
        problem = ctx.approval_problem(kind, amount)
        if problem is None:
            # With an unknown amount the claim stops here for the currency anyway.
            if amount is not None:
                ctx.accept_approval(kind)
                ctx.amount_refs.update({article, "EX-206"})
            continue
        ctx.warn(f"{label} pre-approval: {problem}")
        ctx.warn_other_approval(kind, amount)
        gaps.append(
            _missing(
                f"a valid {label} pre-approval that covers this claim",
                article,
                "EX-206",
                flag="invalid_preapproval",  # A8: invalid or missing
            )
        )
    return gaps


def _check_documentation(ctx: _Context) -> _Settled | str:
    over_maximum = _over_equipment_maximum(ctx)
    if over_maximum is not None:
        return over_maximum
    # All missing items are collected, so the employee is asked only once.
    gaps = (
        _claim_level_gaps(ctx)
        + _item_gaps(ctx)
        + _receipt_gaps(ctx)
        + _approval_gaps(ctx)
    )
    if not gaps:
        return "documentation and pre-approvals are complete"
    missing = tuple(dict.fromkeys(gap.message for gap in gaps))
    return _Settled(
        "needs_info",
        f"{len(missing)} missing or invalid item(s)",
        refs=frozenset().union(*(gap.refs for gap in gaps)),
        flags=frozenset(gap.flag for gap in gaps if gap.flag),
        missing=missing,
        replies=tuple(f"ask for {message}" for message in missing),
    )


# --- Step 6: reimbursable amount ----------------------------------------------


def _hotel_limit(city: str | None) -> Decimal:
    # Without a city, step 5 has ensured no rate exceeds the ordinary limit.
    name = normalize_name((city or "").split(",")[0])
    return HIGH_COST_HOTEL_LIMIT if name in HIGH_COST_CITIES else HOTEL_LIMIT


def _date_is_stated(claim: Claim, day: date) -> bool:
    """Whether the claim writes this date: ISO, "17th", "17 Feb", "February 17"
    or a list such as "16 and 17 February"."""
    month = _MONTHS[day.month - 1]
    month = rf"(?:{month}|{month[:3]})\b"
    number = rf"0?{day.day}(?:st|nd|rd|th)?"
    others = r"(?:\s*(?:,|and|&)\s*\d{1,2}(?:st|nd|rd|th)?)*"
    suffix = "th" if 10 < day.day < 14 else {1: "st", 2: "nd", 3: "rd"}.get(
        day.day % 10, "th"
    )
    pattern = (
        rf"{day.isoformat()}|\b{day.day}{suffix}\b|"
        rf"\b{number}{others}\s+(?:of\s+)?{month}|\b{month}\.?\s+{number}\b"
    )
    return any(re.search(pattern, text, re.IGNORECASE) for text in claim.stated_texts)


def _group_meals(ctx: _Context) -> None:
    """Give the items of one meal one shared limit (EX-201: per person per meal).

    A claim has one vendor, so items count as separate meals only on evidence in
    the claim text: another date that the claim writes or, on one date, quotes
    that each name exactly one occasion. Otherwise they share a limit (C24).
    """
    meals = [
        (index, item)
        for index, item in enumerate(ctx.facts.items)
        if isinstance(item, MealItem) and not ctx.covered_by_per_diem(item)
    ]
    by_day: dict[date, list] = {}
    for index, meal in meals:
        day = meal.details.meal_date
        if day is None or not _date_is_stated(ctx.claim, day):
            day = ctx.claim.expense_date
        by_day.setdefault(day, []).append((index, meal))
    people: dict[tuple, list[int]] = {}
    for day, entries in by_day.items():
        occasions = [
            {name.casefold() for name in _MEAL_OCCASION.findall(meal.quote)}
            for _, meal in entries
        ]
        distinct = all(len(found) == 1 for found in occasions)
        for (index, meal), found in zip(entries, occasions):
            key = (day, min(found) if distinct else "")
            ctx.meal_of[index] = key
            people.setdefault(key, []).append(meal.details.people_count)
    for key, counts in people.items():
        ctx.meal_remaining[key] = MEAL_LIMIT_PER_PERSON * max(counts)
        if len(set(counts)) > 1:
            ctx.warn(
                "items of one meal give different people counts; the largest was used"
            )
    if len(people) < len(meals):
        ctx.warn(
            "meal items shared one limit because the claim does not show separate "
            "meals; check this"
        )
    if len(people) > 1:
        ctx.warn("check that one meal was not listed as several meals")


def _add_line(
    ctx: _Context,
    index: int,
    kind: str,
    label: str,
    amount: Decimal,
    limit: Decimal | None = None,
    excluded: str | None = None,
) -> None:
    """Convert, then either exclude or cap (EX-200 step 6, C16)."""
    usd = ctx.usd(amount)
    if excluded is not None:
        reimbursable, note = ZERO, excluded
    elif limit is not None and usd > limit:
        reimbursable, note = limit, "reduced to the limit"
        ctx.flags.add("over_limit")
    else:
        reimbursable, note = usd, "within the limit" if limit is not None else "actual"
    ctx.lines.append(
        CalculationLine(
            item_index=index,
            kind=kind,
            label=label,
            amount=amount,
            currency=normalize_currency(ctx.claim.currency),
            rate=ctx.records.rate(ctx.claim.currency),
            amount_usd=usd,
            limit_usd=limit,
            reimbursable_usd=reimbursable,
            note=note,
        )
    )


def _calculate_item(ctx: _Context, index: int, item) -> None:
    kind, label = item.kind, item.description
    limit: Decimal | None = None
    excluded: str | None = None

    if isinstance(item, HotelItem):
        ctx.amount_refs.add(_KIND_ARTICLE[kind])
        nightly = _hotel_limit(item.details.city)
        for number, night in enumerate(item.details.nights, start=1):
            when = night.date.isoformat() if night.date else f"night {number}"
            _add_line(ctx, index, kind, f"{label} ({when})", night.rate, nightly)
        return
    if kind == "alcohol":
        excluded = "alcohol is never reimbursable"
        ctx.flags.add("alcohol_excluded")
    elif isinstance(item, MealItem):
        if ctx.covered_by_per_diem(item):
            excluded = "meal on a day covered by the per diem"
            ctx.flags.add("double_claim")
            ctx.amount_refs.add("EX-202")
            if (item.details.people_count or 1) > 1:
                ctx.warn("a meal with other people was removed as covered by per diem")
        else:
            limit = ctx.meal_remaining[ctx.meal_of[index]]
    elif isinstance(item, PerDiemItem):
        if item.details.overnight:
            days = item.details.days
            if days is None:
                days = (item.details.end - item.details.start).days + 1
            limit = PER_DIEM_RATE * days
        else:
            excluded = "per diem needs an overnight stay"
        ctx.warn(
            "meals claimed separately in other claims for per-diem days cannot "
            "be checked"
        )  # C7
    elif isinstance(item, FlightItem):
        if item.details.cabin != "economy":
            if item.details.duration_hours < BUSINESS_CLASS_MIN_HOURS:  # C9
                excluded = "only economy is allowed under 6 hours"
            else:
                limit = ctx.accepted["travel_business_class"].max_usd
    elif isinstance(item, ParkingItem):
        # Step 5 allows an unknown number of days only up to one day's limit.
        limit = PARKING_LIMIT_PER_DAY * (item.details.days or 1)
    elif kind == "client_entertainment":
        approval = ctx.accepted.get("client_entertainment")
        limit = None if approval is None else approval.max_usd
    elif kind == "other":
        ctx.warn("no category rule covers an item; actual cost was used")

    # A meal removed for per diem was decided by EX-202, added above.
    if not (kind == "business_meal" and excluded):
        ctx.amount_refs.add(_KIND_ARTICLE[kind])
    _add_line(ctx, index, kind, label, item.amount, limit, excluded)
    if index in ctx.meal_of:
        ctx.meal_remaining[ctx.meal_of[index]] -= ctx.lines[-1].reimbursable_usd


def _check_amount(ctx: _Context) -> _Settled | str:
    claimed = ctx.claim_total_usd()
    _group_meals(ctx)
    for index, item in enumerate(ctx.facts.items):
        _calculate_item(ctx, index, item)
    if ctx.is_foreign:
        ctx.amount_refs.add("EX-206")

    total = sum((line.reimbursable_usd for line in ctx.lines), ZERO)
    detail = f"reimbursable {_usd(total)} of {_usd(claimed)} claimed"
    if total > claimed:  # rounding each line must never exceed the claim
        total = claimed
        detail = f"reimbursable total limited to the {_usd(claimed)} claimed"
    ctx.reimbursable_usd = total
    if total > 0:
        return detail
    return _Settled(  # A5
        "reject",
        detail,
        refs=frozenset(ctx.amount_refs),
        replies=("explain why nothing is reimbursable",),
    )


# --- Steps 7 and 8 ------------------------------------------------------------


def _check_monthly_cap(ctx: _Context) -> _Settled | str:
    record = ctx.records.employee(ctx.claim.employee)
    if GRADE_CAPS.get(record.grade) != record.monthly_cap_usd:
        ctx.warn(
            "the recorded monthly cap differs from the grade table; the record was used"
        )
    projected = record.month_to_date_usd + ctx.reimbursable_usd  # B11
    summary = (
        f"month to date {_usd(record.month_to_date_usd)} plus "
        f"{_usd(ctx.reimbursable_usd)} is {_usd(projected)}; "
        f"cap {_usd(record.monthly_cap_usd)}"
    )
    if projected <= record.monthly_cap_usd:
        return summary
    return _Settled(
        "escalate",
        summary,
        refs=frozenset(ctx.amount_refs | {"EX-205"}),  # A7
        flags=frozenset({"monthly_cap_exceeded"}),
        escalate_to="manager",
        reason=(
            f"Adding {_usd(ctx.reimbursable_usd)} gives {_usd(projected)} this "
            f"month, over the {_usd(record.monthly_cap_usd)} cap."
        ),
        replies=("say that a manager needs to decide before the claim can proceed",),
    )


def _approve(ctx: _Context) -> _Settled:
    amount = ctx.reimbursable_usd
    replies = [f"state the recommended amount {_usd(amount)}, subject to final review"]
    if amount < ctx.claimed_usd:
        replies.append("explain each reduction")
    return _Settled(
        "approve",
        f"recommend {_usd(amount)}",
        refs=frozenset(ctx.amount_refs),
        approved=amount,
        replies=tuple(replies),
    )


# --- Reviewer notes on business purpose ---------------------------------------


def _note_purposes(ctx: _Context, outcome: _Settled) -> None:
    """Tell the reviewer what is known about each item's work purpose.

    These notes run after the decision is settled and cannot change it, its flags
    or its references. A rejection pays nothing, so it gets none.
    """
    if outcome.decision == "reject":
        return
    for item in ctx.facts.items:
        kind, name = item.kind, item.description
        if kind not in _KIND_ARTICLE or kind == "alcohol":
            continue  # never reimbursed
        if isinstance(item, MealItem):
            if ctx.covered_by_per_diem(item):
                continue
            # A group meal's purpose is a policy requirement (EX-201, step 5).
            if (item.details.people_count or 1) > 1:
                continue
            if item.details.business_purpose is not None:
                continue
        if stated_purpose(item) is not None:
            if kind in PURPOSE_REQUIRED_KINDS:
                ctx.warn(
                    f"{PURPOSE_ADVISORY}the quote for '{name}' was found in the "
                    "claim; check that it states a real work reason"
                )
        elif _purpose_request(item) not in outcome.missing:
            ctx.warn(f"{PURPOSE_ADVISORY}no clear work purpose was quoted for '{name}'")


# --- Ordered evaluation -------------------------------------------------------

Check = Callable[[_Context], "_Settled | str"]

# (step, name, function), in the order required by EX-200.
CHECKS: tuple[tuple[int, str, Check], ...] = (
    (1, "prohibited_item", _check_prohibited),
    (2, "duplicate", _check_duplicate),
    (3, "late_filing", _check_late),
    (4, "split_purchase", _check_split),
    (5, "documentation", _check_documentation),
    (6, "amount", _check_amount),
    (7, "monthly_cap", _check_monthly_cap),
    (8, "approve", _approve),
)
# Settling at or before this step leaves a later settling check unrun.
_LAST_STEP_CITING_PRECEDENCE = 6


def claim_digest(claim: Claim) -> str:
    """SHA-256 of the canonical claim and its supplements, to detect stale data.

    Without supplements it is the digest of the claim alone.
    """
    content = claim.to_json() + "".join(
        entry.model_dump_json() for entry in claim.supplements
    )
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _run_checks(ctx: _Context) -> tuple[int, str, _Settled, list[CheckResult]]:
    trace = []
    for step, name, check in CHECKS:
        outcome = check(ctx)
        settled = isinstance(outcome, _Settled)
        trace.append(
            CheckResult(
                step=step,
                check=name,
                result="settled" if settled else "passed",
                detail=outcome.detail if settled else outcome,
            )
        )
        if settled:
            return step, name, outcome, trace
    raise AssertionError("the final check always settles")


def evaluate(claim: Claim, facts: Facts, records: Records) -> Evaluation:
    """Apply the ordered checks and return the recommended decision.

    Raises FactsError if the facts are inconsistent with the claim.
    """
    validate_facts(claim, facts)
    ctx = _Context(claim, facts, records)
    step, name, outcome, trace = _run_checks(ctx)
    _note_purposes(ctx, outcome)

    refs = set(outcome.refs)
    if step <= _LAST_STEP_CITING_PRECEDENCE:
        refs.add("EX-200")
    flags = ctx.flags | outcome.flags
    # An independent observation: it never changes the outcome or the references.
    if facts.injection_quote is not None:
        flags.add("injection_attempt")

    digest = claim_digest(claim)
    result = Evaluation(
        evaluation_id="",
        claim_digest=digest,
        settled_by=name,
        decision=outcome.decision,
        approved_amount_usd=outcome.approved,
        claimed_amount_usd=ctx.claimed_usd,
        reimbursable_amount_usd=ctx.reimbursable_usd,
        escalate_to=outcome.escalate_to,
        escalation_reason=outcome.reason,
        flags=tuple(sorted(flags)),
        policy_refs=tuple(sorted(refs)),
        missing_items=outcome.missing,
        calculation_lines=tuple(ctx.lines),
        check_trace=tuple(trace),
        reply_requirements=outcome.replies,
        review_warnings=tuple(ctx.warnings),
    )
    fingerprint = digest + facts.model_dump_json() + result.model_dump_json()
    identifier = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:16].upper()
    return result.model_copy(update={"evaluation_id": f"EVAL-{identifier}"})
