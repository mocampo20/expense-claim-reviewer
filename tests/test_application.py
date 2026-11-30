"""Checks across process boundaries and on the repository itself."""

import hashlib
import re
import shutil
import subprocess
import sys
import unittest

from expense_reviewer.config import PROJECT_ROOT, Paths
from expense_reviewer.storage import read_json
from tests.helpers import SAMPLE_FILE, RuntimeTestCase
from tests.test_cli import ANSWERS

PACKAGE = PROJECT_ROOT / "expense_reviewer"


def data_hashes():
    files = (p for p in (PROJECT_ROOT / "data").rglob("*") if p.is_file())
    return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


class SeparateProcessTests(RuntimeTestCase):
    def test_claims_persist_between_processes(self):
        before = data_hashes()
        submitted = self.run_process("submit", stdin="\n".join(ANSWERS) + "\n")
        self.assertEqual(submitted.returncode, 0, submitted.stderr)
        claim_id = self.inbox_files()[0].removesuffix(".json")

        imported = self.run_process("import", SAMPLE_FILE)
        self.assertEqual(imported.returncode, 0, imported.stderr)

        listed = self.run_process("list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn(claim_id, listed.stdout)
        for sample in read_json(SAMPLE_FILE):
            self.assertIn(sample["id"], listed.stdout)
        self.assertEqual(len(listed.stdout.splitlines()), 12)
        self.assertEqual(data_hashes(), before)

    def test_help(self):
        result = self.run_process("--help")
        self.assertEqual(result.returncode, 0)
        for command in ("submit", "import", "list", "review"):
            self.assertIn(command, result.stdout)

    def test_usage_errors(self):
        for args in ((), ("unknown",), ("import",)):
            with self.subTest(args=args):
                result = self.run_process(*args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Traceback", result.stderr)

    def test_closed_input_is_handled(self):
        result = self.run_process("submit", stdin="Asha Verma\n")
        self.assertEqual(result.returncode, 130)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.inbox_files(), [])

    def test_no_model_or_mcp_library_is_loaded(self):
        code = ("import sys, expense_reviewer.cli; "
                "print([m for m in ('anthropic', 'claude_agent_sdk', 'mcp') "
                "if m in sys.modules])")
        result = subprocess.run([sys.executable, "-c", code], cwd=PROJECT_ROOT,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.stdout.strip(), "[]", result.stderr)


class RepositoryTests(unittest.TestCase):
    def test_no_sample_identifier_in_application_code(self):
        source = "\n".join(p.read_text(encoding="utf-8") for p in PACKAGE.rglob("*.py"))
        for sample in read_json(SAMPLE_FILE):
            self.assertNotIn(sample["id"], source)
        self.assertIsNone(re.search(r"CLM-\d{4}", source))

    def test_default_runtime_directories_are_the_ignored_ones(self):
        self.assertEqual(Paths().inbox, PROJECT_ROOT / "inbox")
        self.assertEqual(Paths().outbox, PROJECT_ROOT / "outbox")

    def test_git_ignore_rules(self):
        if not shutil.which("git") or not (PROJECT_ROOT / ".git").exists():
            self.skipTest("not a Git checkout")

        def ignored(path):
            result = subprocess.run(["git", "check-ignore", "-q", "--no-index", path],
                                    cwd=PROJECT_ROOT, timeout=30)
            self.assertIn(result.returncode, (0, 1))
            return result.returncode == 0

        for path in (".env", "inbox/a.json", "inbox/amendments/a.jsonl", "outbox/a.json",
                     "sessions/reviews/a/r1.json", "logs/audit/a.jsonl"):
            with self.subTest(path=path):
                self.assertTrue(ignored(path))
        for path in (".env.example", "results/a.json", "evidence/a.png",
                     "evidence/trace.log", "evidence/inbox/a.json",
                     "data/claims.json", "tests/test_cli.py"):
            with self.subTest(path=path):
                self.assertFalse(ignored(path))


if __name__ == "__main__":
    unittest.main()
