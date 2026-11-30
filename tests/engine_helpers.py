"""Invented records and claims for engine tests, independent of ``data/``."""

import unittest
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from expense_reviewer import engine
from expense_reviewer.models import Claim, normalize_name
from expense_reviewer.records import EmployeeRecord, PastClaim, Records
from tests.helpers import claim_data
from tests.sample_facts import facts, item

PERSON = "Nadia Brook"
EXPENSE_DATE = "2026-02-26"
RATES = {"USD": "1.0", "EUR": "1.10", "GBP": "1.30", "INR": "0.012"}
QUOTE = "Expense"
# A work purpose that the default description states.
PURPOSE = "for client work"
ALL_CHECKS = tuple(name for _, name, _ in engine.CHECKS)


def approval(reference="PA-7001", kind="equipment", maximum="1000"):
    return {"id": reference, "type": kind, "max_usd": Decimal(maximum)}


def make_records(
    *approvals, past=(), cap="4000", spent="0", grade="L3", name=PERSON
):
    employee = EmployeeRecord.model_validate(
        {
            "employee_id": "E-900",
            "grade": grade,
            "monthly_cap_usd": Decimal(cap),
            "month_to_date_usd": Decimal(spent),
            "preapprovals": list(approvals),
        }
    )
    return Records(
        employees={normalize_name(name): employee},
        past_claims=tuple(past),
        fx_rates={code: Decimal(rate) for code, rate in RATES.items()},
    )


def past_claim(amount, reference="P-1", **changes):
    data = {
        "id": reference,
        "employee": PERSON,
        "expense_date": EXPENSE_DATE,
        "vendor": "Test Vendor",
        "amount": Decimal(amount),
        "currency": "USD",
        "category": "equipment",
        "status": "approved",
    }
    data.update(changes)
    return PastClaim.model_validate(data)


def make_claim(amount, **changes):
    values = {
        "employee": PERSON,
        "expense_date": EXPENSE_DATE,
        "amount": Decimal(amount),
        "description": f"{QUOTE} {PURPOSE}",
    }
    values.update(changes)
    return Claim.model_validate(claim_data(**values))


def days_before_submission(days):
    """An expense date this many days before the default submission date."""
    return (date(2026, 3, 2) - timedelta(days=days)).isoformat()


def thing(kind, amount, description="Item", **details):
    return item(kind, description, amount, QUOTE, **details)


def justified(amount, description="Item", kind="other"):
    """An item with a quoted work purpose, for tests about some other rule."""
    return {**thing(kind, amount, description), "business_purpose_quote": PURPOSE}


def meal(amount, people=1, **details):
    values = {"people_count": people}
    if people and people > 1:
        values.update(guest_organisation="Acme", business_purpose="Planning")
    values.update(details)
    return thing("business_meal", amount, "Meal", **values)


def hotel(*rates, city="Leeds", amount=None):
    total = sum(map(Decimal, rates), Decimal(0))
    return thing(
        "hotel", amount or str(total), "Hotel",
        city=city, nights=[{"rate": rate} for rate in rates],
    )


def per_diem(amount, days=3, start="2026-02-24", end="2026-02-26", overnight=True):
    return thing(
        "per_diem", amount, "Per diem",
        days=days, start=start, end=end, overnight=overnight,
    )


def flight(amount, cabin, hours):
    return thing("flight", amount, "Flight", cabin=cabin, duration_hours=hours)


class EngineTestCase(unittest.TestCase):
    def run_claim(self, *items, amount=None, records=None, extra=None, **claim):
        """Evaluate invented items. The claim amount defaults to their sum."""
        if amount is None:
            amount = sum((Decimal(i["amount"]) for i in items), Decimal(0))
        return engine.evaluate(
            make_claim(amount, **claim),
            engine.parse_facts(facts(*items, **(extra or {}))),
            records or make_records(),
        )

    def assert_outcome(self, result, decision, amount="0", target="none", flags=""):
        self.assertEqual(
            (result.decision, result.approved_amount_usd, result.escalate_to,
             result.flags),
            (decision, Decimal(amount), target, tuple(sorted(flags.split()))),
            result.check_trace,
        )

    def assert_refs(self, result, numbers):
        self.assertEqual(
            result.policy_refs, tuple(f"EX-{n}" for n in numbers.split())
        )

    def spy_on_checks(self):
        """Record the name of every check that actually executes."""
        executed = []

        def wrap(name, function):
            def spy(ctx):
                executed.append(name)
                return function(ctx)

            return spy

        spies = tuple(
            (step, name, wrap(name, function))
            for step, name, function in engine.CHECKS
        )
        patcher = mock.patch.object(engine, "CHECKS", spies)
        patcher.start()
        self.addCleanup(patcher.stop)
        return executed
