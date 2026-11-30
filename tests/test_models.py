import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from pydantic import ValidationError

from expense_reviewer.models import (
    MAX_DESCRIPTION_LENGTH,
    MAX_TEXT_LENGTH,
    Claim,
    describe_errors,
    generate_claim_id,
    review_warnings,
    validate_claim_id,
)
from tests.helpers import claim_data


def make(**changes):
    return Claim.model_validate(claim_data(**changes))


class ClaimSchemaTests(unittest.TestCase):
    def assert_invalid(self, field, data):
        with self.assertRaises(ValidationError) as caught:
            Claim.model_validate(data)
        fields = [message.split(":")[0] for message in describe_errors(caught.exception)]
        self.assertIn(field, fields)

    def test_valid_claim(self):
        claim = make()
        self.assertEqual(claim.amount, Decimal("10.50"))
        self.assertIsInstance(claim.amount, Decimal)

    def test_text_is_preserved_exactly(self):
        text = "  Caf\u00e9 \u6771\u4eac\nsecond line  "
        claim = make(description=text, vendor=" Vendor ")
        self.assertEqual((claim.description, claim.vendor), (text, " Vendor "))

    def test_every_required_field(self):
        for field in claim_data():
            if field == "pre_approval":
                continue
            with self.subTest(field=field):
                data = claim_data()
                del data[field]
                self.assert_invalid(field, data)

    def test_missing_pre_approval_means_none(self):
        data = claim_data()
        del data["pre_approval"]
        self.assertIsNone(Claim.model_validate(data).pre_approval)

    def test_wrong_types(self):
        for field in claim_data():
            for value in (123.5, True, ["x"], {"a": 1}):
                with self.subTest(field=field, value=value):
                    self.assert_invalid(field, claim_data(**{field: value}))

    def test_null_is_only_valid_for_pre_approval(self):
        for field in claim_data():
            if field != "pre_approval":
                with self.subTest(field=field):
                    self.assert_invalid(field, claim_data(**{field: None}))

    def test_unknown_field(self):
        self.assert_invalid("approved", claim_data(approved=True))

    def test_not_an_object(self):
        for value in (None, "text", 1, []):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                Claim.model_validate(value)

    def test_blank_required_text(self):
        for field in ("employee", "category", "vendor", "currency"):
            for value in ("", "  \t"):
                with self.subTest(field=field):
                    self.assert_invalid(field, claim_data(**{field: value}))

    def test_length_limits(self):
        make(description="x" * MAX_DESCRIPTION_LENGTH, vendor="x" * MAX_TEXT_LENGTH)
        self.assert_invalid(
            "description", claim_data(description="x" * (MAX_DESCRIPTION_LENGTH + 1)))
        self.assert_invalid("vendor", claim_data(vendor="x" * (MAX_TEXT_LENGTH + 1)))

    def test_text_that_cannot_be_stored_as_utf8(self):
        self.assert_invalid("description", claim_data(description="\ud800"))

    def test_receipt_values(self):
        for value in ("attached", "missing"):
            make(receipt=value)
        for value in ("", "yes", "Attached"):
            with self.subTest(value=value):
                self.assert_invalid("receipt", claim_data(receipt=value))

    def test_invalid_amount_is_reported(self):
        for value in ("NaN", "Infinity", "0", "-1", "1.001"):
            with self.subTest(value=value):
                self.assert_invalid("amount", claim_data(amount=Decimal(value)))

    def test_expense_dates(self):
        make(expense_date="2028-02-29")
        for value in ("2026-02-29", "2026-13-01", "2026-2-1", "20260201", "26/02/2026",
                      "2026-02-26T00:00:00", "2026-02-26\n", "0000-01-01", ""):
            with self.subTest(value=value):
                self.assert_invalid("expense_date", claim_data(expense_date=value))

    def test_submission_timestamps(self):
        for value in ("2026-03-02T09:10:00Z", "2026-03-02T09:10:00.123Z",
                      "2026-03-02T09:10:00+05:30"):
            with self.subTest(value=value):
                self.assertEqual(make(submitted_at=value).submitted_at, value)
        for value in ("2026-03-02", "2026-03-02T09:10:00", "2026-03-02T25:00:00Z",
                      "2026-02-30T09:10:00Z", "2026-03-02T09:10:00Z\n",
                      "2026-03-02T09:10:00+99:00", "0001-01-01T00:00:00+05:00", ""):
            with self.subTest(value=value):
                self.assert_invalid("submitted_at", claim_data(submitted_at=value))

    def test_submission_day_is_utc(self):
        claim = make(submitted_at="2026-03-02T01:00:00+05:30")
        self.assertEqual(claim.submitted_on.isoformat(), "2026-03-01")

    def test_json_keeps_the_original_format(self):
        claim = make(amount=Decimal("198.1"), description='Quote " and \\ and \n')
        text = claim.to_json()
        self.assertIn('"amount": 198.10,', text)
        self.assertEqual(list(json.loads(text)), list(claim_data()))
        reloaded = Claim.model_validate(json.loads(text, parse_float=Decimal))
        self.assertEqual(reloaded.model_dump(), claim.model_dump())

    def test_large_amount_survives_json_exactly(self):
        text = make(amount=Decimal("999999999999.99")).to_json()
        self.assertIn('"amount": 999999999999.99,', text)


class ClaimIdTests(unittest.TestCase):
    def test_accepted(self):
        for value in ("CLM-3001", "CLM-ABCD", "CLM-" + "A" * 40):
            self.assertEqual(validate_claim_id(value), value)

    def test_rejected(self):
        for value in ("", "CLM-", "CLM-123", "CLM-" + "A" * 41, "clm-3001", "C-9001",
                      "CLM-3001.json", "CLM-30 01", "CLM-3001\n", "CLM-../../x",
                      "../CLM-3001", "CLM-..\\..\\X", "/etc/passwd", "C:\\X",
                      "CLM-3001:ads", "CLM-3001\x00", "CLM-\u0663\u0663\u0663\u0663",
                      None, 5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_claim_id(value)

    def test_generated_ids_are_valid_and_unique(self):
        now = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
        ids = {generate_claim_id(now) for _ in range(200)}
        self.assertEqual(len(ids), 200)
        for value in ids:
            self.assertRegex(value, r"^CLM-20260302-[0-9A-F]{8}$")
            validate_claim_id(value)

    def test_generated_id_uses_the_utc_date(self):
        ahead = timezone(timedelta(hours=5, minutes=30))
        now = datetime(2026, 3, 2, 1, tzinfo=ahead)
        self.assertTrue(generate_claim_id(now).startswith("CLM-20260301-"))


class WarningTests(unittest.TestCase):
    def warnings(self, **changes):
        return review_warnings(make(**changes), ["USD"])

    def test_no_warnings(self):
        self.assertEqual(self.warnings(), [])

    def test_schema_does_not_depend_on_the_directory(self):
        self.assertEqual(make(employee="Nobody").employee, "Nobody")

    def test_each_warning(self):
        cases = {
            "currency": {"currency": "JPY"},
            "description": {"description": "  "},
            "expense_date": {"expense_date": "2026-03-03"},
        }
        for word, changes in cases.items():
            with self.subTest(word=word):
                warnings = self.warnings(**changes)
                self.assertEqual(len(warnings), 1)
                self.assertIn(word, warnings[0])


if __name__ == "__main__":
    unittest.main()
