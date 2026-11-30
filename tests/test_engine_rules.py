"""Unseen claims for each rule, with values at and around every boundary."""

import random
import unittest
from decimal import Decimal

from expense_reviewer.engine import FactsError, parse_facts
from expense_reviewer.models import PROHIBITED_KINDS, Evaluation
from tests.engine_helpers import (
    EngineTestCase,
    approval,
    days_before_submission,
    flight,
    hotel,
    justified,
    make_records,
    meal,
    past_claim,
    per_diem,
    thing,
)
from tests.sample_facts import facts


class ProhibitedTests(EngineTestCase):
    def test_every_prohibited_kind_rejects_whatever_the_category(self):
        for kind in PROHIBITED_KINDS:
            with self.subTest(kind=kind):
                result = self.run_claim(thing(kind, "10.00"), category="travel")
                self.assert_outcome(result, "reject", flags="prohibited_item")
                self.assert_refs(result, "200 205")

    def test_one_prohibited_item_rejects_a_mixed_claim(self):
        result = self.run_claim(
            meal("60.00"), thing("alcohol", "20.00"),
            thing("groceries_household", "5.00", "Detergent"),
        )
        # Alcohol removal belongs to step 6, which does not run.
        self.assert_outcome(result, "reject", flags="prohibited_item")
        self.assertIn("Detergent", result.reply_requirements[0])

    def test_unitemised_prohibited_part_still_rejects(self):
        result = self.run_claim(
            thing("other", "50.00"),
            {**thing("gift_card_cash", "1.00"), "amount": None},
            amount="80.00",
        )
        self.assert_outcome(result, "reject", flags="prohibited_item")

    def test_software_cites_its_own_article_and_points_to_it(self):
        software = self.run_claim(thing("other", "5.00"), thing("software", "9.00"))
        self.assert_outcome(software, "reject", flags="prohibited_item")
        self.assert_refs(software, "200 203")
        self.assertIn("IT", software.reply_requirements[-1])
        both = self.run_claim(thing("software", "9.00"), thing("fine_penalty", "9.00"))
        self.assert_refs(both, "200 203 205")


class DuplicateTests(EngineTestCase):
    def outcome(self, **past):
        amount = past.pop("amount", Decimal("40.00"))
        records = make_records(past=[past_claim(amount, **past)])
        return self.run_claim(justified("40.00"), records=records).decision

    def test_matching_ignores_case_spacing_and_status(self):
        self.assertEqual(
            self.outcome(
                vendor="  test   VENDOR ", employee="nadia brook",
                currency="usd", status="rejected",
            ),
            "reject",
        )

    def test_any_different_key_is_not_a_duplicate(self):
        for change in (
            {"employee": "Someone Else"},
            {"vendor": "Other Vendor"},
            {"expense_date": "2026-02-25"},
            {"amount": Decimal("40.01")},
            {"currency": "EUR"},
        ):
            with self.subTest(change=change):
                self.assertEqual(self.outcome(**change), "approve")

    def test_near_vendor_is_only_a_warning(self):
        records = make_records(past=[past_claim("40.00", vendor="Test Vendor Ltd")])
        result = self.run_claim(justified("40.00"), records=records)
        self.assertEqual(result.decision, "approve")
        self.assertIn("possible duplicate", " ".join(result.review_warnings))


class DeadlineTests(EngineTestCase):
    def test_sixty_days_is_on_time_and_sixty_one_is_late(self):
        for days, decision in ((59, "approve"), (60, "approve"), (61, "escalate")):
            with self.subTest(days=days):
                result = self.run_claim(
                    justified("10.00"),
                    expense_date=days_before_submission(days),
                )
                self.assertEqual(result.decision, decision)

    def test_lateness_uses_utc_calendar_dates(self):
        # 00:30 at +02:00 is still the previous day in UTC: 60 days.
        result = self.run_claim(
            justified("10.00"),
            expense_date=days_before_submission(60),
            submitted_at="2026-03-03T00:30:00+02:00",
        )
        self.assertEqual(result.decision, "approve")

    def test_future_expense_date_needs_information(self):
        result = self.run_claim(justified("10.00"), expense_date="2026-03-03")
        self.assert_outcome(result, "needs_info")


