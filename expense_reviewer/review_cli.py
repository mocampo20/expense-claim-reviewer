"""The ``review`` command: checks, the live run and what is shown afterwards.

Imported only when the command is used, so the intake commands load no SDK.

The decision shown is read back from the published file, never taken from what the
model said. For any other ending nothing from the proposal is shown.
"""

import asyncio
import contextlib
import os
import signal
import sys
import threading
from collections.abc import Iterator
from decimal import Decimal

from . import config
from .agent import (
    CancelRequest,
    ReviewOutcome,
    RunStatus,
    check_configuration,
    run_review,
)
from .config import ConfigError, Paths, ReviewSettings
from .models import validate_claim_id
from .money import format_amount
from .review_context import ReviewContext
from .save_gate import GateError
from .storage import ClaimStore, DecisionStore, StorageError
from .terminal import safe_text
from .tool_errors import ToolFailure

EXIT_OK = 0
EXIT_FAILURE = 1  # unexpected failure; 2 is a usage error
EXIT_CONFIG = 3
EXIT_CLAIM = 4
EXIT_NO_DECISION = 5
EXIT_UNVERIFIED = 6
EXIT_LIMIT = 7
EXIT_TIMEOUT = 8
EXIT_SDK = 9
EXIT_NOT_PUBLISHED = 10
EXIT_WITHHELD = 11
EXIT_SESSION = 12  # no session may be resumed, or it could not be saved
EXIT_CANCELLED = 130

EXIT_CODES = {
    RunStatus.PUBLISHED: EXIT_OK,
    RunStatus.NO_DECISION: EXIT_NO_DECISION,
    RunStatus.UNVERIFIED: EXIT_UNVERIFIED,
    RunStatus.LIMIT_REACHED: EXIT_LIMIT,
    RunStatus.TIMED_OUT: EXIT_TIMEOUT,
    RunStatus.SDK_ERROR: EXIT_SDK,
    RunStatus.NOT_PUBLISHED: EXIT_NOT_PUBLISHED,
    RunStatus.CANCELLED: EXIT_CANCELLED,
    RunStatus.ANSWERED: EXIT_OK,
    RunStatus.ANSWER_WITHHELD: EXIT_WITHHELD,
}

# Replaced in tests so that no test can start the Claude CLI.
transport_factory = lambda: None  # noqa: E731


def _error(message: str) -> None:
    print(f"Error: {safe_text(message)}", file=sys.stderr)


def _status_line(paths: Paths, claim_id: str) -> str:
    return f"Claim status now: {ClaimStore(paths).review_status(claim_id)}"


