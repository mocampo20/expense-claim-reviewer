"""Claim and decision files: safe paths, atomic writes and controlled reads."""

import hashlib
import json
import os
import re
import secrets
import time
from collections.abc import Callable
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar

from pydantic import ValidationError

from .config import Paths
from .models import (
    MAX_SUPPLEMENT_LENGTH,
    MAX_SUPPLEMENTS,
    Claim,
    Supplement,
    describe_errors,
    normalize_name,
    validate_claim_id,
)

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


class RevisionConflict(StorageError):
    """The decision changed since the caller last looked at it."""


class InconsistentDecision(StorageError):
    """The saved decision does not match the latest review record."""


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


def contained_directory(paths: Paths, directory: Path) -> Path:
    """Refuse a runtime folder that a link or junction moves elsewhere."""
    expected = paths.runtime_dir.resolve() / directory.relative_to(paths.runtime_dir)
    if directory.resolve() != expected:
        raise StorageError("refused: path is outside the expected directory")
    return expected


def append_line(path: Path, line: str) -> None:
    """Append one line to a log, refusing a file that is a link."""

    def operation() -> None:
        if path.is_symlink():
            raise StorageError("refused: the log file is a link")
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")

    path.parent.mkdir(parents=True, exist_ok=True)
    _retry_if_locked(operation)


def _publish_exclusively(temporary: Path, target: Path) -> None:
    """Atomically give ``temporary`` its final name; never replace a file.

    Raises FileExistsError if ``target`` exists. ``os.rename`` behaves this way
    only on Windows; elsewhere a hard link provides the same guarantee.
    """
    if os.name == "nt":
        os.rename(temporary, target)
    else:
        os.link(temporary, target)


def _write_through_temporary(
    path: Path, text: str, publish: Callable[[Path, Path], object]
) -> None:
    """Write beside ``path``, then give the complete file its final name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.stem}.{secrets.token_hex(4)}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _retry_if_locked(lambda: publish(temporary, path))
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass  # A leftover .tmp file is ignored by every reader.


def create_file_atomically(path: Path, text: str) -> None:
    """Create ``path`` so that readers see either nothing or the whole content."""
    _write_through_temporary(path, text, _publish_exclusively)


def replace_file_atomically(path: Path, text: str) -> None:
    """Create or replace ``path``; readers see the old or the new content."""
    _write_through_temporary(path, text, os.replace)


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
        # The claim as it stands: the original file plus confirmed supplements.
        return claim.with_supplements(SupplementStore(self._paths).load(claim))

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
        """Describe the review state of a claim.

        "reviewed" needs all of: a published decision, a latest review record with
        the same hash, and a verification stamp in that record.
        """
        try:
            current = DecisionStore(self._paths).load_current(claim_id)
        except InconsistentDecision:
            return "decision inconsistent"
        except (StorageError, OSError, ValueError):
            return "decision unreadable"
        if current is None:
            return "not reviewed"
        _, decision, record = current
        if not isinstance(decision, dict) or decision.get("claim_id") != claim_id:
            return "decision unreadable"
        outcome = decision.get("decision")
        if not isinstance(outcome, str) or outcome not in _DECISIONS:
            return "decision unreadable"
        if not is_verified_record(record, claim_id):
            return "unverified decision"
        return f"reviewed: {outcome}"


# --- Supplemental information -------------------------------------------------


def supplement_text_problem(text: str) -> str | None:
    """Why ``text`` cannot be stored, or None. What is shown must be what is kept."""
    if not text.strip():
        return "it is blank"
    if text != text.strip():
        return "it has leading or trailing spaces"
    if len(text) > MAX_SUPPLEMENT_LENGTH:
        return f"it is longer than {MAX_SUPPLEMENT_LENGTH} characters"
    if not text.isprintable():  # the rule the terminal display uses
        return "it contains line breaks, control, invisible or unusual space characters"
    return None


def original_claim_sha256(claim: Claim) -> str:
    """The claim file's content alone, without any supplement."""
    return _sha256(claim.to_json().encode("utf-8"))


