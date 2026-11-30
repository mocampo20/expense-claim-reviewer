"""Command-line interface: submit, import, list, review and chat.

Only ``review`` and ``chat`` without ``--check`` call a model (see
``review_cli.py`` and ``chat_cli.py``).
"""

import argparse
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .config import Paths
from .models import (
    Claim,
    describe_errors,
    field_error,
    format_timestamp,
    generate_claim_id,
    normalize_name,
    review_warnings,
    validate_claim_id,
)
from .money import format_amount, parse_amount_text
from .storage import (
    ClaimConflict,
    ClaimStore,
    SaveResult,
    StorageError,
    load_employee_directory,
    load_reference_keys,
    read_json,
)
from .terminal import safe_text as _safe_text

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CANCELLED = 130

_ID_ATTEMPTS = 5


# --- Output -------------------------------------------------------------------


def _print_error(message: str) -> None:
    print(f"Error: {_safe_text(message)}", file=sys.stderr)


def _print_warnings(claim: Claim, paths: Paths) -> None:
    """Show the problems that the later review must resolve."""
    try:
        currencies = load_reference_keys(paths.fx_rates_file)
    except StorageError as error:
        print(f"  Warning: claim not checked for review problems ({error})")
        return
    for warning in review_warnings(claim, currencies):
        print(f"  Warning: {warning}")


# --- Employee check -----------------------------------------------------------


def _canonical_employee(name: str, directory: dict[str, str]) -> str:
    """Return the directory spelling of ``name``; refuse anyone not listed.

    The message names neither the input nor any employee.
    """
    key = normalize_name(name)
    if not key:
        raise ValueError("must not be blank")
    if key not in directory:
        raise ValueError("not in the employee directory")
    return directory[key]


# --- submit -------------------------------------------------------------------


def _ask(label: str, parse: Callable[[str], Any], field: str) -> Any:
    """Prompt until the answer is structurally valid."""
    while True:
        answer = input(f"{label}: ").strip()
        try:
            value = parse(answer)
        except ValueError as error:
            print(f"  Invalid: {error}")
            continue
        problem = field_error(field, value)
        if problem is None:
            return value
        print(f"  Invalid: {problem}")


def _parse_receipt(answer: str) -> str:
    choices = {"y": "attached", "yes": "attached", "n": "missing", "no": "missing"}
    if answer.lower() not in choices:
        raise ValueError("answer y or n")
    return choices[answer.lower()]


def _not_in_future(answer: str) -> str:
    today = datetime.now(timezone.utc).date().isoformat()
    # ISO dates compare correctly as text; malformed dates fail field validation.
    if field_error("expense_date", answer) is None and answer > today:
        raise ValueError("must not be in the future (UTC)")
    return answer


def _ask_for_claim_fields(directory: dict[str, str]) -> dict[str, Any]:
    return {
        "employee": _ask(
            "Employee name",
            lambda answer: _canonical_employee(answer, directory),
            "employee",
        ),
        "expense_date": _ask("Expense date (YYYY-MM-DD)", _not_in_future, "expense_date"),
        "category": _ask("Category (e.g. meals, travel, equipment)", str, "category"),
        "vendor": _ask("Vendor", str, "vendor"),
        "amount": _ask("Amount (e.g. 198.50)", parse_amount_text, "amount"),
        "currency": _ask("Currency code (e.g. USD)", str.upper, "currency"),
        "receipt": _ask("Receipt attached? (y/n)", _parse_receipt, "receipt"),
        "pre_approval": _ask(
            "Pre-approval number (optional, Enter to skip)",
            lambda answer: answer or None,
            "pre_approval",
        ),
        "description": _ask("Description", str, "description"),
    }


def _save_submission(store: ClaimStore, fields: dict[str, Any]) -> Claim:
    """Assign an id and timestamp and save; a colliding id is generated again."""
    for _ in range(_ID_ATTEMPTS):
        now = datetime.now(timezone.utc)
        claim = Claim.model_validate(
            {"id": generate_claim_id(now), "submitted_at": format_timestamp(now), **fields}
        )
        try:
            if store.save(claim) is SaveResult.CREATED:
                return claim
        except ClaimConflict:
            continue
    raise StorageError("could not generate an unused claim id")


def cmd_submit(paths: Paths) -> int:
    # Loaded first: without the directory no claim can be accepted.
    directory = load_employee_directory(paths.employees_file)
    print("New expense claim. Press Ctrl+C to cancel.")
    try:
        fields = _ask_for_claim_fields(directory)
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled. Nothing was saved.")
        return EXIT_CANCELLED
    try:
        claim = _save_submission(ClaimStore(paths), fields)
    except ValidationError as error:
        for message in describe_errors(error):
            _print_error(message)
        return EXIT_FAILURE
    print(f"Saved claim {claim.id} to inbox/{claim.id}.json")
    _print_warnings(claim, paths)
    return EXIT_OK


