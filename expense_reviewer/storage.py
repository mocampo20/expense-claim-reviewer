"""Claim files: safe paths, atomic writes and controlled reads."""

import json
import os
import secrets
import time
from collections.abc import Callable
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar

from pydantic import ValidationError

from .config import Paths
from .models import Claim, describe_errors, normalize_name, validate_claim_id

_DECISIONS = {"approve", "reject", "needs_info", "escalate"}

# OneDrive and antivirus tools can hold a file briefly; wait up to 0.75 s.
_LOCK_RETRIES = 5
_LOCK_DELAY_SECONDS = 0.05

T = TypeVar("T")


class StorageError(Exception):
    """A file operation failed. The message is safe to show to the user."""


class MissingFile(StorageError):
    """The file does not exist."""


class ClaimNotFound(StorageError):
    """No claim with this id is stored."""


class CorruptFile(StorageError):
    """A file exists but does not contain what it should."""


class ClaimConflict(StorageError):
    """The id is already used by a claim with different content."""


class SaveResult(Enum):
    CREATED = "created"
    UNCHANGED = "unchanged"


# --- Generic file helpers -----------------------------------------------------


def _retry_if_locked(operation: Callable[[], T]) -> T:
    for attempt in range(_LOCK_RETRIES):
        try:
            return operation()
        except PermissionError:
            if attempt == _LOCK_RETRIES - 1:
                raise
            time.sleep(_LOCK_DELAY_SECONDS * 2**attempt)
    raise AssertionError("unreachable")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse ambiguous objects; ``json`` would silently keep the last value."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key in JSON object")
    return result


def read_json(path: Path) -> Any:
    """Read JSON with exact decimals.

    ``NaN`` and ``Infinity`` become Decimals so that amount validation reports them
    per claim. A UTF-8 BOM, which PowerShell often writes, is tolerated.
    """
    try:
        text = _retry_if_locked(lambda: path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise MissingFile(f"{path.name}: file not found") from None
    except UnicodeDecodeError:
        raise CorruptFile(f"{path.name}: not a UTF-8 text file") from None
    except OSError as error:
        raise StorageError(f"{path.name}: cannot be read ({error.strerror})") from None
    try:
        return json.loads(
            text,
            parse_float=Decimal,
            parse_constant=Decimal,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (ValueError, ArithmeticError, RecursionError):
        raise CorruptFile(f"{path.name}: not valid JSON") from None


def _resolve_inside(directory: Path, filename: str) -> Path:
    """Resolve a file name, refusing anything outside ``directory``.

    Resolving follows links, so a link that points elsewhere is also refused.
    """
    root = directory.resolve()
    path = (root / filename).resolve()
    if path.parent != root:
        raise StorageError("refused: path is outside the expected directory")
    return path


def _publish_exclusively(temporary: Path, target: Path) -> None:
    """Atomically give ``temporary`` its final name; never replace a file.

    Raises FileExistsError if ``target`` exists. ``os.rename`` behaves this way
    only on Windows; elsewhere a hard link provides the same guarantee.
    """
    if os.name == "nt":
        os.rename(temporary, target)
    else:
        os.link(temporary, target)


def create_file_atomically(path: Path, text: str) -> None:
    """Create ``path`` so that readers see either nothing or the whole content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.stem}.{secrets.token_hex(4)}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _retry_if_locked(lambda: _publish_exclusively(temporary, path))
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass  # A leftover .tmp file is ignored by every reader.


# --- Claims -------------------------------------------------------------------


class ClaimStore:
    """One JSON file per claim in the inbox. Saved claims are never modified."""

    def __init__(self, paths: Paths) -> None:
        self._paths = paths

    def _claim_path(self, claim_id: str) -> Path:
        try:
            validate_claim_id(claim_id)
        except ValueError as error:
            raise StorageError(f"invalid claim id: {error}") from None
        return _resolve_inside(self._paths.inbox, f"{claim_id}.json")

    def save(self, claim: Claim) -> SaveResult:
        """Save a new claim.

        Saving identical content again does nothing. Raises ClaimConflict if the id
        belongs to a different claim, and CorruptFile if its file is unreadable.
        """
        path = self._claim_path(claim.id)
        try:
            if not path.exists():
                create_file_atomically(path, claim.to_json())
                return SaveResult.CREATED
        except FileExistsError:
            # Either another process created the claim first (compare below), or
            # the inbox path itself is not a directory.
            if not path.parent.is_dir():
                raise StorageError("the inbox path is not a directory") from None
        except OSError as error:
            raise StorageError(
                f"{claim.id}: cannot be saved ({error.strerror})"
            ) from None

        # Compare field values, so number formatting (198.0 / 198.00) is irrelevant.
        if self.load(claim.id).model_dump() == claim.model_dump():
            return SaveResult.UNCHANGED
        raise ClaimConflict(f"{claim.id}: id already exists with different content")

    def load(self, claim_id: str) -> Claim:
        path = self._claim_path(claim_id)
        try:
            content = read_json(path)
        except MissingFile:
            raise ClaimNotFound(f"{claim_id}: claim not found") from None
        try:
            claim = Claim.model_validate(content)
        except ValidationError as error:
            details = "; ".join(describe_errors(error))
            raise CorruptFile(f"{path.name}: not a valid claim ({details})") from None
        if claim.id != claim_id:
            raise CorruptFile(f"{path.name}: contains a claim with a different id")
        return claim

    def load_all(self) -> tuple[list[Claim], list[str]]:
        """Return readable claims by id, plus a message for each unreadable file."""
        claims: list[Claim] = []
        problems: list[str] = []
        if not self._paths.inbox.exists():
            return claims, problems
        try:
            files = sorted(self._paths.inbox.iterdir())
        except OSError as error:
            raise StorageError(f"inbox cannot be read ({error.strerror})") from None
        for file in files:
            if file.suffix.lower() != ".json":
                continue
            try:
                claims.append(self.load(file.stem))
            except StorageError as error:
                message = str(error)
                named = message.startswith(file.stem)
                problems.append(message if named else f"{file.name}: {message}")
        return claims, problems

    def review_status(self, claim_id: str) -> str:
        """Describe the review state from the saved decision file, if any."""
        try:
            validate_claim_id(claim_id)
            path = _resolve_inside(self._paths.outbox, f"{claim_id}.json")
            decision = read_json(path)
        except MissingFile:
            return "not reviewed"
        except (StorageError, ValueError):
            return "decision unreadable"
        if not isinstance(decision, dict) or decision.get("claim_id") != claim_id:
            return "decision unreadable"
        outcome = decision.get("decision")
        if not isinstance(outcome, str) or outcome not in _DECISIONS:
            return "decision unreadable"
        return f"reviewed: {outcome}"


# --- Reference data -----------------------------------------------------------


def load_reference_keys(path: Path) -> list[str]:
    """Return the entry names of a reference file, without metadata keys (``_x``)."""
    content = read_json(path)
    if not isinstance(content, dict):
        raise CorruptFile(f"{path.name}: expected a JSON object")
    return [key for key in content if not key.startswith("_")]


def load_employee_directory(path: Path) -> dict[str, str]:
    """Map each normalized employee name to its canonical spelling.

    Two entries that differ only in case or spacing are refused, because a claim
    could not be attributed to either one safely.
    """
    names = load_reference_keys(path)
    directory = {normalize_name(name): name for name in names}
    if len(directory) != len(names):
        raise CorruptFile(f"{path.name}: contains ambiguous employee names")
    return directory