class SupplementStore:
    """``inbox/amendments/<claim_id>.json``. The claim file is never touched.

    Only the host writes it, after the user has confirmed the exact text; no tool
    can. Each file is bound to its claim id and original content. Entries are
    only added; anything unexpected makes the claim unreadable.
    """

    def __init__(self, paths: Paths) -> None:
        self._paths = paths

    def _path(self, claim_id: str) -> Path:
        directory = contained_directory(self._paths, self._paths.amendments)
        return _resolve_inside(directory, f"{claim_id}.json")

    def load(self, claim: Claim) -> tuple[Supplement, ...]:
        """The supplements of an original claim, oldest first."""
        path = self._path(claim.id)
        try:
            content = read_json(path)
        except MissingFile:
            return ()
        invalid = CorruptFile(
            f"{claim.id}: the supplemental information file is not valid"
        )
        if not (
            isinstance(content, dict)
            and set(content) == {"claim_id", "original_claim_sha256", "entries"}
            and content["claim_id"] == claim.id
            and content["original_claim_sha256"] == original_claim_sha256(claim)
            and isinstance(content["entries"], list)
            and 0 < len(content["entries"]) <= MAX_SUPPLEMENTS
        ):
            raise invalid
        try:
            entries = tuple(Supplement.model_validate(e) for e in content["entries"])
        except ValidationError:
            raise invalid from None
        for number, entry in enumerate(entries, start=1):
            if entry.id != f"S{number}" or supplement_text_problem(entry.text):
                raise invalid
        return entries

    def add(
        self,
        claim_id: str,
        text: str,
        *,
        confirmed_at: str,
        decision_revision: int,
        session_id: str,
    ) -> Supplement:
        """Host only: store text the user has just confirmed, exactly as shown."""
        problem = supplement_text_problem(text)
        if problem is not None:
            raise StorageError(f"the information cannot be stored: {problem}")
        claim = ClaimStore(self._paths).load(claim_id)
        existing = claim.supplements
        if len(existing) >= MAX_SUPPLEMENTS:
            raise StorageError(f"a claim can hold {MAX_SUPPLEMENTS} supplements")
        if any(entry.text == text for entry in existing):
            raise StorageError("this information is already recorded")
        entry = Supplement(
            id=f"S{len(existing) + 1}",
            text=text,
            source="chat_user",
            verified=False,
            confirmed_at=confirmed_at,
            decision_revision=decision_revision,
            session_id=session_id,
        )
        content = {
            "claim_id": claim_id,
            "original_claim_sha256": original_claim_sha256(claim),
            "entries": [e.model_dump() for e in (*existing, entry)],
        }
        try:
            replace_file_atomically(
                self._path(claim_id),
                json.dumps(content, ensure_ascii=False, indent=2) + "\n",
            )
        except OSError as error:
            raise StorageError(
                f"{claim_id}: the information cannot be saved ({error.strerror})"
            ) from None
        return entry


# --- Decisions ----------------------------------------------------------------

_RECORD_NAME = re.compile(r"r([1-9][0-9]{0,5})\.json")


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def is_verified_record(record: object, claim_id: str) -> bool:
    """Whether a review record says its run was verified before publication.

    The stamp is written by the save gate. It is not signed: it protects against
    unfinished and failed runs, not against someone who edits local files.
    """
    if not isinstance(record, dict) or record.get("claim_id") != claim_id:
        return False
    stamp = record.get("verification")
    return (
        isinstance(stamp, dict)
        and stamp.get("status") == "verified"
        and isinstance(stamp.get("session_id"), str)
        and bool(stamp["session_id"])
    )


def _holds(path: Path, content: bytes) -> bool:
    try:
        return _retry_if_locked(path.read_bytes) == content
    except OSError:
        return False


