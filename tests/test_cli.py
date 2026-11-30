import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

from expense_reviewer import cli
from expense_reviewer.config import Paths
from expense_reviewer.storage import DecisionStore, StorageError, read_json
from tests.helpers import SAMPLE_FILE, VERIFIED_RECORD, RuntimeTestCase, claim_data

ANSWERS = ["Asha Verma", "2026-02-26", "meals", "Corner Cafe", "12.5", "usd", "y", "",
           "Team lunch."]


def to_json(*claims):
    """Serialize test claims; amounts are written exactly as given."""
    items = []
    for claim in claims:
        text = json.dumps({**claim, "amount": "@AMOUNT@"})
        items.append(text.replace('"@AMOUNT@"', str(claim["amount"])))
    return items[0] if len(items) == 1 else "[" + ",".join(items) + "]"


class SubmitTests(RuntimeTestCase):
    def saved(self):
        files = self.inbox_files()
        self.assertEqual(len(files), 1)
        return read_json(self.inbox / files[0])

    def test_saves_one_claim(self):
        before = datetime.now(timezone.utc).replace(microsecond=0)
        code, out, _ = self.run_cli("submit", answers=ANSWERS)
        claim = self.saved()
        self.assertEqual(code, 0)
        self.assertIn(claim["id"], out)
        self.assertNotIn("Warning", out)
        self.assertEqual(claim["amount"], Decimal("12.50"))
        self.assertEqual(claim["currency"], "USD")
        self.assertEqual(claim["receipt"], "attached")
        self.assertIsNone(claim["pre_approval"])
        submitted = datetime.fromisoformat(claim["submitted_at"].replace("Z", "+00:00"))
        self.assertTrue(before <= submitted <= datetime.now(timezone.utc))

    def test_repeated_submissions_are_separate_claims(self):
        for _ in range(3):
            self.run_cli("submit", answers=ANSWERS)
        self.assertEqual(len(self.inbox_files()), 3)

    def test_invalid_answers_are_asked_again(self):
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
        answers = [
            "", "Asha Verma",
            "26/02/2026", "2026-02-30", tomorrow, "2026-02-26",
            "meals",
            "Corner Cafe",
            "abc", "0", "-1", "1.234", "NaN", "12.50",
            "", "USD",
            "maybe", "n",
            "PA-1",
            "x" * 5001, "Lunch",
        ]
        code, out, _ = self.run_cli("submit", answers=answers)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("Invalid:"), 12)
        self.assertEqual(self.saved()["receipt"], "missing")
        self.assertEqual(self.saved()["pre_approval"], "PA-1")

    def test_warnings_do_not_block(self):
        answers = ["Asha Verma", "2026-02-26", "meals", "X", "1", "JPY", "y", "", ""]
        code, out, _ = self.run_cli("submit", answers=answers)
        self.assertEqual((code, out.count("Warning:")), (0, 2))
        self.assertEqual(self.saved()["description"], "")

    def test_invalid_employee_can_be_corrected(self):
        answers = ["", "   ", "Nobody", "Asha", "AshaVerma", " aSHA   vERMA\t",
                   *ANSWERS[1:]]
        code, out, _ = self.run_cli("submit", answers=answers)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("Invalid: must not be blank"), 2)
        self.assertEqual(out.count("Invalid: not in the employee directory"), 3)
        self.assertEqual(self.saved()["employee"], "Asha Verma")

    def test_no_id_is_generated_without_a_valid_employee(self):
        with mock.patch.object(cli, "generate_claim_id") as generate:
            code, out, _ = self.run_cli("submit", answers=["Nobody", "", EOFError])
        self.assertEqual(code, cli.EXIT_CANCELLED)
        generate.assert_not_called()
        self.assertNotIn("Asha Verma", out)
        self.assertEqual(self.inbox_files(), [])

    def test_unavailable_directory_stops_before_any_prompt(self):
        paths = Paths(runtime_dir=self.runtime, data_dir=self.root / "none")
        with mock.patch("builtins.input") as prompt, self.assertRaises(StorageError):
            cli.cmd_submit(paths)
        prompt.assert_not_called()
        self.assertEqual(self.inbox_files(), [])

    def test_cancelling_saves_nothing(self):
        for stop in (EOFError, KeyboardInterrupt):
            code, out, _ = self.run_cli("submit", answers=["Asha Verma", stop])
            self.assertEqual(code, cli.EXIT_CANCELLED)
            self.assertIn("Nothing was saved", out)
        self.assertEqual(self.inbox_files(), [])

    def test_id_collision_generates_another_id(self):
        ids = ["CLM-AAAA", "CLM-AAAA", "CLM-BBBB"]
        with mock.patch.object(cli, "generate_claim_id", side_effect=ids):
            self.run_cli("submit", answers=ANSWERS)
            self.run_cli("submit", answers=[*ANSWERS[:-1], "Another lunch."])
        self.assertEqual(self.inbox_files(), ["CLM-AAAA.json", "CLM-BBBB.json"])


