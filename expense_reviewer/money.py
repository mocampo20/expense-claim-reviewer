"""Exact monetary amounts. Binary floats are never accepted."""

import re
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")

# Technical bound, not a policy limit: it keeps every amount well inside the
# default Decimal precision and stops inputs such as 1e999999.
MAX_INTEGER_DIGITS = 12

_PLAIN_NUMBER = re.compile(r"-?[0-9]+(\.[0-9]+)?")


def validate_amount(value: object) -> Decimal:
    """Return ``value`` as a positive Decimal with exactly two decimals.

    Accepts Decimal and int. Raises ValueError for anything else, including
    floats (already inexact) and strings (the claim format uses JSON numbers).
    """
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise ValueError("must be a number")
    # Compare before converting: Decimal(int) is slow for an enormous int.
    if isinstance(value, int) and abs(value) >= 10**MAX_INTEGER_DIGITS:
        raise ValueError("is too large" if value > 0 else "must be greater than zero")

    amount = Decimal(value)
    if not amount.is_finite():
        raise ValueError("must be a finite number")
    if amount <= 0:
        raise ValueError("must be greater than zero")
    if amount.as_tuple().exponent < -2:
        raise ValueError("must have at most two decimal places")
    if amount.adjusted() >= MAX_INTEGER_DIGITS:
        raise ValueError("is too large")
    return amount.quantize(CENT)


def parse_amount_text(text: str) -> Decimal:
    """Parse an amount typed by a person, such as ``198`` or ``198.50``."""
    cleaned = text.strip()
    if not _PLAIN_NUMBER.fullmatch(cleaned):
        raise ValueError("must be a plain number such as 198.50 (no commas or symbols)")
    return validate_amount(Decimal(cleaned))


def format_amount(amount: Decimal) -> str:
    """Render an amount without exponent notation, e.g. ``198.00``."""
    return format(amount, "f")


def validate_non_negative(value: object) -> Decimal:
    """Like ``validate_amount``, but zero is allowed (for example no spend yet)."""
    # ``type`` excludes bool; a signaling NaN cannot be compared with zero.
    is_zero = (type(value) is int and value == 0) or (
        isinstance(value, Decimal) and value.is_zero()
    )
    if is_zero:
        return Decimal("0.00")
    return validate_amount(value)


def parse_decimal_text(value: object) -> Decimal:
    """Parse a non-negative decimal string with at most two decimals.

    Used for extracted facts. A Decimal is also accepted; floats and ints are not.
    """
    if isinstance(value, str) and _PLAIN_NUMBER.fullmatch(value):
        value = Decimal(value)
    if not isinstance(value, Decimal):
        raise ValueError('must be a decimal string such as "198.50"')
    return validate_non_negative(value)


def round_cents(amount: Decimal) -> Decimal:
    """Round to the nearest cent, with halves away from zero."""
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def convert_to_usd(amount: Decimal, rate: Decimal) -> Decimal:
    """Multiply exactly, then round once to cents."""
    return round_cents(amount * rate)
