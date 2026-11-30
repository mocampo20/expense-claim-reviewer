"""The agent: SDK options, the review loop and follow-up turns (sections 4.5, 8).

``build_options`` and ``check_configuration`` only build and check configuration.
They start nothing and make no request. ``run_review`` and ``run_follow_up`` are
the only functions that connect to the model.

The loop chooses no tool and fixes no order: the model does, within the
allow-list. The host watches the messages, enforces the limits, and publishes the
model's accepted proposal only after the whole run has been verified.

How the CLI treats these options at run time is not proven by building them; see
the live-verification list in ``docs/architecture.md`` section 12.
"""

import asyncio
import json
import math
import os
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

import anyio
import claude_agent_sdk
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ProcessError,
    ResultError,
    ResultMessage,
    Transport,
)

from . import sessions
from .config import (
    API_KEY_VARIABLE,
    ConfigError,
    ReviewSettings,
    require_no_conflicting_variables,
)
from .hooks import ALLOWED_TOOLS, ReviewHooks
from .inbox_server import SERVER_NAME as INBOX_SERVER_NAME
from .inbox_server import stdio_config
from .policy_index import load_policy_index
from .prompts import (
    CHAT_SYSTEM_PROMPT,
    MAX_QUESTION_LENGTH,
    SYSTEM_PROMPT,
    question_prompt,
    reevaluation_prompt,
    review_prompt,
)
from .records import load_records
from .review_context import REVIEW_SERVER_NAME, ReviewContext, TurnMode
from .review_server import build_review_server
from .save_gate import GateError, SavedDecision
from .sdk_evidence import RunMonitor, RunReport
from .storage import StorageError, contained_directory
from .trace import ToolTrace
from .validators import check_hard_stops

PERMISSION_MODE = "dontAsk"

# ``tools=[]`` already removes every built-in; this is a second, named barrier.
DISALLOWED_TOOLS: tuple[str, ...] = (
    "Agent",
    "AskUserQuestion",
    "Bash",
    "BashOutput",
    "Edit",
    "EnterPlanMode",
    "ExitPlanMode",
    "Glob",
    "Grep",
    "KillShell",
    "ListMcpResourcesTool",
    "MultiEdit",
    "NotebookEdit",
    "PowerShell",
    "Read",
    "ReadMcpResourceTool",
    "Skill",
    "SlashCommand",
    "Task",
    "TodoWrite",
    "ToolSearch",
    "WebFetch",
    "WebSearch",
    "Write",
)

# Switches for the CLI process. Each name occurs in the bundled CLI 2.1.332, but
# their effect is unverified. None of them is the only barrier to anything.
CLI_SWITCHES: Mapping[str, str] = {
    # Give stdio MCP servers an allow-listed environment, not the whole one.
    "CLAUDE_CODE_MCP_ALLOWLIST_ENV": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    "ENABLE_TOOL_SEARCH": "false",
    # A failed API request ends the run; a person decides whether to run again.
    "CLAUDE_CODE_MAX_RETRIES": "0",
    "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1",
}

# The CLI has plugins built into it. They load without any user or project
# configuration, so ``setting_sources=[]``, ``plugins=[]`` and our own Claude
# directory do not remove them, and some are on by default. These are the names
# in the built-in list of CLI 2.1.332 (read from the binary, not observed in a
# run), except ``cc-plugin-sec-default`` and ``cc-plugin-hipaa-default``: only
# managed policy controls those two, and we do not try to override it.
DISABLED_BUILTIN_PLUGINS: tuple[str, ...] = (
    "cc-plugin-agents-md",
    "cc-plugin-telemetry",
    "cc-plugin-privacy",
    "cc-plugin-plugin-authoring",
    "cc-plugin-mods-guide",
    "cc-plugin-tips",
    "cc-plugin-mermaid",
    "cc-plugin-responsive-mode",
    "cc-plugin-diff",
    "cc-plugin-promos",
    "cc-plugin-you-should-know",
    "cc-plugin-easel",
    "claude-platform",
)

# The only settings passed to the CLI (``--settings``). They can only turn things
# off. This asks the CLI not to load them; ``check_init`` still requires that the
# CLI report no plugin at all.
CLI_SETTINGS = json.dumps(
    {"enabledPlugins": {f"{n}@builtin": False for n in DISABLED_BUILTIN_PLUGINS}},
    separators=(",", ":"),
)