class SplitTests(EngineTestCase):
    def split(self, current, *earlier, approvals=(), **claim):
        records = make_records(
            *approvals,
            past=[past_claim(a, f"P-{n}") for n, a in enumerate(earlier)],
        )
        return self.run_claim(
            thing("equipment", current), records=records, **claim
        )

    def test_total_must_be_over_the_threshold(self):
        self.assertEqual(self.split("75.00", "74.99").decision, "approve")
        # Exactly 150 is not a split, but still needs an equipment approval.
        exact = self.split("74.00", "76.00")
        self.assert_outcome(exact, "needs_info", flags="invalid_preapproval")
        self.assert_outcome(
            self.split("75.00", "75.01"), "escalate",
            target="compliance", flags="split_purchase",
        )

    def test_every_part_must_be_under_the_threshold(self):
        self.assertEqual(self.split("149.99", "0.02").settled_by, "split_purchase")
        for current, earlier in (("150.00", "20.00"), ("20.00", "150.00")):
            with self.subTest(current=current):
                result = self.split(current, earlier)
                self.assert_outcome(result, "needs_info", flags="invalid_preapproval")

    def test_covering_approval_prevents_escalation(self):
        covered = self.split(
            "100.00", "101.00",
            approvals=[approval(maximum="201")], pre_approval="PA-7001",
        )
        self.assert_outcome(covered, "approve", "100.00")
        self.assert_refs(covered, "203 206")
        too_small = self.split(
            "100.00", "101.00",
            approvals=[approval(maximum="200.99")], pre_approval="PA-7001",
        )
        self.assertEqual(too_small.escalate_to, "compliance")

    def test_uncited_covering_approval_is_not_applied(self):
        result = self.split("100.00", "101.00", approvals=[approval()])
        self.assertEqual(result.escalate_to, "compliance")

    def test_history_category_and_currency(self):
        records = make_records(
            past=[past_claim("101.00", category="travel", currency="EUR")]
        )
        result = self.run_claim(thing("equipment", "100.00"), records=records)
        self.assertEqual(result.escalate_to, "compliance")
        self.assert_refs(result, "200 203 205 206")

    def test_non_equipment_is_never_a_split(self):
        records = make_records(past=[past_claim("140.00")])
        result = self.run_claim(justified("140.00", "Supplies"),
                                records=records, vendor="Another Shop")
        self.assertEqual(result.decision, "approve")


class EquipmentTests(EngineTestCase):
    def test_thresholds_without_an_approval(self):
        for amount, decision in (
            ("149.99", "approve"), ("150.00", "needs_info"),
            ("1000.00", "needs_info"), ("1000.01", "reject"),
        ):
            with self.subTest(amount=amount):
                self.assertEqual(
                    self.run_claim(thing("equipment", amount)).decision, decision
                )

    def test_thresholds_with_a_valid_approval(self):
        records = make_records(approval(maximum="5000"))
        for amount, decision in (("1000.00", "approve"), ("1000.01", "reject")):
            with self.subTest(amount=amount):
                result = self.run_claim(
                    thing("equipment", amount), records=records,
                    pre_approval="PA-7001",
                )
                self.assertEqual(result.decision, decision)

    def test_maximum_uses_the_vendor_day_total(self):
        records = make_records(past=[past_claim("900.00")])
        result = self.run_claim(thing("equipment", "200.00"), records=records)
        self.assert_outcome(result, "reject", flags="over_limit")
        self.assertIn("procurement", result.reply_requirements[0])

    def test_converted_amount_drives_the_threshold(self):
        result = self.run_claim(thing("equipment", "136.37"), currency="EUR")
        self.assert_outcome(result, "needs_info", flags="invalid_preapproval")
        self.assert_refs(result, "200 203 206")