class DecisionStore:
    """Current decisions in the outbox, with one internal record per revision.

    This class does not judge decisions; only the save gate should call ``write``.
    Paths are built from the claim id alone, so a caller cannot choose one.
    """

    def __init__(self, paths: Paths) -> None:
        self._paths = paths

    def _locations(self, claim_id: str) -> tuple[Path, Path]:
        """The deliverable file and the claim's record directory."""
        try:
            validate_claim_id(claim_id)
        except ValueError as error:
            raise StorageError(f"invalid claim id: {error}") from None
        outbox = contained_directory(self._paths, self._paths.outbox)
        reviews = contained_directory(self._paths, self._paths.reviews)
        return (
            _resolve_inside(outbox, f"{claim_id}.json"),
            _resolve_inside(reviews, claim_id),
        )

    def current_revision(self, claim_id: str) -> int:
        """Return 0 if nothing is saved.

        The deliverable is authoritative: if it differs from the latest record,
        for example after a crash, InconsistentDecision is raised.
        """
        deliverable, records = self._locations(claim_id)
        try:
            names = [p.name for p in records.iterdir()] if records.exists() else []
            content = (
                _retry_if_locked(deliverable.read_bytes)
                if deliverable.exists()
                else None
            )
        except OSError as error:
            raise StorageError(
                f"{claim_id}: decision cannot be read ({error.strerror})"
            ) from None
        matches = (_RECORD_NAME.fullmatch(name) for name in names)
        latest = max((int(m.group(1)) for m in matches if m), default=0)
        mismatch = InconsistentDecision(
            f"{claim_id}: the saved decision does not match its review record"
        )
        if latest == 0:
            if content is not None:
                raise mismatch
            return 0
        record = read_json(_resolve_inside(records, f"r{latest}.json"))
        if (
            content is None
            or not isinstance(record, dict)
            or record.get("deliverable_sha256") != _sha256(content)
        ):
            raise mismatch
        return latest

    def load_current(self, claim_id: str) -> tuple[int, Any, dict[str, Any]] | None:
        """Return (revision, deliverable, record), or None if nothing is saved.

        Raises InconsistentDecision or another StorageError, never a partial result.
        """
        revision = self.current_revision(claim_id)
        if revision == 0:
            return None
        deliverable, records = self._locations(claim_id)
        content = read_json(deliverable)
        record = read_json(_resolve_inside(records, f"r{revision}.json"))
        return revision, content, record

    def write(
        self,
        claim_id: str,
        deliverable_text: str,
        record: dict[str, Any],
        expected_revision: int,
    ) -> int:
        """Save the next revision: first its record, then the deliverable.

        Replacing the deliverable is the single commit point. Creating the record
        is exclusive, so of two writers expecting the same revision only one
        succeeds. If the deliverable was not replaced, the new record is removed
        and the previous decision stays as it was. If the process dies between the
        two writes, the mismatch is reported and blocks further saves.
        """
        changed = f"{claim_id}: the saved decision has changed"
        if self.current_revision(claim_id) != expected_revision:
            raise RevisionConflict(changed)
        deliverable, records = self._locations(claim_id)
        revision = expected_revision + 1
        content = {
            **record,
            "claim_id": claim_id,
            "revision": revision,
            "deliverable": deliverable_text,
            "deliverable_sha256": _sha256(deliverable_text.encode("utf-8")),
        }
        record_path = records / f"r{revision}.json"
        failed = f"{claim_id}: decision cannot be saved"
        try:
            create_file_atomically(
                record_path, json.dumps(content, ensure_ascii=False, indent=2) + "\n"
            )
        except FileExistsError:
            raise RevisionConflict(changed) from None
        except OSError as error:
            raise StorageError(f"{failed} ({error.strerror})") from None
        new = deliverable_text.encode("utf-8")
        # With identical text the outbox cannot show whether the replace happened;
        # removing the record is right either way, as the earlier one still matches.
        unchanged = _holds(deliverable, new)
        try:
            replace_file_atomically(deliverable, deliverable_text)
        except BaseException as error:
            if not unchanged and _holds(deliverable, new):
                # Failed after the commit: removing the record would leave the
                # new decision without one.
                if isinstance(error, OSError):
                    return revision
                raise
            try:
                _retry_if_locked(record_path.unlink)
            except OSError:
                pass  # The mismatch is reported before any later save.
            if isinstance(error, OSError):
                raise StorageError(f"{failed} ({error.strerror})") from None
            raise
        return revision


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