def discard_cli_diagnostics(_line: str) -> None:
    """Keep the CLI's stderr off the console: it is unsanitized text.

    With no callback the SDK lets the child write straight to our stderr.
    """


def bundled_cli() -> Path:
    """The CLI shipped with the pinned SDK.

    Naming it stops the SDK from falling back to another installation, such as the
    Claude Code the developer uses.
    """
    name = "claude.exe" if os.name == "nt" else "claude"
    return Path(claude_agent_sdk.__file__).resolve().parent / "_bundled" / name


def prepare_directories(context: ReviewContext) -> tuple[Path, Path]:
    """Create the empty working directory and the app's Claude directory."""
    paths = context.paths
    try:
        workspace = contained_directory(paths, paths.workspace)
        config_directory = contained_directory(paths, paths.claude_config)
        workspace.mkdir(parents=True, exist_ok=True)
        config_directory.mkdir(parents=True, exist_ok=True)
        # The CLI and the stdio server start here, so a file could be read by the
        # agent or shadow a Python module.
        if any(workspace.iterdir()):
            raise ConfigError("the agent working directory must be empty")
    except (OSError, StorageError):
        raise ConfigError("the agent directories cannot be prepared") from None
    return workspace, config_directory


def build_options(
    settings: ReviewSettings,
    hooks: ReviewHooks,
    *,
    environ: Mapping[str, str] | None = None,
    resume: str | None = None,
) -> ClaudeAgentOptions:
    """The options for the query that ``hooks`` is bound to.

    ``environ`` is the environment the CLI will inherit; by default this
    process's own. ``resume`` is the verified session a follow-up continues: the
    SDK forks it into the context's own new session id. Every other safeguard is
    built again from the current settings; nothing comes from the old session.
    Raises ConfigError rather than build anything unsafe.
    """
    require_no_conflicting_variables(os.environ if environ is None else environ)
    context = hooks.context
    try:
        if str(uuid.UUID(context.session_id)) != context.session_id:
            raise ValueError
    except ValueError:
        raise ConfigError("the review session id must be a UUID") from None
    cli = bundled_cli()
    if not cli.is_file():
        raise ConfigError("the CLI bundled with the Agent SDK is missing")
    workspace, config_directory = prepare_directories(context)

    options = ClaudeAgentOptions(
        model=settings.model,
        system_prompt=SYSTEM_PROMPT if resume is None else CHAT_SYSTEM_PROMPT,
        # Capabilities: no built-in tool, our two servers, our nine tools.
        tools=[],
        allowed_tools=list(ALLOWED_TOOLS),
        disallowed_tools=list(DISALLOWED_TOOLS),
        permission_mode=PERMISSION_MODE,
        mcp_servers={
            INBOX_SERVER_NAME: stdio_config(context.paths, context.claim_id),
            REVIEW_SERVER_NAME: build_review_server(context),
        },
        strict_mcp_config=True,
        # Nothing from the user's or a project's configuration.
        setting_sources=[],
        settings=CLI_SETTINGS,
        skills=[],
        plugins=[],
        add_dirs=[],
        extra_args={},
        verbatim_prompts=True,
        hooks=hooks.matchers(),
        stderr=discard_cli_diagnostics,
        max_turns=settings.max_turns,
        max_budget_usd=float(settings.max_budget_usd),
        session_id=context.session_id,
        resume=resume,
        fork_session=resume is not None,
        cwd=str(workspace),
        cli_path=str(cli),
        # Merged over the inherited environment. Never on the command line.
        env={
            **CLI_SWITCHES,
            "CLAUDE_CONFIG_DIR": str(config_directory),
            API_KEY_VARIABLE: settings.api_key,
        },
    )
    validate_options(options, settings, hooks, resume=resume)
    return options