class PreApprovalTests(EngineTestCase):
    def evaluate_equipment(self, *approvals, amount="400.00", **claim):
        return self.run_claim(
            thing("equipment", amount),
            records=make_records(*approvals), **claim,
        )

    def assert_invalid(self, result):
        self.assert_outcome(result, "needs_info", flags="invalid_preapproval")

    def test_each_invalid_reference(self):
        cases = {
            "not on record": ([approval()], "PA-9999"),
            "wrong type": ([approval(kind="client_entertainment")], "PA-7001"),
            "maximum below": ([approval(maximum="399.99")], "PA-7001"),
            "free text": ([approval()], "my manager said yes"),
            "missing": ([approval()], None),
        }
        for name, (approvals, reference) in cases.items():
            with self.subTest(case=name):
                self.assert_invalid(
                    self.evaluate_equipment(*approvals, pre_approval=reference)
                )

    def test_maximum_equal_to_the_claim_is_valid(self):
        result = self.evaluate_equipment(
            approval(maximum="400"), pre_approval=" pa-7001 "
        )
        self.assert_outcome(result, "approve", "400.00")
        self.assert_refs(result, "203 206")

    def test_single_reference_in_the_description_is_used(self):
        result = self.evaluate_equipment(
            approval(), description="Expense, approval PA-7001."
        )
        self.assertEqual(result.decision, "approve")

    def test_several_references_in_the_description_are_not_guessed(self):
        result = self.evaluate_equipment(
            approval(), description="Expense PA-7001 or PA-7002"
        )
        self.assert_invalid(result)

    def test_claim_field_wins_over_the_description(self):
        result = self.evaluate_equipment(
            approval(), pre_approval="PA-9999",
            description="Expense, approval PA-7001",
        )
        self.assert_invalid(result)
        warnings = " ".join(result.review_warnings)
        self.assertIn("different pre-approval", warnings)
        self.assertIn("another approval", warnings)
        self.assertNotIn("PA-7001", " ".join(result.missing_items))

    def test_entertainment_threshold_and_validity(self):
        show = lambda amount, **kw: self.run_claim(
            justified(amount, kind="client_entertainment"), **kw
        )
        self.assert_outcome(show("200.00"), "approve", "200.00")
        self.assert_invalid(show("200.01"))
        valid = show(
            "200.01", pre_approval="PA-7001",
            records=make_records(approval(kind="client_entertainment")),
        )
        self.assert_outcome(valid, "approve", "200.01")
        self.assert_refs(valid, "201 206")

    def test_one_reference_cannot_cover_two_types(self):
        result = self.run_claim(
            thing("equipment", "300.00"),
            justified("300.00", kind="client_entertainment"),
            records=make_records(approval()), pre_approval="PA-7001",
        )
        self.assert_invalid(result)
        self.assertEqual(len(result.missing_items), 1)


class ReceiptTests(EngineTestCase):
    def test_general_threshold(self):
        for amount, decision in (("24.99", "approve"), ("25.00", "needs_info")):
            for entry in (justified(amount), meal(amount)):
                with self.subTest(amount=amount, kind=entry["kind"]):
                    result = self.run_claim(entry, receipt="missing")
                    self.assertEqual(result.decision, decision)

    def test_category_rules_apply_at_any_amount(self):
        entries = (
            thing("ground_transport", "5.00"),
            thing("airport_parking", "5.00", days=1),
            hotel("5.00"),
            thing("equipment", "5.00"),
        )
        for entry in entries:
            with self.subTest(kind=entry["kind"]):
                result = self.run_claim(entry, receipt="missing")
                self.assert_outcome(result, "needs_info", flags="missing_receipt")

    def test_per_diem_never_needs_a_receipt(self):
        result = self.run_claim(per_diem("180.00"), receipt="missing")
        self.assert_outcome(result, "approve", "180.00")

    def test_threshold_applies_to_the_converted_item(self):
        small = self.run_claim(justified("22.72"), receipt="missing",
                               currency="EUR")
        self.assertEqual(small.decision, "approve")  # USD 24.99
        large = self.run_claim(justified("22.73"), receipt="missing",
                               currency="EUR")
        self.assertEqual(large.decision, "needs_info")  # USD 25.00
        self.assert_refs(large, "200 204 206")

    def test_all_missing_items_are_reported_together(self):
        result = self.run_claim(
            meal("300.00", people=3, guest_organisation=None, business_purpose=None,
                 alcohol="not_itemised"),
            thing("client_entertainment", "250.00"),
            receipt="missing",
        )
        self.assert_outcome(
            result, "needs_info", flags="missing_receipt invalid_preapproval"
        )
        self.assertEqual(len(result.missing_items), 6)
        self.assertIn(
            "the business purpose of this expense: Item", result.missing_items
        )
        self.assert_refs(result, "200 201 204 206")