class ImportTests(RuntimeTestCase):
    def import_text(self, text):
        return self.run_cli("import", self.write("input.json", text))

    def test_single_claim_preserves_id_and_submission_date(self):
        code, _, _ = self.import_text(to_json(claim_data()))
        self.assertEqual(code, 0)
        self.assertEqual(read_json(self.inbox / "CLM-TEST-0001.json"), claim_data())

    def test_batch(self):
        text = to_json(claim_data(), claim_data(id="CLM-TEST-0002"))
        code, out, _ = self.import_text(text)
        self.assertEqual(code, 0)
        self.assertIn("Imported 2, unchanged 0, refused 0.", out)

    def test_identical_duplicates(self):
        text = to_json(claim_data(), claim_data())
        _, out, _ = self.import_text(text)
        self.assertIn("Imported 1, unchanged 1, refused 0.", out)
        code, out, _ = self.import_text(text)
        self.assertEqual(code, 0)
        self.assertIn("Imported 0, unchanged 2, refused 0.", out)
        self.assertEqual(len(self.inbox_files()), 1)

    def test_conflicting_duplicate(self):
        self.import_text(to_json(claim_data()))
        code, _, err = self.import_text(to_json(claim_data(vendor="Other")))
        self.assertEqual(code, 1)
        self.assertIn("different content", err)
        self.assertEqual(read_json(self.inbox / "CLM-TEST-0001.json"), claim_data())

    def test_invalid_claims_do_not_stop_valid_ones(self):
        text = to_json(claim_data(amount="-5"), claim_data(id="../../evil"),
                       claim_data(id="CLM-TEST-0002"), claim_data(amount="NaN"))
        code, out, err = self.import_text(text)
        self.assertEqual(code, 1)
        self.assertIn("Imported 1, unchanged 0, refused 3.", out)
        self.assertIn("CLM-TEST-0001: refused (amount:", err)
        self.assertIn("item 2: refused (id:", err)
        self.assertEqual(self.inbox_files(), ["CLM-TEST-0002.json"])
        self.assertEqual(list(self.root.rglob("*evil*")), [])

    def test_decimal_precision_survives_import(self):
        self.import_text(to_json(claim_data(amount="999999999999.99")))
        text = (self.inbox / "CLM-TEST-0001.json").read_text(encoding="utf-8")
        self.assertIn('"amount": 999999999999.99,', text)

    def test_bad_files(self):
        for text in ("", "{", "[]", "{}", "null", '"text"', "[1]", "9" * 5000):
            with self.subTest(text=text[:20]):
                code, _, err = self.import_text(text)
                self.assertEqual(code, 1)
                self.assertIn("Error:", err)
        self.assertEqual(self.inbox_files(), [])

    def test_missing_file_and_directory(self):
        for path in (self.root / "none.json", self.root):
            with mock.patch("time.sleep"):
                code, _, err = self.run_cli("import", path)
            self.assertEqual(code, 1)
            self.assertIn("Error:", err)

    def test_warnings_are_accepted(self):
        text = to_json(claim_data(currency="JPY", description="",
                                  expense_date="2026-03-09"))
        code, out, _ = self.import_text(text)
        self.assertEqual((code, out.count("Warning:")), (0, 3))
        self.assertEqual(len(self.inbox_files()), 1)

    def test_unknown_and_empty_employees_are_rejected(self):
        text = to_json(
            claim_data(id="CLM-TEST-0001", employee="Nobody"),
            claim_data(id="CLM-TEST-0002", employee=""),
            claim_data(id="CLM-TEST-0003", employee=" \t "),
            claim_data(id="CLM-TEST-0004"),
        )
        code, out, err = self.import_text(text)
        self.assertEqual(code, 1)
        self.assertIn("Imported 1, unchanged 0, refused 3.", out)
        self.assertIn("CLM-TEST-0001: refused (employee: not in the employee directory)",
                      err)
        for claim_id in ("CLM-TEST-0002", "CLM-TEST-0003"):
            self.assertIn(f"{claim_id}: refused (employee: must not be blank)", err)
        self.assertNotIn("Nobody", out + err)
        self.assertEqual(self.inbox_files(), ["CLM-TEST-0004.json"])

    def test_employee_name_is_stored_canonically(self):
        code, _, _ = self.import_text(to_json(claim_data(employee="  asha   VERMA ")))
        self.assertEqual(code, 0)
        self.assertEqual(read_json(self.inbox / "CLM-TEST-0001.json"), claim_data())
        _, out, _ = self.import_text(to_json(claim_data(employee="ASHA VERMA")))
        self.assertIn("Imported 0, unchanged 1, refused 0.", out)

    def test_existing_claims_are_never_changed(self):
        """Claims saved before this rule stay as they are, valid or not."""
        legacy = {
            "CLM-TEST-0001": claim_data(employee="asha verma"),
            "CLM-TEST-0002": claim_data(id="CLM-TEST-0002", employee="Nobody"),
        }
        files = {
            claim_id: self.write(f"runtime/inbox/{claim_id}.json", to_json(data))
            for claim_id, data in legacy.items()
        }
        before = {claim_id: file.read_bytes() for claim_id, file in files.items()}

        code, _, err = self.import_text(to_json(*legacy.values()))
        self.assertEqual(code, 1)
        self.assertIn("CLM-TEST-0001: id already exists with different content", err)
        self.assertIn("CLM-TEST-0002: refused (employee:", err)
        code, out, _ = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn("Nobody", out)
        self.assertEqual(
            {claim_id: file.read_bytes() for claim_id, file in files.items()}, before)
        self.assertEqual(len(self.inbox_files()), 2)

    def test_unavailable_directory_saves_nothing(self):
        file = self.write("input.json", to_json(claim_data()))
        paths = Paths(runtime_dir=self.runtime, data_dir=self.root / "none")
        with self.assertRaises(StorageError):
            cli.cmd_import(paths, file)
        self.assertEqual(self.inbox_files(), [])

    def test_unavailable_exchange_rates_do_not_block(self):
        file = self.write("input.json", to_json(claim_data()))
        self.write("data/employees.json", '{"Asha Verma": {}}')
        paths = Paths(runtime_dir=self.runtime, data_dir=self.root / "data")
        with mock.patch("builtins.print") as printed:
            self.assertEqual(cli.cmd_import(paths, file), 0)
        self.assertTrue(any("not checked" in str(call) for call in printed.mock_calls))
        self.assertEqual(len(self.inbox_files()), 1)

    def test_all_sample_claims(self):
        original = SAMPLE_FILE.read_bytes()
        samples = read_json(SAMPLE_FILE)
        code, out, err = self.run_cli("import", SAMPLE_FILE)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Imported 10, unchanged 0, refused 0.", out)
        self.assertNotIn("Warning", out)
        self.assertEqual(self.inbox_files(), sorted(f"{s['id']}.json" for s in samples))
        for sample in samples:
            self.assertEqual(read_json(self.inbox / f"{sample['id']}.json"), sample)
        _, out, _ = self.run_cli("import", SAMPLE_FILE)
        self.assertIn("Imported 0, unchanged 10, refused 0.", out)
        self.assertEqual(len(self.inbox_files()), 10)
        self.assertEqual(SAMPLE_FILE.read_bytes(), original)