def _is_session_id(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def validate_options(
    options: ClaudeAgentOptions,
    settings: ReviewSettings,
    hooks: ReviewHooks,
    *,
    resume: str | None = None,
) -> None:
    """Raise ConfigError unless the options still have every safeguard.

    Call it again on anything that copies or changes the options.
    """
    context = hooks.context
    servers = options.mcp_servers if isinstance(options.mcp_servers, dict) else {}
    review = servers.get(REVIEW_SERVER_NAME)
    registered = options.hooks or {}
    expected_hooks = hooks.matchers()
    checks = {
        "model": options.model == settings.model and options.fallback_model is None,
        "authentication": options.env.get(API_KEY_VARIABLE) == settings.api_key,
        "max_turns": type(options.max_turns) is int
        and options.max_turns == settings.max_turns,
        "max_budget_usd": options.max_budget_usd == float(settings.max_budget_usd),
        "tools": options.tools == [],
        "allowed_tools": options.allowed_tools == list(ALLOWED_TOOLS),
        "disallowed_tools": set(DISALLOWED_TOOLS) <= set(options.disallowed_tools),
        "permission_mode": options.permission_mode == PERMISSION_MODE,
        "permission bypass": options.can_use_tool is None
        and options.permission_prompt_tool_name is None
        and options.sandbox is None
        and options.extra_args == {},
        # Exactly ours: any other settings could add permissions, hooks or plugins.
        "settings": options.settings == CLI_SETTINGS,
        "mcp_servers": set(servers) == {INBOX_SERVER_NAME, REVIEW_SERVER_NAME}
        and servers.get(INBOX_SERVER_NAME)
        == stdio_config(context.paths, context.claim_id)
        and isinstance(review, dict)
        and review.get("type") == "sdk",
        "strict_mcp_config": options.strict_mcp_config is True,
        "inheritance": options.setting_sources == []
        and options.skills == []
        and not options.plugins
        and not options.agents
        and not options.add_dirs,
        "prompts": options.system_prompt
        == (SYSTEM_PROMPT if resume is None else CHAT_SYSTEM_PROMPT)
        and options.verbatim_prompts is True,
        # A review starts fresh; only a follow-up context resumes.
        "turn mode": (context.mode is TurnMode.REVIEW) == (resume is None),
        "diagnostics": options.stderr is discard_cli_diagnostics,
        # Compared as bound methods: every callback, matcher and failure policy.
        "hooks": registered == expected_hooks,
        "session": options.session_id == context.session_id
        and options.resume == resume
        and (resume is None or (_is_session_id(resume) and resume != options.session_id))
        and options.fork_session is (resume is not None)
        and options.continue_conversation is False
        and options.resume_session_at is None
        and options.session_store is None,
        "directories": options.cwd == str(context.paths.workspace.resolve())
        and options.env.get("CLAUDE_CONFIG_DIR")
        == str(context.paths.claude_config.resolve()),
        "cli_path": options.cli_path == str(bundled_cli()),
        "environment": set(options.env)
        == {*CLI_SWITCHES, "CLAUDE_CONFIG_DIR", API_KEY_VARIABLE}
        and all(options.env.get(k) == v for k, v in CLI_SWITCHES.items()),
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise ConfigError(f"unsafe agent options: {', '.join(failed)}")


# --- The review loop ----------------------------------------------------------

# After stopping a run: how long to wait for the CLI to confirm and report usage.
WIND_DOWN_SECONDS = 5.0

_TURN_LIMIT_SUBTYPE = "error_max_turns"
_BUDGET_LIMIT_SUBTYPE = "error_max_budget_usd"
_TOKEN_COUNTS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
# The only shape in which a word reported by the CLI is passed on.
_REPORTED_WORD = re.compile(r"[a-z][a-z_]{0,59}")


class RunStatus(Enum):
    PUBLISHED = "published"
    NOT_PUBLISHED = "verified, but the decision could not be published"
    NO_DECISION = "the agent ended without an accepted decision"
    UNVERIFIED = "the run could not be verified"
    LIMIT_REACHED = "a turn or budget limit was reached"
    SDK_ERROR = "the SDK, the CLI or the API reported a failure"
    TIMED_OUT = "the wall-clock limit was reached"
    CANCELLED = "the review was cancelled"
    ANSWERED = "the follow-up question was answered; no decision changed"
    ANSWER_WITHHELD = "the verified turn has no answer that may be shown"


class CancelRequest:
    """Lets the host cancel a run, for example from a Ctrl+C handler."""

    def __init__(self) -> None:
        self.requested = False
        # True while a verified decision is being written; too late to cancel.
        self.committing = False
        self._on_cancel: Callable[[], object] | None = None

    def cancel(self) -> None:
        self.requested = True
        if self._on_cancel is not None:
            self._on_cancel()

    def bind(self, on_cancel: Callable[[], object] | None) -> None:
        self._on_cancel = on_cancel
        if self.requested and on_cancel is not None:
            on_cancel()


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


@dataclass(frozen=True)
class RunUsage:
    """What the result message reported. ``None`` means it was not reported."""

    num_turns: int | None
    duration_ms: int | None
    duration_api_ms: int | None
    total_cost_usd: float | None  # the CLI's own estimate, not an invoice
    tokens: tuple[tuple[str, int], ...]

    @classmethod
    def from_result(cls, result: ResultMessage | None) -> "RunUsage | None":
        if result is None:
            return None
        cost = result.total_cost_usd
        if not (
            type(cost) in (int, float) and math.isfinite(cost) and cost >= 0
        ):
            cost = None
        usage = result.usage if isinstance(result.usage, dict) else {}
        return cls(
            num_turns=_count(result.num_turns),
            duration_ms=_count(result.duration_ms),
            duration_api_ms=_count(result.duration_api_ms),
            total_cost_usd=cost,
            tokens=tuple(
                (name, usage[name])
                for name in _TOKEN_COUNTS
                if _count(usage.get(name)) is not None
            ),
        )


@dataclass(frozen=True)
class ReviewOutcome:
    """How a run ended. Only ``PUBLISHED`` means a decision was published."""

    status: RunStatus
    details: tuple[str, ...]  # fixed codes and sanitized words, no content
    report: RunReport
    usage: RunUsage | None
    published: SavedDecision | None = None
    # Only for ANSWERED: model text that passed the reply hard stops.
    answer: str | None = None
    # Set when the run succeeded but its session could not be saved.
    session_problem: str | None = None

    @property
    def reviewed(self) -> bool:
        return self.status is RunStatus.PUBLISHED


def preflight(context: ReviewContext) -> None:
    """Fail before a run, not during it, if the reference files are unusable."""
    try:
        load_records(context.paths)
        load_policy_index(context.paths)
    except (StorageError, OSError):
        raise ConfigError("the company records or policy cannot be read") from None


def check_configuration(
    context: ReviewContext,
    settings: ReviewSettings,
    *,
    environ: Mapping[str, str] | None = None,
    resume: str | None = None,
) -> ClaudeAgentOptions:
    """The offline check: everything that is checked before a run, and no more.

    It creates no client, starts no process and cannot make a request. It does
    not show that the key works or that a live review would succeed.
    """
    preflight(context)
    return build_options(
        settings, ReviewHooks(context), environ=environ, resume=resume
    )


def _word(value: object) -> str:
    if isinstance(value, str) and _REPORTED_WORD.fullmatch(value):
        return value
    return "unrecognized"


def _describe_error(error: Exception) -> list[str]:
    """The kind of failure only: SDK messages can hold stderr or content."""
    details = [f"error type: {type(error).__name__}"]
    if isinstance(error, ProcessError) and type(error.exit_code) is int:
        details.append(f"CLI exit code: {error.exit_code}")
    if isinstance(error, ResultError):
        details.append(f"result: {_word(error.subtype)}")
    return details


def _classify(
    report: RunReport,
    monitor: RunMonitor,
    errors: list[str],
    *,
    cancelled: bool,
    timed_out: bool,
    needs_decision: bool = True,
) -> tuple[RunStatus | None, list[str]]:
    """Why the run failed, or ``(None, [])`` if it did not.

    A question turn needs no decision; every other check applies to it too.
    """
    if cancelled:
        return RunStatus.CANCELLED, []
    if timed_out:
        return RunStatus.TIMED_OUT, []
    result = monitor.result
    subtype = None if result is None else result.subtype
    reason = None if result is None else result.terminal_reason
    if subtype == _TURN_LIMIT_SUBTYPE or reason == "max_turns":
        return RunStatus.LIMIT_REACHED, ["turn limit"]
    if subtype == _BUDGET_LIMIT_SUBTYPE or "BUDGET_EXCEEDED" in report.problems:
        return RunStatus.LIMIT_REACHED, ["budget limit"]
    failed_result = result is not None and (
        subtype != "success" or result.is_error is not False
    )
    if errors or monitor.assistant_errors or failed_result:
        details = list(errors)
        details += [f"API error: {_word(e)}" for e in monitor.assistant_errors]
        if failed_result:
            details.append(f"result: {_word(subtype)}")
            if type(result.api_error_status) is int:
                details.append(f"HTTP status: {result.api_error_status}")
        return RunStatus.SDK_ERROR, list(dict.fromkeys(details))
    if not report.verified:
        return RunStatus.UNVERIFIED, []
    if not report.proposed and needs_decision:
        return RunStatus.NO_DECISION, []
    return None, []


@dataclass(frozen=True)
class _Conversation:
    """One finished connection: what the host saw, before any judgement."""

    monitor: RunMonitor
    report: RunReport
    usage: RunUsage | None
    errors: list[str]
    timed_out: bool
    query_sent: bool

    def classify(
        self, cancelled: bool, *, needs_decision: bool = True
    ) -> tuple[RunStatus | None, list[str]]:
        return _classify(
            self.report,
            self.monitor,
            self.errors,
            cancelled=cancelled,
            timed_out=self.timed_out,
            needs_decision=needs_decision,
        )


async def _converse(
    settings: ReviewSettings,
    hooks: ReviewHooks,
    options: ClaudeAgentOptions,
    prompt: str,
    *,
    transport: Transport | None,
    show: Callable[[str], object],
    cancel: CancelRequest,
    progress: Callable[[str], object],
) -> _Conversation:
    """One connection, one query, no retry; then disconnect and verify."""
    monitor = RunMonitor(hooks, settings)
    trace = ToolTrace(hooks)
    client = ClaudeSDKClient(options, transport=transport)

    async def receive() -> bool:
        """Read up to the result. False means: stop, the run cannot verify."""
        async for message in client.receive_response():
            for line in trace.lines(message):
                show(line)
            if monitor.observe(message) or hooks.problems:
                return False
        return True

    errors: list[str] = []
    query_sent = False
    consistent = True
    timed_out = False
    loop = asyncio.get_running_loop()
    deadline = anyio.current_time() + settings.timeout_seconds
    # An anyio scope, not asyncio.wait_for: the SDK's shielded cleanup is only
    # protected from anyio cancellation.
    scope = anyio.CancelScope(deadline=deadline)
    try:
        try:
            cancel.bind(lambda: loop.call_soon_threadsafe(scope.cancel))
            with scope:
                if not cancel.requested:
                    await client.connect()
                    query_sent = True
                    await client.query(prompt)
                    progress("agent_started")
                    consistent = await receive()
        except Exception as error:
            errors += _describe_error(error)
        finally:
            cancel.bind(None)
        timed_out = not cancel.requested and anyio.current_time() >= deadline

        if cancel.requested:
            hooks.halt("RUN_CANCELLED")
        elif timed_out:
            hooks.halt("RUN_TIMED_OUT")
        elif not consistent:
            hooks.halt("RUN_STOPPED")
        stopped = cancel.requested or timed_out or not consistent
        if stopped and query_sent and not errors and monitor.result is None:
            # Best effort: end the turn and collect the usage it reports.
            with anyio.move_on_after(WIND_DOWN_SECONDS):
                try:
                    await client.interrupt()
                    async for message in client.receive_response():
                        for line in trace.lines(message):
                            show(line)
                        monitor.observe(message)
                except Exception:
                    pass
    finally:
        with anyio.CancelScope(shield=True):
            try:
                await client.disconnect()
            except Exception as error:
                errors.append("disconnect failed")
                errors += _describe_error(error)

    # Only now: no hook or tool can run any more.
    progress("verifying")
    report = monitor.verify()
    usage = RunUsage.from_result(monitor.result)
    return _Conversation(monitor, report, usage, errors, timed_out, query_sent)


def _publish(
    context: ReviewContext,
    settings: ReviewSettings,
    hooks: ReviewHooks,
    run: _Conversation,
    cancel: CancelRequest,
    before: Callable[[], object] = lambda: None,
) -> ReviewOutcome:
    """Publish a verified proposal. ``before`` is a last check that may refuse."""
    report, usage = run.report, run.usage
    try:
        if cancel.requested:
            return ReviewOutcome(RunStatus.CANCELLED, (), report, usage)
        before()
        published = context.publish(report.verification(settings.model))
    except Exception as error:
        known = isinstance(error, (GateError, sessions.SessionError))
        code = error.code if known else "PUBLICATION_CRASHED"
        hooks.record_event("publish_failed", code)
        details = [code] if known else [code, *_describe_error(error)]
        return ReviewOutcome(RunStatus.NOT_PUBLISHED, tuple(details), report, usage)
    details = []
    if not hooks.record_event("published"):
        details = ["AUDIT_FAILED_AFTER_PUBLICATION"]
    return ReviewOutcome(
        RunStatus.PUBLISHED, tuple(details), report, usage, published
    )


def _reported_cost(run: _Conversation) -> float | None:
    return None if run.usage is None else run.usage.total_cost_usd


async def run_review(
    context: ReviewContext,
    settings: ReviewSettings,
    *,
    transport: Transport | None = None,
    show: Callable[[str], object] = lambda _line: None,
    cancel: CancelRequest | None = None,
    environ: Mapping[str, str] | None = None,
    progress: Callable[[str], object] = lambda _phase: None,
) -> ReviewOutcome:
    """Run one review: one connection, one query, no retry.

    ``save_decision`` only stages the decision. It is published here, after the
    client has disconnected and the run has been verified; a run that ends any
    other way writes nothing to the outbox. A published review then becomes the
    claim's session for follow-ups. ``transport`` replaces the CLI in tests.
    ``show`` receives sanitized trace lines, and ``progress`` the fixed phase
    codes ``agent_started``, ``verifying`` and ``publishing``, for display only.

    Raises ConfigError before anything is started. If this task is cancelled
    from outside, the client is disconnected and nothing is published.
    """
    cancel = cancel or CancelRequest()
    preflight(context)
    hooks = ReviewHooks(context)
    options = build_options(settings, hooks, environ=environ)
    context.start_run()
    run = await _converse(
        settings, hooks, options, review_prompt(context.claim_id),
        transport=transport, show=show, cancel=cancel, progress=progress,
    )
    status, details = run.classify(cancel.requested)
    if status is not None:
        return ReviewOutcome(status, tuple(details), run.report, run.usage)

    # No await from here on, so asyncio cannot interrupt the publication.
    cancel.committing = True
    try:
        progress("publishing")
        outcome = _publish(context, settings, hooks, run, cancel)
        if not outcome.reviewed:
            return outcome
        try:
            sessions.record_review(
                context.paths,
                context.claim_id,
                # As the SDK reported it; verification required it to be ours.
                run.monitor.result.session_id,
                settings,
                _reported_cost(run),
            )
        except sessions.SessionError as error:
            # The decision stands. Only follow-ups are affected.
            return replace(outcome, session_problem=error.code)
        except Exception:
            return replace(outcome, session_problem="SESSION_NOT_SAVED")
        return outcome
    finally:
        cancel.committing = False


# --- Follow-up turns ----------------------------------------------------------


def _follow_up_prompt(context: ReviewContext, question: str | None) -> str:
    if context.mode is TurnMode.QUESTION:
        text = (question or "").strip()
        if not text or len(text) > MAX_QUESTION_LENGTH:
            raise ValueError(f"a question has 1 to {MAX_QUESTION_LENGTH} characters")
        return question_prompt(context.claim_id, text)
    if context.mode is TurnMode.REEVALUATION and question is None:
        return reevaluation_prompt(context.claim_id)
    raise ValueError("this context is not for this kind of follow-up")


async def run_follow_up(
    context: ReviewContext,
    settings: ReviewSettings,
    *,
    question: str | None = None,
    transport: Transport | None = None,
    show: Callable[[str], object] = lambda _line: None,
    cancel: CancelRequest | None = None,
    environ: Mapping[str, str] | None = None,
    progress: Callable[[str], object] = lambda _phase: None,
) -> ReviewOutcome:
    """One follow-up turn that resumes the claim's session. One query, no retry.

    ``context.mode`` says which turn it is. A question writes no decision. A
    reevaluation needs information the current decision was not made with, and
    publishes only through the same verification and save gate as a review.

    The claim's session moves to this turn only if it succeeds. A failed,
    interrupted or withheld turn leaves the earlier session and decision as the
    ones in use.

    Raises sessions.SessionError or ConfigError before anything is started.
    """
    cancel = cancel or CancelRequest()
    prompt = _follow_up_prompt(context, question)
    preflight(context)
    session = sessions.open_session(context.paths, context.claim_id, settings)
    if context.expected_revision != session.revision:
        raise sessions.SessionError(
            "SESSION_MOVED", "the decision changed while the turn was prepared"
        )
    reevaluating = context.mode is TurnMode.REEVALUATION
    if reevaluating and not session.claim_changed_since_decision:
        raise sessions.SessionError(
            "NOTHING_NEW",
            "the current decision already reflects all recorded information",
            "Record new information with /add before reevaluating.",
        )
    parent = session.record
    hooks = ReviewHooks(context)
    options = build_options(
        settings, hooks, environ=environ, resume=parent.session_id
    )
    context.start_run()
    if not hooks.record_event("resume_requested", context.mode.name):
        raise ConfigError("the audit log cannot be written")
    run = await _converse(
        settings, hooks, options, prompt,
        transport=transport, show=show, cancel=cancel, progress=progress,
    )
    status, details = run.classify(cancel.requested, needs_decision=reevaluating)

    def failed(status: RunStatus, details: list[str]) -> ReviewOutcome:
        if run.query_sent:
            sessions.note_failed_turn(context.paths, parent, _reported_cost(run))
        return ReviewOutcome(status, tuple(details), run.report, run.usage)

    if status is not None:
        return failed(status, details)

    # Proof of a real resume, before the turn counts for anything: the new
    # transcript carries this claim's history, and the old one was left alone.
    try:
        transcript = sessions.inspect_transcript(
            context.paths, context.session_id, context.claim_id
        )
        unchanged = sessions.inspect_transcript(
            context.paths, parent.session_id, context.claim_id
        )
        if unchanged != parent.transcript_sha256:
            raise sessions.SessionError(
                "TRANSCRIPT_CHANGED", "the resumed transcript was modified"
            )
    except sessions.SessionError as error:
        hooks.record_event("resume_unproven", error.code)
        return failed(RunStatus.UNVERIFIED, ["RESUME_NOT_PROVEN", error.code])

    if cancel.requested:
        return failed(RunStatus.CANCELLED, [])
    cost = _reported_cost(run)
    if not reevaluating:
        return _finish_question(context, hooks, run, parent, transcript, cost, failed)

    cancel.committing = True
    try:
        progress("publishing")
        outcome = _publish(
            context, settings, hooks, run, cancel,
            before=lambda: sessions.require_head(context.paths, parent),
        )
        if not outcome.reviewed:
            if run.query_sent:
                sessions.note_failed_turn(context.paths, parent, cost)
            return outcome
        try:
            sessions.commit_turn(
                context.paths, parent, context.session_id, transcript,
                "reevaluation", cost,
                decision=sessions.published_digest(context.paths, context.claim_id),
            )
        except sessions.SessionError as error:
            return replace(outcome, session_problem=error.code)
        except Exception:
            return replace(outcome, session_problem="SESSION_NOT_SAVED")
        return outcome
    finally:
        cancel.committing = False


def _finish_question(
    context: ReviewContext,
    hooks: ReviewHooks,
    run: _Conversation,
    parent: sessions.SessionRecord,
    transcript: str,
    cost: float | None,
    failed: Callable[[RunStatus, list[str]], ReviewOutcome],
) -> ReviewOutcome:
    """Screen the answer, then remember the turn. Nothing is published."""
    answer = run.monitor.result.result
    if not isinstance(answer, str) or not answer.strip():
        broken = ["NO_ANSWER"]
    else:
        try:
            broken = check_hard_stops(
                context.load_claim(), load_records(context.paths), answer
            )
        except Exception:  # an answer that cannot be checked is not shown
            broken = ["ANSWER_NOT_CHECKED"]
    if broken:
        # Rule codes and fixed texts only; they never quote the answer.
        hooks.record_event("answer_withheld")
        return failed(RunStatus.ANSWER_WITHHELD, broken)
    if not hooks.record_event("answered"):
        return failed(RunStatus.UNVERIFIED, ["AUDIT_FAILED"])
    try:
        sessions.commit_turn(
            context.paths, parent, context.session_id, transcript,
            "informational", cost,
        )
    except sessions.SessionError as error:
        return failed(RunStatus.UNVERIFIED, [error.code])
    return ReviewOutcome(RunStatus.ANSWERED, (), run.report, run.usage, answer=answer)
