"""Filesystem locations and the validated settings of the review agent.

Settings come from environment variables, then from the git-ignored ``.env``
file. There are no defaults: a missing or invalid value stops startup. Error
messages name variables and line numbers, never values.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"

API_KEY_VARIABLE = "ANTHROPIC_API_KEY"
MODEL_VARIABLE = "REVIEW_MODEL"
MAX_TURNS_VARIABLE = "REVIEW_MAX_TURNS"
MAX_BUDGET_VARIABLE = "REVIEW_MAX_BUDGET_USD"
TIMEOUT_VARIABLE = "REVIEW_TIMEOUT_SECONDS"
SETTING_VARIABLES = (
    API_KEY_VARIABLE,
    MODEL_VARIABLE,
    MAX_TURNS_VARIABLE,
    MAX_BUDGET_VARIABLE,
    TIMEOUT_VARIABLE,
)

# Technical bounds against typing mistakes; they are not policy.
MAX_TURNS_CEILING = 100
MAX_BUDGET_CEILING_USD = Decimal("50")
MAX_TIMEOUT_CEILING_SECONDS = 3600

# Variables that would let the Claude CLI use another credential, provider or
# endpoint, or run something around a subprocess. The application authenticates
# with its own API key only, so any of these stops startup.
CONFLICTING_VARIABLES = (
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_CUSTOM_HEADERS",
    "ANTHROPIC_UNIX_SOCKET",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
    "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_SHELL_PREFIX",
    "CLAUDE_CODE_MANAGED_SETTINGS_PATH",
)

_MODEL_PATTERN = re.compile(r"claude-[a-z0-9][a-z0-9.-]{0,79}")
_TURNS_PATTERN = re.compile(r"[0-9]{1,3}")
_BUDGET_PATTERN = re.compile(r"[0-9]{1,3}(\.[0-9]{1,2})?")
_TIMEOUT_PATTERN = re.compile(r"[0-9]{1,4}")
_API_KEY_PATTERN = re.compile(r"[\x21-\x7e]{8,512}")
# Claude Code login tokens; the application must not run on them.
_LOGIN_TOKEN_PREFIX = "sk-ant-oat"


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
    def amendments(self) -> Path:
        """Confirmed supplemental information, one file per claim."""
        return self.inbox / "amendments"

    @property
    def session_records(self) -> Path:
        """Which SDK session belongs to which claim, one file per claim."""
        return self.runtime_dir / "sessions" / "claims"

    @property
    def audit(self) -> Path:
        """Sanitized tool-call logs, one JSONL file per claim."""
        return self.runtime_dir / "logs" / "audit"

    @property
    def workspace(self) -> Path:
        """The agent's working directory. It must stay empty."""
        return self.runtime_dir / "sessions" / "workspace"

    @property
    def claude_config(self) -> Path:
        """The application's own Claude configuration and transcripts."""
        return self.runtime_dir / "sessions" / "claude"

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


# --- Agent settings -----------------------------------------------------------


class ConfigError(Exception):
    """The settings are missing or unsafe. The message holds no values."""


