"""The ``chat`` command: follow-up conversation about one reviewed claim.

Imported only when the command is used, so the intake commands load no SDK.

Only this module records supplemental information, and only after the user has
seen the exact text and typed ``yes``. No agent tool can write it.
"""

import asyncio
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

from . import config, review_cli, sessions
from .agent import ReviewOutcome, RunStatus, check_configuration, run_follow_up
from .config import ConfigError, Paths, ReviewSettings
from .models import format_timestamp, validate_claim_id
from .money import format_amount
from .prompts import MAX_QUESTION_LENGTH
from .review_cli import (
    EXIT_CANCELLED,
    EXIT_CLAIM,
    EXIT_CODES,
    EXIT_CONFIG,
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_SESSION,
)
from .review_context import ReviewContext, TurnMode
from .save_gate import GateError
from .storage import (
    ClaimStore,
    DecisionStore,
    StorageError,
    SupplementStore,
    supplement_text_problem,
)
from .terminal import safe_text
from .tool_errors import ToolFailure

HELP = """Commands:
  <question>      ask about the claim (live; cannot change the decision)
  /add <text>     record new information after you confirm it (offline)
  /reevaluate     review again with the recorded information (live)
  /status         show the saved decision, recorded information and cost (offline)
  /help           show these commands
  /exit           leave the chat (or press Ctrl+C or Ctrl+Z, Enter)"""