class MealTests(EngineTestCase):
    def test_per_person_limit(self):
        for amount, approved, flags in (
            ("149.99", "149.99", ""), ("150.00", "150.00", ""),
            ("150.01", "150.00", "over_limit"),
        ):
            with self.subTest(amount=amount):
                result = self.run_claim(meal(amount, people=2))
                self.assert_outcome(result, "approve", approved, flags=flags)

    def test_alcohol_is_removed_before_the_limit(self):
        result = self.run_claim(
            meal("70.00", alcohol="itemised"), thing("alcohol", "30.00")
        )
        self.assert_outcome(result, "approve", "70.00", flags="alcohol_excluded")
        self.assert_refs(result, "201")

    def test_unitemised_alcohol_needs_information(self):
        result = self.run_claim(meal("70.00", alcohol="not_itemised"))
        self.assert_outcome(result, "needs_info")

    def test_group_meal_needs_attendees_and_purpose(self):
        cases = {
            "complete names": (
                dict(attendees=["A", "B"], guest_organisation=None), "approve"),
            "organisation": (dict(attendees=[]), "approve"),
            "partial names": (
                dict(attendees=["A"], guest_organisation=None), "needs_info"),
            "no purpose": (dict(business_purpose=None), "needs_info"),
        }
        for name, (details, decision) in cases.items():
            with self.subTest(case=name):
                result = self.run_claim(meal("90.00", people=3, **details))
                self.assertEqual(result.decision, decision)

    def test_unknown_number_of_people(self):
        result = self.run_claim(meal("90.00", people=None))
        self.assert_outcome(result, "needs_info")


class HotelTests(EngineTestCase):
    def test_nightly_limits(self):
        for city, limit in (("Leeds", "220.00"), (" new  YORK ", "320.00"),
                            ("Zurich, Switzerland", "320.00")):
            with self.subTest(city=city):
                at = self.run_claim(hotel(limit, city=city))
                self.assert_outcome(at, "approve", limit)
                above = str(Decimal(limit) + Decimal("0.01"))
                over = self.run_claim(hotel(above, city=city))
                self.assert_outcome(over, "approve", limit, flags="over_limit")

    def test_limit_is_per_night_not_an_average(self):
        result = self.run_claim(hotel("100.00", "340.00"))
        self.assert_outcome(result, "approve", "320.00", flags="over_limit")

    def test_city_is_needed_only_above_the_lower_limit(self):
        self.assertEqual(self.run_claim(hotel("220.00", city=None)).decision,
                         "approve")
        self.assertEqual(self.run_claim(hotel("220.01", city=None)).decision,
                         "needs_info")

    def test_missing_nightly_breakdown(self):
        result = self.run_claim(thing("hotel", "500.00", city="Leeds"))
        self.assert_outcome(result, "needs_info")