class SecretText(str):
    """A string whose ``repr`` is redacted, so printed settings do not show it.

    It is still an ordinary string: ``str()``, formatting and JSON reveal it.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "'[REDACTED]'"


@dataclass(frozen=True)
class ReviewSettings:
    """Explicit model, authentication and limits. Invalid values cannot exist."""

    api_key: SecretText = field(repr=False)
    model: str
    max_turns: int
    max_budget_usd: Decimal
    timeout_seconds: int  # wall clock for connecting and the whole run

    def __post_init__(self) -> None:
        key = self.api_key
        if not isinstance(key, str) or not _API_KEY_PATTERN.fullmatch(key):
            raise ConfigError(f"{API_KEY_VARIABLE} is missing or malformed")
        if key.startswith(_LOGIN_TOKEN_PREFIX):
            raise ConfigError(
                f"{API_KEY_VARIABLE} holds a Claude login token; use an API key"
            )
        object.__setattr__(self, "api_key", SecretText(key))
        if not isinstance(self.model, str) or not _MODEL_PATTERN.fullmatch(self.model):
            raise ConfigError(
                f"{MODEL_VARIABLE} must be a full model id starting with 'claude-'"
            )
        if type(self.max_turns) is not int or not (
            0 < self.max_turns <= MAX_TURNS_CEILING
        ):
            raise ConfigError(
                f"{MAX_TURNS_VARIABLE} must be a whole number from 1 to "
                f"{MAX_TURNS_CEILING}"
            )
        budget = self.max_budget_usd
        if not (
            isinstance(budget, Decimal)
            and budget.is_finite()
            and 0 < budget <= MAX_BUDGET_CEILING_USD
        ):
            raise ConfigError(
                f"{MAX_BUDGET_VARIABLE} must be a number above 0 and at most "
                f"{MAX_BUDGET_CEILING_USD}"
            )
        if type(self.timeout_seconds) is not int or not (
            0 < self.timeout_seconds <= MAX_TIMEOUT_CEILING_SECONDS
        ):
            raise ConfigError(
                f"{TIMEOUT_VARIABLE} must be a whole number from 1 to "
                f"{MAX_TIMEOUT_CEILING_SECONDS}"
            )


def read_env_file(path: Path) -> dict[str, str]:
    """Read the recognised settings from a ``.env`` file; other names are ignored.

    Lines are ``NAME=value``, optionally quoted. There is no expansion, and the
    process environment is never changed. A missing file gives no values.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError):
        raise ConfigError(".env cannot be read as UTF-8 text") from None
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if not separator:
            raise ConfigError(f".env line {number}: expected NAME=value")
        if name not in SETTING_VARIABLES:
            continue
        if name in values:
            raise ConfigError(f".env line {number}: {name} is set twice")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name] = value
    return values


def load_settings(
    environ: Mapping[str, str], env_file: Path | None = ENV_FILE
) -> ReviewSettings:
    """Build the settings. A non-empty environment variable wins over ``.env``."""
    stored = {} if env_file is None else read_env_file(env_file)
    values = {
        name: environ.get(name) or stored.get(name) or "" for name in SETTING_VARIABLES
    }
    absent = [name for name, value in values.items() if not value]
    if absent:
        raise ConfigError(f"missing settings: {', '.join(absent)}")
    # Strict patterns, so "inf", "nan", signs and exponents never reach a parser.
    if not _TURNS_PATTERN.fullmatch(values[MAX_TURNS_VARIABLE]):
        raise ConfigError(f"{MAX_TURNS_VARIABLE} must be a positive whole number")
    if not _BUDGET_PATTERN.fullmatch(values[MAX_BUDGET_VARIABLE]):
        raise ConfigError(
            f"{MAX_BUDGET_VARIABLE} must be a plain positive amount such as 1.00"
        )
    if not _TIMEOUT_PATTERN.fullmatch(values[TIMEOUT_VARIABLE]):
        raise ConfigError(f"{TIMEOUT_VARIABLE} must be a positive whole number")
    return ReviewSettings(
        api_key=SecretText(values[API_KEY_VARIABLE]),
        model=values[MODEL_VARIABLE],
        max_turns=int(values[MAX_TURNS_VARIABLE]),
        max_budget_usd=Decimal(values[MAX_BUDGET_VARIABLE]),
        timeout_seconds=int(values[TIMEOUT_VARIABLE]),
    )


def require_no_conflicting_variables(environ: Mapping[str, str]) -> None:
    """Refuse to run if the CLI could authenticate or connect another way.

    The SDK passes the whole parent environment to the CLI and can only override
    variables, not remove them, so refusing is the dependable control. Names are
    compared without case, as Windows does.
    """
    present = {name.upper() for name, value in environ.items() if value}
    found = [name for name in CONFLICTING_VARIABLES if name in present]
    if found:
        raise ConfigError(
            f"unset these variables before running the agent: {', '.join(found)}"
        )