class _Stop(Exception):
    """The chat cannot go on."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _error(message: str) -> None:
    print(f"Error: {safe_text(message)}", file=sys.stderr)


def _session_error(error: sessions.SessionError) -> None:
    _error(f"session: {error.code}: {error.message}")
    print(safe_text(error.hint), file=sys.stderr)
    print("No new session was started and nothing was sent.", file=sys.stderr)


def _decision_line(paths: Paths, claim_id: str) -> str:
    """The saved decision, read from its file and never from model text."""
    try:
        revision, decision, _ = DecisionStore(paths).load_current(claim_id)
        amount = format_amount(Decimal(decision["approved_amount_usd"]))
        return (
            f"revision {revision}: {decision['decision']}, approved USD {amount}, "
            f"escalate to {decision['escalate_to']}"
        )
    except (StorageError, OSError, TypeError, KeyError, ValueError, ArithmeticError):
        return "cannot be read; inspect the files"


def _cost_line(record: sessions.SessionRecord) -> str:
    line = (
        f"USD {record.reported_cost_usd:.4f} (sum of the SDK's estimates; not an "
        "invoice)"
    )
    if record.turns_without_cost:
        line += f"; {record.turns_without_cost} turn(s) reported no cost"
    return line


# --- Free commands ------------------------------------------------------------


def _status(paths: Paths, session: sessions.OpenSession) -> None:
    record = session.record
    print(f"  Saved decision:  {_decision_line(paths, record.claim_id)}")
    print(f"  Session:         {record.session_id}")
    print(f"  Started by:      {record.origin} {record.origin_session_id}")
    print(f"  Verified turns:  {len(record.turns)}")
    print(f"  Session cost:    {_cost_line(record)}")
    entries = session.claim.supplements
    if not entries:
        print("  Added information: none")
    for entry in entries:
        print(
            f"  {entry.id} (unverified, chat user, {entry.confirmed_at}): "
            f"{safe_text(entry.text)}"
        )
    if session.claim_changed_since_decision:
        print("  The saved decision does NOT reflect all of this. See /reevaluate.")


def _add(paths: Paths, session: sessions.OpenSession, text: str) -> None:
    claim_id = session.record.claim_id
    problem = supplement_text_problem(text)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    if problem is None:
        try:
            text.encode(encoding)
        except (UnicodeError, LookupError):
            problem = "this console cannot display all of its characters"
    if problem is not None:
        print(f"Not recorded: {problem}. Usage: /add <one line of text>")
        return
    print(f"Information to record for {claim_id}, exactly as shown between the quotes:")
    print(f'  "{text}"')
    print("It will be stored as an UNVERIFIED statement by the chat user. It does not")
    print("attach a receipt, grant a pre-approval or change any claim field. A cited")
    print("pre-approval is still checked against the employee record. It cannot be")
    print("edited or removed, and later live turns send it to the Claude API.")
    try:
        answer = input("Type yes to record it: ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
        print()
    if answer.strip() != "yes":
        print("Not recorded.")
        return
    try:
        entry = SupplementStore(paths).add(
            claim_id,
            text,
            confirmed_at=format_timestamp(datetime.now(timezone.utc)),
            decision_revision=session.revision,
            session_id=session.record.session_id,
        )
    except StorageError as error:
        _error(str(error))
        return
    print(f"Recorded as {entry.id}. The saved decision is unchanged.")
    print("Type /reevaluate to review the claim again (live; can cost money).")


# --- Live turns ---------------------------------------------------------------


def _print_outcome(paths: Paths, claim_id: str, outcome: ReviewOutcome) -> int:
    code = EXIT_CODES[outcome.status]
    if outcome.status is RunStatus.ANSWERED:
        print("\nAnswer (model text: it passed the wording checks; its statements")
        print("are not verified. The saved decision below is the record):")
        for line in outcome.answer.splitlines():
            print(f"  | {safe_text(line)}")
        print(f"\nNo decision changed. Saved {_decision_line(paths, claim_id)}")
    elif outcome.status is RunStatus.PUBLISHED:
        code = review_cli.print_decision(paths, claim_id, outcome)
    else:
        print(f"\nTURN NOT COMPLETED: {outcome.status.value}.")
        for detail in outcome.details:
            print(f"  {safe_text(detail)}")
        if outcome.report.problems:
            print(f"  Verification codes: {', '.join(outcome.report.problems)}")
        for line in outcome.report.init_diagnostics:
            print(f"  Init diagnostic: {safe_text(line)}")
        print("This turn published no decision. The earlier verified decision stands:")
        print(f"  {_decision_line(paths, claim_id)}")
        print("The session was not advanced: the next turn resumes the last verified")
        print("one. No new session replaced it. Nothing was retried.")
    if outcome.session_problem:
        _error(
            f"the decision was published, but the session was not saved "
            f"({outcome.session_problem}); see --adopt-review-session"
        )
        code = EXIT_SESSION
    return code


def _live_turn(
    paths: Paths,
    claim_id: str,
    settings: ReviewSettings,
    mode: TurnMode,
    question: str | None,
) -> int:
    """One resumed query with its own context, limits and evidence."""
    try:
        context = ReviewContext.start(paths, claim_id, mode=mode)
    except (ToolFailure, GateError) as error:
        _error(f"{claim_id}: {getattr(error, 'code', 'CLAIM_UNUSABLE')}")
        raise _Stop(EXIT_CLAIM) from None
    print("\nTool trace (as reported by the SDK; verified after the turn):")
    cancel = review_cli.CancelRequest()
    try:
        with review_cli.ctrl_c(cancel):
            outcome = asyncio.run(
                run_follow_up(
                    context,
                    settings,
                    question=question,
                    transport=review_cli.transport_factory(),
                    show=print,
                    cancel=cancel,
                )
            )
    except sessions.SessionError as error:
        _session_error(error)
        if error.code == "NOTHING_NEW":
            return EXIT_OK
        raise _Stop(EXIT_SESSION) from None
    code = _print_outcome(paths, claim_id, outcome)
    review_cli.print_usage(outcome)
    try:
        record = sessions.load_record(paths, claim_id)
        print(f"  Session cost so far: {_cost_line(record)}")
    except sessions.SessionError:
        pass  # the next command reports it
    return code


# --- The command --------------------------------------------------------------


def _loop(paths: Paths, claim_id: str, settings: ReviewSettings) -> int:
    code = EXIT_OK  # of the last live turn
    while True:
        try:
            line = input("\nchat> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nChat ended.")
            return code
        if not line:
            continue
        command, _, rest = line.partition(" ")
        if command in ("/exit", "/quit"):
            print("Chat ended.")
            return code
        if command == "/help":
            print(HELP)
            continue
        if command.startswith("/") and command not in (
            "/add", "/reevaluate", "/status"
        ):
            print("Unknown command; nothing was sent. Type /help.")
            continue
        if command in ("/reevaluate", "/status") and rest.strip():
            print(f"{command} takes no text; nothing was sent.")
            continue
        if not command.startswith("/") and len(line) > MAX_QUESTION_LENGTH:
            print(f"Too long (over {MAX_QUESTION_LENGTH} characters); nothing was sent.")
            continue
        try:
            # Checked again every time: files may have changed since the last turn.
            session = sessions.open_session(paths, claim_id, settings)
        except sessions.SessionError as error:
            _session_error(error)
            return EXIT_SESSION
        if command == "/status":
            _status(paths, session)
        elif command == "/add":
            _add(paths, session, rest.strip())
        elif command == "/reevaluate":
            if not session.claim_changed_since_decision:
                print("The saved decision already reflects all recorded information.")
                print("Record new information with /add first. Nothing was sent.")
                continue
            code = _live_turn(paths, claim_id, settings, TurnMode.REEVALUATION, None)
        else:
            code = _live_turn(paths, claim_id, settings, TurnMode.QUESTION, line)


def _open(
    paths: Paths, claim_id: str, settings: ReviewSettings, *, check: bool, adopt: bool
) -> tuple[sessions.SessionRecord, sessions.OpenSession | None]:
    """The session to chat in. With ``check`` nothing is written."""
    if adopt:
        record = sessions.adopt_review_session(
            paths, claim_id, settings, write=not check
        )
        verb = "can be adopted" if check else "was adopted"
        print(f"The session of the verified review {verb}: {record.session_id}")
        print("It was rebuilt from the review record of the current decision. The")
        print("transcript's earlier digest is unknown, and later turns, if any, are")
        print("not part of this conversation.")
        if check:
            return record, None
    session = sessions.open_session(paths, claim_id, settings)
    return session.record, session


def chat(paths: Paths, claim_id: str, *, check: bool, adopt: bool) -> int:
    try:
        validate_claim_id(claim_id)
    except ValueError as error:
        _error(f"invalid claim id: {error}")
        return EXIT_CLAIM
    try:
        settings = config.load_settings(os.environ, env_file=config.ENV_FILE)
        config.require_no_conflicting_variables(os.environ)
    except ConfigError as error:
        _error(f"configuration: {error}")
        return EXIT_CONFIG
    try:
        record, session = _open(paths, claim_id, settings, check=check, adopt=adopt)
        context = ReviewContext.start(paths, claim_id, mode=TurnMode.QUESTION)
        options = check_configuration(context, settings, resume=record.session_id)
        if check:
            print("OFFLINE CHECK. No client was created, no process was started and no")
            print("model request was made.")
            print(f"  Claim:           {claim_id}")
            print(f"  Session:         {record.session_id}")
            print(f"  Decision:        {_decision_line(paths, claim_id)}")
            print("  Transcript:      present, readable and of this claim")
            print(f"  Allowed tools:   {len(options.allowed_tools)} (no built-in tools)")
            print("The local preconditions of a resume are met. This does not show that")
            print("the CLI can resume the session, or that the key or model works.")
            return EXIT_OK
        print(f"LIVE CHAT about {claim_id}. Each question and each /reevaluate sends")
        print("data to the Claude API and can consume API credits.")
        print(f"  Model:           {settings.model}")
        print(
            f"  Limits per turn: {settings.max_turns} turns, USD "
            f"{settings.max_budget_usd}, {settings.timeout_seconds} seconds"
        )
        print("  There is no total limit for the whole chat.")
        _status(paths, session)
        print(HELP)
        return _loop(paths, claim_id, settings)
    except _Stop as stop:
        return stop.code
    except sessions.SessionError as error:
        _session_error(error)
        return EXIT_SESSION
    except ToolFailure as failure:
        _error(f"{claim_id}: {failure.message}")
        return EXIT_CLAIM
    except GateError as error:
        _error(f"{claim_id}: {error.code}: {'; '.join(error.messages)}")
        return EXIT_CLAIM
    except ConfigError as error:
        _error(f"configuration: {error}")
        return EXIT_CONFIG
    except KeyboardInterrupt:
        _error("interrupted")
        print(ClaimStore(paths).review_status(claim_id))
        return EXIT_CANCELLED
    except Exception as error:  # the type only: the text may hold private data
        _error(f"the chat stopped unexpectedly ({type(error).__name__})")
        return EXIT_FAILURE