class PerDiemAndParkingTests(EngineTestCase):
    def test_per_diem_cap(self):
        self.assert_outcome(self.run_claim(per_diem("180.00")), "approve", "180.00")
        self.assert_outcome(
            self.run_claim(per_diem("180.01")), "approve", "180.00",
            flags="over_limit",
        )

    def test_day_count_must_match_the_dates(self):
        result = self.run_claim(per_diem("240.00", days=4))
        self.assert_outcome(result, "needs_info")

    def test_without_an_overnight_stay_nothing_is_reimbursed(self):
        result = self.run_claim(per_diem("180.00", overnight=False))
        self.assert_outcome(result, "reject")

    def test_covered_meal_is_removed_and_uncovered_meal_is_kept(self):
        covered = self.run_claim(
            per_diem("180.00"), meal("40.00", meal_date="2026-02-26")
        )
        self.assert_outcome(covered, "approve", "180.00", flags="double_claim")
        self.assert_refs(covered, "202")
        outside = self.run_claim(
            per_diem("180.00"), meal("40.00", meal_date="2026-02-23")
        )
        self.assert_outcome(outside, "approve", "220.00")
        self.assert_refs(outside, "201 202")

    def test_meal_date_is_needed_beside_a_per_diem(self):
        result = self.run_claim(per_diem("180.00"), meal("40.00"))
        self.assert_outcome(result, "needs_info")

    def test_parking(self):
        at = self.run_claim(thing("airport_parking", "50.00", days=2))
        self.assert_outcome(at, "approve", "50.00")
        over = self.run_claim(thing("airport_parking", "50.01", days=2))
        self.assert_outcome(over, "approve", "50.00", flags="over_limit")
        self.assertEqual(
            self.run_claim(thing("airport_parking", "25.01", days=None)).decision,
            "needs_info",
        )


class FlightTests(EngineTestCase):
    BUSINESS = approval(kind="travel_business_class", maximum="3000")

    def fly(self, cabin, hours, amount="900.00", **claim):
        return self.run_claim(flight(amount, cabin, hours), **claim)

    def test_economy_needs_no_duration(self):
        self.assert_outcome(self.fly("economy", None), "approve", "900.00")

    def test_six_hours_qualifies_for_business_with_an_approval(self):
        approved = self.fly(
            "business", "6.00", records=make_records(self.BUSINESS),
            pre_approval="PA-7001",
        )
        self.assert_outcome(approved, "approve", "900.00")
        self.assert_refs(approved, "202 206")
        self.assert_outcome(
            self.fly("business", "6"), "needs_info", flags="invalid_preapproval"
        )

    def test_short_business_flight_is_removed(self):
        result = self.fly("business", "5.99")
        self.assert_outcome(result, "reject")
        self.assert_refs(result, "200 202")

    def test_unknown_or_unaddressed_cabin(self):
        for cabin, hours in ((None, "2"), ("business", None), ("first", "8")):
            with self.subTest(cabin=cabin, hours=hours):
                self.assert_outcome(self.fly(cabin, hours), "needs_info")


class MonthlyCapTests(EngineTestCase):
    def test_cap_boundary(self):
        for spent, decision in (
            ("899.99", "approve"), ("900.00", "approve"), ("900.01", "escalate"),
        ):
            with self.subTest(spent=spent):
                result = self.run_claim(
                    justified("100.00"),
                    records=make_records(cap="1000", spent=spent, grade="L9"),
                )
                self.assertEqual(result.decision, decision)

    def test_escalation_keeps_amount_flags_and_gives_one_line_reason(self):
        result = self.run_claim(
            meal("100.00"), records=make_records(cap="50", grade="L1")
        )
        self.assert_outcome(
            result, "escalate", target="manager",
            flags="over_limit monthly_cap_exceeded",
        )
        self.assert_refs(result, "201 205")
        self.assertEqual(result.reimbursable_amount_usd, Decimal("75.00"))
        self.assertEqual(len(result.escalation_reason.splitlines()), 1)
        self.assertNotIn("Nadia", result.escalation_reason)
        self.assertIn("grade table", " ".join(result.review_warnings))