class ListTests(RuntimeTestCase):
    def test_empty(self):
        code, out, _ = self.run_cli("list")
        self.assertEqual((code, out), (0, "No claims in the inbox.\n"))

    def test_shows_status(self):
        self.run_cli("import", self.write(
            "in.json", to_json(claim_data(), claim_data(id="CLM-TEST-0002"))))
        DecisionStore(self.paths).write(
            "CLM-TEST-0002", '{"claim_id": "CLM-TEST-0002", "decision": "reject"}',
            VERIFIED_RECORD, 0)
        code, out, _ = self.run_cli("list")
        lines = out.splitlines()
        self.assertEqual((code, len(lines)), (0, 3))
        self.assertTrue(lines[1].endswith("not reviewed"))
        self.assertTrue(lines[2].endswith("reviewed: reject"))

    def test_corrupt_claim_does_not_hide_others(self):
        self.run_cli("import", self.write("in.json", to_json(claim_data())))
        self.write("runtime/inbox/CLM-TEST-0002.json", "{")
        code, out, err = self.run_cli("list")
        self.assertEqual(code, 1)
        self.assertIn("CLM-TEST-0001", out)
        self.assertIn("CLM-TEST-0002", err)

    def test_control_characters_are_not_printed(self):
        # Written directly: intake would refuse this name, but a file may hold it.
        self.write("runtime/inbox/CLM-TEST-0001.json",
                   to_json(claim_data(employee="A\x1b[2J\n‮B")))
        _, out, _ = self.run_cli("list")
        self.assertIn("A?[2J??B", out)
        self.assertEqual(len(out.splitlines()), 2)


if __name__ == "__main__":
    unittest.main()
