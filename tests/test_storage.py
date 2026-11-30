import os
import shutil
import unittest
from decimal import Decimal
from unittest import mock

from expense_reviewer import storage
from expense_reviewer.models import Claim
from expense_reviewer.storage import (
    ClaimConflict,
    ClaimNotFound,
    ClaimStore,
    CorruptFile,
    SaveResult,
    StorageError,
    load_employee_directory,
    load_reference_keys,
    read_json,
)
from tests.helpers import VERIFIED_RECORD, RuntimeTestCase, claim_data


class StoreTestCase(RuntimeTestCase):
    def setUp(self):
        super().setUp()
        self.store = ClaimStore(self.paths)
        self.claim = Claim.model_validate(claim_data())
        self.file = self.inbox / f"{self.claim.id}.json"


class SaveAndLoadTests(StoreTestCase):
    def test_one_file_per_claim_and_no_leftovers(self):
        other = Claim.model_validate(claim_data(id="CLM-TEST-0002"))
        for claim in (self.claim, other):
            self.assertIs(self.store.save(claim), SaveResult.CREATED)
        self.assertEqual(self.inbox_files(), ["CLM-TEST-0001.json", "CLM-TEST-0002.json"])
        self.assertEqual(self.store.load(self.claim.id).model_dump(), self.claim.model_dump())

    def test_identical_save_does_not_touch_the_file(self):
        self.store.save(self.claim)
        before = (self.file.read_bytes(), self.file.stat().st_mtime_ns)
        self.assertIs(self.store.save(self.claim), SaveResult.UNCHANGED)
        self.assertEqual((self.file.read_bytes(), self.file.stat().st_mtime_ns), before)

    def test_equivalent_content_is_identical(self):
        self.store.save(self.claim)
        data = claim_data(amount=Decimal("10.5"))
        del data["pre_approval"]
        self.assertIs(self.store.save(Claim.model_validate(data)), SaveResult.UNCHANGED)

    def test_any_different_field_conflicts(self):
        self.store.save(self.claim)
        before = self.file.read_bytes()
        changes = {
            "employee": "Other", "submitted_at": "2026-03-03T09:10:00Z",
            "expense_date": "2026-02-25", "category": "travel", "vendor": "Other",
            "amount": Decimal("10.51"), "currency": "EUR", "receipt": "missing",
            "pre_approval": "PA-1", "description": "Other",
        }
        for field, value in changes.items():
            with self.subTest(field=field), self.assertRaises(ClaimConflict):
                self.store.save(Claim.model_validate(claim_data(**{field: value})))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(len(self.inbox_files()), 1)

    def test_lost_creation_race_never_overwrites(self):
        """The file appears after the existence check: compare, do not replace."""
        self.store.save(self.claim)
        before = self.file.read_bytes()
        changed = Claim.model_validate(claim_data(vendor="Other"))
        with mock.patch("pathlib.Path.exists", return_value=False):
            self.assertIs(self.store.save(self.claim), SaveResult.UNCHANGED)
            with self.assertRaises(ClaimConflict):
                self.store.save(changed)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(len(self.inbox_files()), 1)

    def test_failed_write_leaves_nothing_behind(self):
        failure = OSError(28, "disk full")
        with mock.patch.object(storage, "_publish_exclusively", side_effect=failure):
            with self.assertRaisesRegex(StorageError, "cannot be saved"):
                self.store.save(self.claim)
        self.assertEqual(self.inbox_files(), [])

    def test_temporary_lock_is_retried(self):
        real = storage._publish_exclusively
        failures = [PermissionError(13, "locked"), PermissionError(13, "locked")]

        def flaky(temporary, target):
            if failures:
                raise failures.pop()
            real(temporary, target)

        with mock.patch.object(storage, "_publish_exclusively", flaky), \
                mock.patch.object(storage.time, "sleep"):
            self.assertIs(self.store.save(self.claim), SaveResult.CREATED)
        self.assertEqual(failures, [])

    def test_permanent_lock_fails_clearly(self):
        locked = mock.Mock(side_effect=PermissionError(13, "locked"))
        with mock.patch.object(storage, "_publish_exclusively", locked), \
                mock.patch.object(storage.time, "sleep"):
            with self.assertRaisesRegex(StorageError, "cannot be saved"):
                self.store.save(self.claim)
        self.assertEqual(locked.call_count, storage._LOCK_RETRIES)

    def test_inbox_path_is_a_file(self):
        self.write("runtime/inbox", "not a directory")
        with self.assertRaises(StorageError):
            self.store.save(self.claim)
        with self.assertRaises(StorageError):
            self.store.load_all()


class CorruptAndMissingTests(StoreTestCase):
    def test_missing_claim(self):
        with self.assertRaises(ClaimNotFound):
            self.store.load("CLM-TEST-9999")

    def test_corrupt_files_are_reported_and_never_overwritten(self):
        for text in ("", "{", "[]", "null", "{}", '{"a":1,"a":2}', "[" * 100_000,
                     '{"amount": 1E999999999999999999999}'):
            with self.subTest(text=text[:20]):
                file = self.write(f"runtime/inbox/{self.claim.id}.json", text)
                with self.assertRaises(CorruptFile):
                    self.store.load(self.claim.id)
                with self.assertRaises(CorruptFile):
                    self.store.save(self.claim)
                self.assertEqual(file.read_text(encoding="utf-8"), text)

    def test_not_utf8(self):
        self.inbox.mkdir(parents=True)
        self.file.write_bytes(b"\xff\xfe\x00")
        with self.assertRaises(CorruptFile):
            self.store.load(self.claim.id)

    def test_file_name_must_match_the_claim_id(self):
        self.write("runtime/inbox/CLM-TEST-0002.json", self.claim.to_json())
        with self.assertRaises(CorruptFile):
            self.store.load("CLM-TEST-0002")

    def test_load_all_separates_problems(self):
        self.store.save(self.claim)
        self.write("runtime/inbox/CLM-TEST-0002.json", "{")
        self.write("runtime/inbox/a.json", "{}")
        self.write("runtime/inbox/.CLM-TEST-0003.abcd.tmp", "{")
        claims, problems = self.store.load_all()
        self.assertEqual([claim.id for claim in claims], [self.claim.id])
        self.assertEqual(len(problems), 2)
        for name in ("CLM-TEST-0002.json", "a.json"):
            self.assertTrue(any(problem.startswith(name) for problem in problems))

    def test_empty_inbox_is_not_created_by_reading(self):
        self.assertEqual(self.store.load_all(), ([], []))
        self.assertFalse(self.runtime.exists())


