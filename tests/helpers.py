"""Shared test helpers. Every test that writes files uses a temporary directory."""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from expense_reviewer.cli import main
from expense_reviewer.config import PROJECT_ROOT, Paths

SAMPLE_FILE = PROJECT_ROOT / "data" / "claims.json"
# The least a review record needs for its decision to count as reviewed.
VERIFIED_RECORD = {"verification": {"status": "verified", "session_id": "test-session"}}


def claim_data(**changes):
    """Return a valid claim as a dict; invented data, not a sample claim."""
    data = {
        "id": "CLM-TEST-0001",
        "employee": "Asha Verma",
        "submitted_at": "2026-03-02T09:10:00Z",
        "expense_date": "2026-02-26",
        "category": "meals",
        "vendor": "Test Vendor",
        "amount": Decimal("10.50"),
        "currency": "USD",
        "receipt": "attached",
        "pre_approval": None,
        "description": "Lunch.",
    }
    data.update(changes)
    return data


class RuntimeTestCase(unittest.TestCase):
    """Provides an isolated runtime directory and helpers to run the CLI."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = self.root / "runtime"
        self.paths = Paths(runtime_dir=self.runtime)
        self.inbox = self.paths.inbox

    def inbox_files(self):
        return sorted(p.name for p in self.inbox.iterdir()) if self.inbox.exists() else []

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_cli(self, *args, answers=None):
        """Run the CLI in this process. Returns (exit code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        argv = ["--runtime-dir", str(self.runtime), *map(str, args)]
        prompts = mock.patch("builtins.input", side_effect=answers or EOFError)
        with prompts, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def run_process(self, *args, stdin=""):
        """Run the CLI as a separate process, without any API key."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
        return subprocess.run(
            [sys.executable, "-m", "expense_reviewer",
             "--runtime-dir", str(self.runtime), *map(str, args)],
            cwd=PROJECT_ROOT, env=env, input=stdin, text=True,
            capture_output=True, timeout=60,
        )