# --- import -------------------------------------------------------------------


def _label(item: Any, position: int) -> str:
    """Identify an imported item by its id when that id is usable."""
    if isinstance(item, dict):
        try:
            return validate_claim_id(item.get("id"))
        except ValueError:
            pass
    return f"item {position}"


def cmd_import(paths: Paths, file: Path) -> int:
    """Import each valid claim; invalid ones are reported without stopping."""
    content = read_json(file)
    items = content if isinstance(content, list) else [content]
    if not items:
        _print_error(f"{file.name}: contains no claims")
        return EXIT_FAILURE

    directory = load_employee_directory(paths.employees_file)
    store = ClaimStore(paths)
    counts = {SaveResult.CREATED: 0, SaveResult.UNCHANGED: 0}
    refused = 0
    for position, item in enumerate(items, start=1):
        try:
            claim = Claim.model_validate(item)
            try:
                employee = _canonical_employee(claim.employee, directory)
            except ValueError as error:
                refused += 1
                _print_error(f"{_label(item, position)}: refused (employee: {error})")
                continue
            claim = claim.model_copy(update={"employee": employee})
            result = store.save(claim)
        except ValidationError as error:
            refused += 1
            details = "; ".join(describe_errors(error))
            _print_error(f"{_label(item, position)}: refused ({details})")
            continue
        except StorageError as error:
            refused += 1
            _print_error(str(error))
            continue
        counts[result] += 1
        print(f"{claim.id}: {'imported' if result is SaveResult.CREATED else 'unchanged'}")
        _print_warnings(claim, paths)

    print(
        f"Imported {counts[SaveResult.CREATED]}, "
        f"unchanged {counts[SaveResult.UNCHANGED]}, refused {refused}."
    )
    return EXIT_FAILURE if refused else EXIT_OK


# --- list ---------------------------------------------------------------------


def cmd_list(paths: Paths) -> int:
    store = ClaimStore(paths)
    claims, problems = store.load_all()
    if claims:
        id_width = max(len(claim.id) for claim in claims)
        row = f"{{:<{id_width}}}  {{:<20}}  {{:<10}}  {{:>15}} {{:<8}}  {{}}"
        print(row.format("CLAIM", "EMPLOYEE", "DATE", "AMOUNT", "CURRENCY", "STATUS"))
        for claim in claims:
            print(
                row.format(
                    claim.id,
                    _safe_text(claim.employee, 20),
                    claim.expense_date.isoformat(),
                    format_amount(claim.amount),
                    _safe_text(claim.currency, 8),
                    store.review_status(claim.id),
                )
            )
    elif not problems:
        print("No claims in the inbox.")
    for problem in problems:
        _print_error(problem)
    return EXIT_FAILURE if problems else EXIT_OK


# --- Entry point --------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m expense_reviewer",
        description="Save expense claims and review them.",
    )
    parser.add_argument(
        "--runtime-dir",
        type=Path,
        default=Paths().runtime_dir,
        metavar="DIR",
        help="directory that holds inbox/ and outbox/ (default: the project folder); give it before the command",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("submit", help="enter a claim interactively")
    importer = commands.add_parser("import", help="import a claim or a list of claims")
    importer.add_argument("file", type=Path, metavar="FILE", help="JSON file to import")
    commands.add_parser("list", help="show saved claims and their review status")
    reviewer = commands.add_parser(
        "review",
        help="run the agent on one claim (live: sends data to the API, can cost money)",
    )
    reviewer.add_argument("claim_id", metavar="CLAIM_ID")
    reviewer.add_argument(
        "--check",
        action="store_true",
        help="offline configuration check only; makes no model request",
    )
    chatter = commands.add_parser(
        "chat",
        help="ask follow-up questions about a reviewed claim (live: can cost money)",
    )
    chatter.add_argument("claim_id", metavar="CLAIM_ID")
    chatter.add_argument(
        "--check",
        action="store_true",
        help="offline check that the session could be resumed; writes no record "
        "and makes no model request",
    )
    chatter.add_argument(
        "--adopt-review-session",
        action="store_true",
        help="rebuild a missing, invalid or outdated session record from the "
        "current verified review, if its transcript is still here",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    # A console code page such as cp1252 cannot show every character in a claim.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    args = _build_parser().parse_args(argv)
    paths = Paths(runtime_dir=args.runtime_dir)
    try:
        if args.command == "submit":
            return cmd_submit(paths)
        if args.command == "import":
            return cmd_import(paths, args.file)
        if args.command == "review":
            # Imported here so that intake never loads the SDK.
            from .review_cli import review

            return review(paths, args.claim_id, check=args.check)
        if args.command == "chat":
            from .chat_cli import chat

            return chat(
                paths,
                args.claim_id,
                check=args.check,
                adopt=args.adopt_review_session,
            )
        return cmd_list(paths)
    except StorageError as error:
        _print_error(str(error))
        return EXIT_FAILURE
