import unittest
from decimal import Decimal

from expense_reviewer.money import format_amount, parse_amount_text, validate_amount


class ValidateAmountTests(unittest.TestCase):
    def test_valid_amounts_are_exact_and_have_two_decimals(self):
        cases = [
            (Decimal("0.01"), "0.01"),
            (Decimal("198.5"), "198.50"),
            (Decimal("0.10") + Decimal("0.20"), "0.30"),
            (5, "5.00"),
            (Decimal("1E+2"), "100.00"),
            (Decimal("999999999999.99"), "999999999999.99"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(format_amount(validate_amount(value)), expected)

    def test_invalid_amounts_are_rejected(self):
        cases = [
            Decimal("0"), Decimal("-0.00"), Decimal("-1"), -5, 0,
            Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity"),
            Decimal("1.001"), Decimal("1.000"), Decimal("1E-9"),
            Decimal("1E+12"), Decimal("1E+999999"), 10**12, 10**5000, -(10**5000),
            1.5, True, "10.00", None, [], {},
        ]
        for position, value in enumerate(cases):
            with self.subTest(position=position):
                with self.assertRaises(ValueError):
                    validate_amount(value)

    def test_typed_text(self):
        self.assertEqual(parse_amount_text(" 198.50 "), Decimal("198.50"))
        for text in ["", "abc", "1,000.00", "$5", "1e3", "NaN", "Infinity", "-1",
                     "0", "1.234", "1.", ".5", "١", "10 000"]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_amount_text(text)


if __name__ == "__main__":
    unittest.main()