class PathSafetyTests(StoreTestCase):
    def test_traversal_ids_are_refused(self):
        self.write("runtime/secret.json", self.claim.to_json())
        for value in ("../secret", "..\\secret", "CLM-../../secret", "", ".",
                      str(self.root / "runtime" / "secret")):
            with self.subTest(value=value):
                with self.assertRaisesRegex(StorageError, "invalid claim id"):
                    self.store.load(value)

    def test_save_rechecks_an_unvalidated_id(self):
        unsafe = self.claim.model_copy(update={"id": "../../escaped"})
        with self.assertRaises(StorageError):
            self.store.save(unsafe)
        self.assertEqual(list(self.root.rglob("*escaped*")), [])

    def test_link_out_of_the_inbox_is_refused(self):
        outside = self.write("outside.json", self.claim.to_json())
        self.inbox.mkdir(parents=True)
        try:
            os.symlink(outside, self.file)
        except OSError:
            self.skipTest("creating symbolic links is not permitted on this system")
        with self.assertRaises(StorageError):
            self.store.load(self.claim.id)

    def test_resolved_path_outside_is_refused(self):
        for name in ("../x.json", "sub/x.json", str(self.root / "x.json")):
            with self.subTest(name=name), self.assertRaises(StorageError):
                storage._resolve_inside(self.inbox, name)


class ReviewStatusTests(StoreTestCase):
    def status(self, text, record=VERIFIED_RECORD):
        """The status of a decision whose record matches it."""
        shutil.rmtree(self.runtime, ignore_errors=True)
        storage.DecisionStore(self.paths).write(self.claim.id, text, record, 0)
        return self.store.review_status(self.claim.id)

    def test_not_reviewed(self):
        self.assertEqual(self.store.review_status(self.claim.id), "not reviewed")

    def test_reviewed(self):
        text = '{"claim_id": "CLM-TEST-0001", "decision": "needs_info"}'
        self.assertEqual(self.status(text), "reviewed: needs_info")

    def test_a_decision_without_a_verification_stamp_is_not_reviewed(self):
        text = '{"claim_id": "CLM-TEST-0001", "decision": "approve"}'
        for record in (
            {},
            {"verification": None},
            {"verification": {"status": "pending", "session_id": "s"}},
            {"verification": {"status": "verified"}},
            {"verification": {"status": "verified", "session_id": ""}},
        ):
            with self.subTest(record=record):
                self.assertEqual(self.status(text, record), "unverified decision")

    def test_a_decision_that_does_not_match_a_record_is_not_reviewed(self):
        text = '{"claim_id": "CLM-TEST-0001", "decision": "approve"}'
        self.write(f"runtime/outbox/{self.claim.id}.json", text)
        self.assertEqual(
            self.store.review_status(self.claim.id), "decision inconsistent"
        )
        self.assertEqual(self.status(text), "reviewed: approve")
        self.write(f"runtime/outbox/{self.claim.id}.json", text + " ")
        self.assertEqual(
            self.store.review_status(self.claim.id), "decision inconsistent"
        )

    def test_unreadable(self):
        for text in ("{", "[]", '{"claim_id": "CLM-TEST-0002", "decision": "approve"}',
                     '{"claim_id": "CLM-TEST-0001", "decision": "paid"}',
                     '{"claim_id": "CLM-TEST-0001", "decision": []}'):
            with self.subTest(text=text):
                self.assertEqual(self.status(text), "decision unreadable")


class ReadJsonTests(RuntimeTestCase):
    def test_decimals_and_bom(self):
        path = self.root / "x.json"
        path.write_bytes(b'\xef\xbb\xbf{"a": 0.1, "b": NaN}')
        content = read_json(path)
        self.assertEqual(content["a"], Decimal("0.1"))
        self.assertTrue(content["b"].is_nan())

    def test_reference_keys(self):
        path = self.write("fx.json", '{"_about": "x", "USD": 1.0}')
        self.assertEqual(load_reference_keys(path), ["USD"])
        with self.assertRaises(CorruptFile):
            load_reference_keys(self.write("bad.json", "[]"))


class EmployeeDirectoryTests(RuntimeTestCase):
    def test_normalized_names_map_to_canonical_names(self):
        path = self.write("e.json", '{"_about": "x", "Asha Verma": {}, "Mei Tan": {}}')
        self.assertEqual(load_employee_directory(path),
                         {"asha verma": "Asha Verma", "mei tan": "Mei Tan"})

    def test_ambiguous_or_unusable_directory_is_refused(self):
        for text in ('{"Mei Tan": {}, "mei  tan ": {}}', "[]", "{"):
            with self.subTest(text=text), self.assertRaises(CorruptFile):
                load_employee_directory(self.write("e.json", text))
        with self.assertRaises(StorageError):
            load_employee_directory(self.root / "none.json")


if __name__ == "__main__":
    unittest.main()