class UnknownDataTests(EngineTestCase):
    def test_unknown_employee(self):
        result = self.run_claim(justified("10.00"), employee="Nadia")
        self.assert_outcome(result, "needs_info")
        self.assertIn("identity", result.missing_items[0])

    def test_unsupported_currency_never_gets_a_rate(self):
        for entry in (justified("10.00"), thing("equipment", "5000.00")):
            with self.subTest(kind=entry["kind"]):
                result = self.run_claim(entry, currency="CHF")
                self.assert_outcome(result, "needs_info")
                self.assertIsNone(result.claimed_amount_usd)
                self.assert_refs(result, "200 206")

    def test_unconvertible_history_defers_split_to_information(self):
        records = make_records(past=[past_claim("101.00", currency="CHF")])
        result = self.run_claim(thing("equipment", "100.00"), records=records)
        self.assertEqual(result.settled_by, "approve")
        self.assertIn("split", " ".join(result.review_warnings))

    def test_blank_description(self):
        result = self.run_claim(
            {**thing("other", "10.00"), "quote": "Test Vendor"}, description="  "
        )
        self.assert_outcome(result, "needs_info")


class RoundingTests(EngineTestCase):
    def test_halves_round_up(self):
        for currency, amount, expected in (
            ("INR", "1.25", "0.02"),   # 0.015
            ("GBP", "0.05", "0.07"),   # 0.065
            ("EUR", "0.05", "0.06"),   # 0.055
        ):
            with self.subTest(currency=currency):
                result = self.run_claim(justified(amount), currency=currency)
                self.assertEqual(result.approved_amount_usd, Decimal(expected))

    def test_line_rounding_never_exceeds_the_claim(self):
        # Each night rounds 0.065 up to 0.07, but 0.10 converts to only 0.13.
        result = self.run_claim(hotel("0.05", "0.05"), currency="GBP")
        self.assert_outcome(result, "approve", "0.13")
        self.assertEqual(result.claimed_amount_usd, Decimal("0.13"))

    def test_random_claims_never_exceed_the_claimed_amount(self):
        generator = random.Random(20261130)
        records = make_records(cap="999999999")
        for number in range(300):
            currency = generator.choice(["USD", "EUR", "GBP", "INR"])
            rates = [
                str(Decimal(generator.randrange(1, 60000)) / 100)
                for _ in range(generator.randrange(1, 8))
            ]
            with self.subTest(number=number):
                result = self.run_claim(
                    hotel(*rates), currency=currency, records=records
                )
                if result.decision == "approve":
                    self.assertLessEqual(
                        result.approved_amount_usd, result.claimed_amount_usd
                    )

    def test_schema_refuses_an_excessive_or_forbidden_approval(self):
        good = self.run_claim(justified("10.00"))
        for change in (
            {"approved_amount_usd": Decimal("10.01")},
            {"claimed_amount_usd": None},
            {"flags": ("prohibited_item",)},
            {"decision": "reject"},
            {"escalate_to": "manager"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Evaluation.model_validate({**dict(good), **change})


class FactValidationTests(EngineTestCase):
    def assert_facts_error(self, code, *items, **kwargs):
        with self.assertRaises(FactsError) as caught:
            self.run_claim(*items, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_quotes_must_come_from_the_claim(self):
        invented = {**thing("other", "10.00"), "quote": "not written anywhere"}
        self.assert_facts_error("QUOTE_NOT_IN_CLAIM", invented)
        self.assert_facts_error(
            "QUOTE_NOT_IN_CLAIM", thing("other", "10.00"),
            extra={"injection_quote": "invented"},
        )

    def test_items_must_add_up(self):
        for amount in ("9.99", "10.01"):
            with self.subTest(amount=amount):
                self.assert_facts_error(
                    "ITEMS_DO_NOT_SUM", thing("other", "10.00"), amount=amount
                )

    def test_unknown_item_amount_needs_information(self):
        result = self.run_claim(
            {**justified("1.00"), "amount": None}, amount="80.00"
        )
        self.assert_outcome(result, "needs_info")

    def test_contradictions(self):
        cases = {
            "nights": [hotel("100.00", amount="150.00")],
            "attendees": [meal("10.00", people=1, attendees=["A"])],
            "no alcohol": [meal("5.00", alcohol="none"), thing("alcohol", "5.00")],
            "absent alcohol": [meal("10.00", alcohol="itemised")],
            "overlap": [per_diem("100.00"), per_diem("100.00")],
        }
        for name, items in cases.items():
            with self.subTest(case=name):
                self.assert_facts_error("INVALID_FACTS", *items)

    def test_schema_refuses_malformed_facts(self):
        base = thing("other", "10.00")
        cases = [
            {"items": []},
            facts({**base, "amount": 10.0}),
            facts({**base, "amount": "-1.00"}),
            facts({**base, "amount": "1.001"}),
            facts({**base, "amount": "NaN"}),
            facts({**base, "kind": "bribe"}),
            facts({**base, "approved": True}),
            facts({**base, "details": {"days": 1}}),
            facts({**base, "kind": "hotel"}),
            facts(base, decision="approve"),
            facts(meal("10.00", people=0)),
        ]
        for position, data in enumerate(cases):
            with self.subTest(position=position):
                with self.assertRaises(FactsError) as caught:
                    parse_facts(data)
                self.assertEqual(caught.exception.code, "INVALID_FACTS")


class SharedMealLimitTests(EngineTestCase):
    """One meal split into items gets its per-person limit once (C24)."""

    def run_meals(self, *entries, description="Expense", people=1):
        """Each entry is (amount, quote, meal_date)."""
        items = []
        for amount, quote, day in entries:
            entry = meal(amount, people, meal_date=day)
            entry["quote"] = quote
            items.append(entry)
        return self.run_claim(*items, description=description)

    def test_parts_of_one_meal_share_the_limit(self):
        for day in (None, "2026-02-26"):
            with self.subTest(day=day):
                result = self.run_meals(
                    ("75.00", "Expense", day), ("75.00", "Expense", day)
                )
                self.assert_outcome(result, "approve", "75.00", flags="over_limit")
                self.assertIn("shared one limit", " ".join(result.review_warnings))

    def test_unused_limit_carries_to_the_next_part(self):
        result = self.run_meals(
            ("100.00", "Expense", None), ("80.00", "Expense", None), people=2
        )
        self.assert_outcome(result, "approve", "150.00", flags="over_limit")
        self.assertEqual(
            [line.reimbursable_usd for line in result.calculation_lines],
            [Decimal("100.00"), Decimal("50.00")],
        )

    def test_the_largest_people_count_sets_one_limit(self):
        result = self.run_claim(meal("150.00", 3), meal("150.00", 2))
        self.assert_outcome(result, "approve", "225.00", flags="over_limit")

    def test_occasions_named_in_the_claim_are_separate_meals(self):
        result = self.run_meals(
            ("75.00", "Lunch", None), ("75.00", "dinner", None),
            description="Lunch and dinner",
        )
        self.assert_outcome(result, "approve", "150.00")

    def test_the_same_or_an_unnamed_occasion_is_one_meal(self):
        for first, second in (("Dinner", "dinner"), ("Dinner", "dessert")):
            with self.subTest(second=second):
                result = self.run_meals(
                    ("75.00", first, None), ("75.00", second, None),
                    description="Dinner, then dinner dessert",
                )
                self.assert_outcome(result, "approve", "75.00", flags="over_limit")

    def test_dates_written_in_the_claim_separate_meals(self):
        for text in (
            "Dinners on 25 and 26 February", "Dinners on February 25 and later",
            "Dinners on the 25th and today", "Dinners on 2026-02-25 and today",
        ):
            with self.subTest(text=text):
                result = self.run_meals(
                    ("75.00", "Dinners", "2026-02-25"),
                    ("75.00", "Dinners", "2026-02-26"), description=text,
                )
                self.assert_outcome(result, "approve", "150.00")

    def test_a_date_the_claim_does_not_write_separates_nothing(self):
        result = self.run_meals(
            ("75.00", "Dinner", "2026-02-25"), ("75.00", "Dinner", "2026-02-26"),
            description="Dinner for 25 dollars of starters",
        )
        self.assert_outcome(result, "approve", "75.00", flags="over_limit")


if __name__ == "__main__":
    unittest.main()
