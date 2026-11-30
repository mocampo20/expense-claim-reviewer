"""Claude Agent SDK options for one review (architecture section 4.5).

``build_options`` only builds and checks configuration. It starts nothing and
makes no request. The agent loop is a later increment.

How the CLI treats these options at run time is not proven by building them; see
the live-verification list in ``docs/architecture.md`` section 12.
"""

import os
import uuid
from collections.abc import Mapping
from pathlib import Path

import claude_agent_sdk
from claude_agent_sdk import ClaudeAgentOptions

from .config import (
    API_KEY_VARIABLE,
    ConfigError,
    ReviewSettings,
    require_no_conflicting_variables,
)
from .hooks import ALLOWED_TOOLS, ReviewHooks
from .inbox_server import SERVER_NAME as INBOX_SERVER_NAME
from .inbox_server import stdio_config
from .prompts import SYSTEM_PROMPT
from .review_context import REVIEW_SERVER_NAME, ReviewContext
from .review_server import build_review_server
from .storage import StorageError, contained_directory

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
}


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
) -> ClaudeAgentOptions:
    """The options for the review that ``hooks`` is bound to.

    ``environ`` is the environment the CLI will inherit; by default this
    process's own. Raises ConfigError rather than build anything unsafe.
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
        system_prompt=SYSTEM_PROMPT,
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
        skills=[],
        plugins=[],
        add_dirs=[],
        extra_args={},
        verbatim_prompts=True,
        hooks=hooks.matchers(),
        max_turns=settings.max_turns,
        max_budget_usd=float(settings.max_budget_usd),
        session_id=context.session_id,
        cwd=str(workspace),
        cli_path=str(cli),
        # Merged over the inherited environment. Never on the command line.
        env={
            **CLI_SWITCHES,
            "CLAUDE_CONFIG_DIR": str(config_directory),
            API_KEY_VARIABLE: settings.api_key,
        },
    )
    validate_options(options, settings, hooks)
    return options


def validate_options(
    options: ClaudeAgentOptions, settings: ReviewSettings, hooks: ReviewHooks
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
        and options.settings is None
        and options.extra_args == {},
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
        "prompts": options.system_prompt == SYSTEM_PROMPT
        and options.verbatim_prompts is True,
        # Compared as bound methods: every callback, matcher and failure policy.
        "hooks": registered == expected_hooks,
        "session": options.session_id == context.session_id
        and options.resume is None
        and options.continue_conversation is False
        and options.fork_session is False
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