@contextlib.contextmanager
def ctrl_c(cancel: CancelRequest) -> Iterator[None]:
    """First Ctrl+C cancels the run cleanly; a second one forces an exit."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def say(text: str) -> None:
        # os.write: print() is not safe if the signal interrupts another print.
        with contextlib.suppress(OSError, ValueError):
            os.write(2, f"\n{text}\n".encode("ascii"))

    def handle(_signum, _frame) -> None:
        if cancel.committing:
            say("A verified decision is being written; it is too late to cancel.")
        elif not cancel.requested:
            say("Cancelling; nothing will be published. Press Ctrl+C again to force.")
            cancel.cancel()
        else:
            raise KeyboardInterrupt

    previous = signal.signal(signal.SIGINT, handle)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def _print_settings(context: ReviewContext, settings: ReviewSettings) -> None:
    print(f"  Claim:             {context.claim_id}")
    print(f"  Model:             {settings.model}")
    print(f"  Turn limit:        {settings.max_turns}")
    print(f"  Budget limit:      USD {settings.max_budget_usd} (estimated by the CLI)")
    print(f"  Time limit:        {settings.timeout_seconds} seconds")
    if context.expected_revision:
        print(
            f"  Existing decision: revision {context.expected_revision}; it is "
            "replaced only if this run is verified"
        )
    else:
        print("  Existing decision: none")


def _check(context: ReviewContext, settings: ReviewSettings) -> int:
    options = check_configuration(context, settings)
    print("OFFLINE CHECK. This is not a review. No client was created, no process")
    print("was started and no model request was made.")
    _print_settings(context, settings)
    print("  API key:           present and well formed (not shown, not tested)")
    print(f"  Allowed tools:     {len(options.allowed_tools)} (no built-in tools)")
    print(f"  MCP servers:       {', '.join(sorted(options.mcp_servers))} (not started)")
    print("Configuration check passed. It does not show that the key or model works,")
    print("or that a live review would succeed.")
    return EXIT_OK


def print_usage(outcome: ReviewOutcome) -> None:
    print("\nExecution metadata, as reported by the SDK:")
    usage = outcome.usage
    if usage is None:
        print("  not reported (no single result message). A request that was sent")
        print("  may still have been billed.")
        return

    def shown(value: object) -> str:
        return "not reported" if value is None else str(value)

    cost = usage.total_cost_usd
    print(f"  Session:        {outcome.report.session_id}")
    print(f"  Turns:          {shown(usage.num_turns)}")
    print(f"  Duration (ms):  {shown(usage.duration_ms)}")
    print(f"  API time (ms):  {shown(usage.duration_api_ms)}")
    print(
        "  Estimated cost: "
        + ("not reported" if cost is None else f"USD {cost:.4f}")
    )
    if usage.tokens:
        for name, count in usage.tokens:
            print(f"  {name}: {count}")
    else:
        print("  Token counts:   not reported")


def print_decision(paths: Paths, claim_id: str, outcome: ReviewOutcome) -> int:
    try:
        current = DecisionStore(paths).load_current(claim_id)
        revision, decision, _ = current
        if revision != outcome.published.revision:
            raise StorageError("another revision is current")
        amount = format_amount(Decimal(decision["approved_amount_usd"]))
        print(f"\nREVIEWED. Verified decision published (revision {revision}).")
        print("It is a recommendation: nothing has been paid or sent.")
        print(f"  Decision:        {decision['decision']}")
        print(f"  Approved amount: USD {amount}")
        print(f"  Escalate to:     {decision['escalate_to']}")
        if "escalation_reason" in decision:
            print(f"  Reason:          {safe_text(decision['escalation_reason'])}")
        print(f"  Flags:           {', '.join(decision['flags']) or 'none'}")
        print(f"  Policy refs:     {', '.join(decision['policy_refs']) or 'none'}")
        print("\nDraft reply to the employee (read it before sending):")
        for line in decision["reply_to_employee"].splitlines():
            print(f"  | {safe_text(line)}")
    except (StorageError, OSError, TypeError, KeyError, ValueError, ArithmeticError):
        _error("the published decision cannot be read back; inspect the files")
        return EXIT_FAILURE
    if outcome.published.reviewer_warnings:
        print("\nFor the finance reviewer only, not for the employee:")
        for warning in outcome.published.reviewer_warnings:
            print(f"  - {safe_text(warning)}")
    if "AUDIT_FAILED_AFTER_PUBLICATION" in outcome.details:
        _error("the decision was published, but the audit log could not record it")
    return EXIT_OK


def _print_failure(paths: Paths, claim_id: str, outcome: ReviewOutcome) -> None:
    print(f"\nNOT REVIEWED: {outcome.status.value}.")
    for detail in outcome.details:
        print(f"  {safe_text(detail)}")
    if outcome.report.problems:
        print(f"  Verification codes: {', '.join(outcome.report.problems)}")
    for line in outcome.report.init_diagnostics:
        print(f"  Init diagnostic: {safe_text(line)}")
    print("This run published no decision. Any earlier decision file is unchanged.")
    print(_status_line(paths, claim_id))
    print("Nothing was retried.")


def _print_session(claim_id: str, outcome: ReviewOutcome) -> None:
    if outcome.session_problem is None:
        print("\nFollow-up session saved. To ask about this decision (live):")
        print(f"  python -m expense_reviewer chat {claim_id}")
    else:  # the decision stands; only follow-ups are affected
        print(f"\nFollow-ups are NOT available: {outcome.session_problem}.")


def review(paths: Paths, claim_id: str, *, check: bool) -> int:
    # Everything up to run_review happens before the SDK is started.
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
        context = ReviewContext.start(paths, claim_id)
    except ToolFailure as failure:
        _error(f"{claim_id}: {failure.message}")
        return EXIT_CLAIM
    except GateError as error:
        _error(f"{claim_id}: {error.code}: {'; '.join(error.messages)}")
        print("Resolve the saved decision before reviewing again.", file=sys.stderr)
        return EXIT_CLAIM

    try:
        if check:
            return _check(context, settings)
        check_configuration(context, settings)  # all of it, before anything starts
        print("LIVE REVIEW. Claim data is sent to the Claude API; this can cost money.")
        _print_settings(context, settings)
        print("\nTool trace (as reported by the SDK; verified after the run):")
        cancel = CancelRequest()
        with ctrl_c(cancel):
            outcome = asyncio.run(
                run_review(
                    context,
                    settings,
                    transport=transport_factory(),
                    show=print,
                    cancel=cancel,
                )
            )
    except ConfigError as error:
        _error(f"configuration: {error}")
        return EXIT_CONFIG
    except KeyboardInterrupt:
        _error("interrupted")
        print(_status_line(paths, claim_id))
        return EXIT_CANCELLED
    except Exception as error:  # the type only: the text may hold private data
        _error(f"the review stopped unexpectedly ({type(error).__name__})")
        print(_status_line(paths, claim_id))
        return EXIT_FAILURE

    if outcome.reviewed:
        code = print_decision(paths, claim_id, outcome)
        _print_session(claim_id, outcome)
    else:
        _print_failure(paths, claim_id, outcome)
        code = EXIT_CODES[outcome.status]
    print_usage(outcome)
    return code
