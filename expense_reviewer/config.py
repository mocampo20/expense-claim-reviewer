"""Filesystem locations used by the application."""

from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Paths:
    """Where the application reads reference data and keeps runtime data.

    ``runtime_dir`` can point to a temporary directory so that tests and trial
    runs never touch the real inbox. Directories are created on first write.
    """

    runtime_dir: Path = PROJECT_ROOT
    data_dir: Path = PROJECT_ROOT / "data"

    @property
    def inbox(self) -> Path:
        return self.runtime_dir / "inbox"

    @property
    def outbox(self) -> Path:
        return self.runtime_dir / "outbox"

    @property
    def reviews(self) -> Path:
        """Internal review records; never part of a deliverable."""
        return self.runtime_dir / "sessions" / "reviews"

    @property
    def employees_file(self) -> Path:
        return self.data_dir / "employees.json"

    @property
    def fx_rates_file(self) -> Path:
        return self.data_dir / "fx_rates.json"

    @property
    def past_claims_file(self) -> Path:
        return self.data_dir / "past_claims.json"

    @property
    def policy_file(self) -> Path:
        """The decision framework, article EX-200."""
        return self.data_dir / "expense_policy.md"

    @property
    def kb_dir(self) -> Path:
        return self.data_dir / "kb"
