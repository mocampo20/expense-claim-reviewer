"""Reference data loading and the policy article index."""

import shutil
import unittest
from decimal import Decimal

from expense_reviewer import engine
from expense_reviewer.config import PROJECT_ROOT, Paths
from expense_reviewer.money import parse_decimal_text, validate_non_negative
from expense_reviewer.policy_index import ARTICLE_IDS, load_policy_index
from expense_reviewer.records import load_records
from expense_reviewer.storage import CorruptFile, StorageError, read_json
from tests.helpers import SAMPLE_FILE, RuntimeTestCase

DATA = PROJECT_ROOT / "data"


class RecordsTests(RuntimeTestCase):
    def broken(self, name, text):
        copy = self.root / "data"
        shutil.copytree(DATA, copy, dirs_exist_ok=True)
        (copy / name).write_text(text, encoding="utf-8")
        return Paths(data_dir=copy)

    def test_real_data(self):
        records = load_records(Paths())
        self.assertEqual(set(records.fx_rates), {"USD", "EUR", "GBP", "INR"})
        self.assertEqual(records.rate(" inr "), Decimal("0.012"))
        self.assertIsNone(records.rate("CHF"))
        self.assertIsNone(records.employee("Asha"))
        asha = records.employee("  asha   VERMA ")
        self.assertEqual(asha.month_to_date_usd, Decimal("1980.00"))
        self.assertIsNotNone(asha.preapproval(" pa-5002 "))
        self.assertIsNone(asha.preapproval("PA-5001"))  # on another record
        self.assertEqual(len(records.past_claims), 9)

    def test_unneeded_personal_fields_are_not_loaded(self):
        record = load_records(Paths()).employee("Asha Verma")
        for name in ("manager", "notes", "cost_center"):
            self.assertFalse(hasattr(record, name))
        self.assertNotIn("approved_by", record.model_dump_json())

    def test_invalid_data_fails_closed(self):
        cases = {
            "fx_rates.json": [
                '{"USD": 0}', '{"USD": -1}', '{"USD": "1.0"}', '{"USD": NaN}',
                '{"USD": true}', '{"USD": 1, "usd ": 2}', "[]",
            ],
            "past_claims.json": [
                "{}", "[{}]",
                '[{"id": "A", "employee": "B", "expense_date": "2026-13-01",'
                '"vendor": "C", "amount": 1, "currency": "USD",'
                '"category": "x", "status": "y"}]',
            ],
            "employees.json": [
                '{"A": {}}',
                '{"A": {}, " a ": {}}',
                '{"A": {"employee_id": "1", "grade": "L1", "monthly_cap_usd": -1,'
                '"month_to_date_usd": 0, "preapprovals": []}}',
            ],
        }
        for name, contents in cases.items():
            for position, text in enumerate(contents):
                with self.subTest(file=name, position=position):
                    paths = self.broken(name, text)
                    with self.assertRaises(CorruptFile):
                        load_records(paths)
                    shutil.rmtree(paths.data_dir)

    def test_missing_file(self):
        with self.assertRaises(StorageError):
            load_records(Paths(data_dir=self.root / "absent"))

    def test_non_negative_amounts(self):
        for value in (0, Decimal("0"), Decimal("-0.00")):
            self.assertEqual(str(validate_non_negative(value)), "0.00")
        for value in (False, 0.0, -1, Decimal("sNaN"), Decimal("NaN"), "0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_non_negative(value)
        self.assertEqual(parse_decimal_text("0"), Decimal("0.00"))
        for value in (1, 1.5, "1,00", "$1", "1e2", "-0.01", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_decimal_text(value)


class PolicyIndexTests(RuntimeTestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = load_policy_index(Paths())

    def test_all_seven_articles_are_complete(self):
        self.assertEqual(
            tuple(a.article_id for a in self.index.articles), ARTICLE_IDS
        )
        for article in self.index.articles:
            self.assertIn(article.article_id, article.text)
            self.assertTrue(article.title and article.tags)

    def test_unknown_ids_never_become_paths(self):
        for article_id in ("EX-207", "../claims.json", "ex-200", ""):
            with self.subTest(article_id=article_id), self.assertRaises(KeyError):
                self.index.get(article_id)

    def test_search(self):
        for query, expected in (
            ("hotel limit per night", "EX-202"),
            ("alcohol at a client dinner", "EX-201"),
            ("software subscription", "EX-203"),
            ("missing receipts", "EX-204"),
            ("split purchase", "EX-205"),
            ("exchange rate", "EX-206"),
            ("order of checks", "EX-200"),
        ):
            with self.subTest(query=query):
                results = self.index.search(query)
                self.assertEqual(results[0].article_id, expected)
                self.assertLessEqual(len(results), 4)
        self.assertEqual(self.index.search("zzzz qqqq"), [])

    def test_invalid_queries(self):
        for query in ("", "   ", "x" * 201):
            with self.subTest(length=len(query)), self.assertRaises(ValueError):
                self.index.search(query)

    def test_incomplete_set_of_articles_is_refused(self):
        copy = self.root / "data"
        shutil.copytree(DATA, copy)
        next((copy / "kb").glob("ex-201*")).unlink()
        with self.assertRaises(CorruptFile):
            load_policy_index(Paths(data_dir=copy))

    def test_engine_figures_still_appear_in_the_articles(self):
        """Catches a policy edit that the Python rules have not followed."""
        expected = {
            "EX-201": ["$75 per person", "over $200"],
            "EX-202": ["$220 per night", "$320 per night", "$60 per full day",
                       "$25 per day", "6 hours or longer"],
            "EX-203": ["under $150", "$150 to $1,000", "over $1,000"],
            "EX-204": ["$25 or more", "60 days"],
            "EX-205": ["over\n$150", "| L1 | 1,500 |", "| L3 | 4,000 |"],
        }
        for article_id, phrases in expected.items():
            text = self.index.get(article_id).text
            for phrase in phrases:
                with self.subTest(article=article_id, phrase=phrase):
                    self.assertIn(phrase.replace("\n", " "),
                                  " ".join(text.split()))
        for city in ("London", "New York", "San Francisco", "Singapore", "Zurich"):
            self.assertIn(city, self.index.get("EX-202").text)
            self.assertIn(city.casefold(), engine.HIGH_COST_CITIES)


class EngineIsolationTests(unittest.TestCase):
    def test_no_sample_data_is_written_into_application_code(self):
        source = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (PROJECT_ROOT / "expense_reviewer").rglob("*.py")
        ).casefold()
        names = set(read_json(DATA / "employees.json"))
        for claim in read_json(SAMPLE_FILE):
            names.add(claim["vendor"])
        for past in read_json(DATA / "past_claims.json"):
            names.update((past["vendor"], past["id"]))
        for name in sorted(names):
            with self.subTest(name=name):
                self.assertNotIn(name.casefold(), source)

    def test_engine_loads_no_model_or_mcp_library(self):
        import subprocess
        import sys

        code = (
            "import sys, expense_reviewer.engine, expense_reviewer.records, "
            "expense_reviewer.policy_index; "
            "print([m for m in ('anthropic', 'claude_agent_sdk', 'mcp') "
            "if m in sys.modules])"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=PROJECT_ROOT,
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.stdout.strip(), "[]", result.stderr)


if __name__ == "__main__":
    unittest.main()
