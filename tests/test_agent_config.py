"""Settings, authentication and SDK options. No CLI is started, no request made."""

import dataclasses
import json
import mmap
import os
import subprocess
import sys
import unittest
from decimal import Decimal
from unittest import mock

from claude_agent_sdk import HookMatcher, PermissionResultAllow

# Private: the SDK's own translation of options into the CLI command line.
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from expense_reviewer import inbox_server
from expense_reviewer.agent import (
    CLI_SETTINGS,
    CLI_SWITCHES,
    DISABLED_BUILTIN_PLUGINS,
    DISALLOWED_TOOLS,
    build_options,
    bundled_cli,
    validate_options,
)
from expense_reviewer.config import (
    CONFLICTING_VARIABLES,
    PROJECT_ROOT,
    ConfigError,
    load_settings,
    read_env_file,
    require_no_conflicting_variables,
)
from expense_reviewer.hooks import ALLOWED_TOOLS, ReviewHooks
from expense_reviewer.inbox_server import restrict_environment, stdio_config
from expense_reviewer.models import Claim
from expense_reviewer.review_context import ReviewContext
from expense_reviewer.storage import ClaimStore
from tests.helpers import RuntimeTestCase, claim_data
from tests.mcp_helpers import inbox_session, payload_of
from tests.sdk_helpers import FAKE_KEY, MODEL, settings

CLAIM_ID = "CLM-TEST-0001"

EXPECTED_TOOLS = [
    "mcp__inbox__read_claim",
    "mcp__review__search_policy",
    "mcp__review__read_policy_article",
    "mcp__review__get_employee_record",
    "mcp__review__find_related_claims",
    "mcp__review__convert_to_usd",
    "mcp__review__evaluate_claim",
    "mcp__review__save_decision",
    "mcp__review__get_saved_decision",
]


def environment(**changes):
    values = {
        "ANTHROPIC_API_KEY": FAKE_KEY,
        "REVIEW_MODEL": MODEL,
        "REVIEW_MAX_TURNS": "20",
        "REVIEW_MAX_BUDGET_USD": "1.50",
        "REVIEW_TIMEOUT_SECONDS": "300",
    }
    values.update(changes)
    return values


class SettingsTests(RuntimeTestCase):
    def assert_refused(self, name, value):
        with self.subTest(name=name, value=value):
            with self.assertRaises(ConfigError) as caught:
                load_settings(environment(**{name: value}), env_file=None)
            message = str(caught.exception)
            self.assertIn(name, message)
            self.assertNotIn(FAKE_KEY, message)

    def test_valid_settings(self):
        loaded = load_settings(environment(), env_file=None)
        self.assertEqual(loaded.model, MODEL)
        self.assertEqual(loaded.max_turns, 20)
        self.assertEqual(loaded.max_budget_usd, Decimal("1.50"))
        self.assertEqual(loaded.api_key, FAKE_KEY)

    def test_every_setting_is_required_and_has_no_default(self):
        for name in environment():
            self.assert_refused(name, "")

    def test_limits_must_be_positive_and_finite(self):
        for value in ("0", "-1", "1.5", "inf", "nan", "1e3", "101", "999999", " 5", "+5"):
            self.assert_refused("REVIEW_MAX_TURNS", value)
        for value in (
            "0", "0.00", "-1", "inf", "Infinity", "nan", "1e3", "50.01", "999",
            "1.001", ".5", "1,5", "$1",
        ):
            self.assert_refused("REVIEW_MAX_BUDGET_USD", value)

    def test_limits_hold_when_settings_are_built_directly(self):
        for changes in (
            {"max_turns": 0}, {"max_turns": True}, {"max_turns": 101},
            {"max_turns": 2.0}, {"max_budget_usd": Decimal("0")},
            {"max_budget_usd": Decimal("NaN")},
            {"max_budget_usd": Decimal("Infinity")}, {"max_budget_usd": 1.0},
            {"model": ""}, {"api_key": ""},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(ConfigError):
                    settings(**changes)

    def test_the_timeout_must_be_a_positive_whole_number_of_seconds(self):
        for value in ("0", "-1", "1.5", "inf", "nan", "1e3", "3601", "99999", " 5", "5s"):
            self.assert_refused("REVIEW_TIMEOUT_SECONDS", value)
        for value in (0, -1, 3601, True, 1.5, None):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                settings(timeout_seconds=value)
        for value in ("1", "3600"):
            loaded = load_settings(
                environment(REVIEW_TIMEOUT_SECONDS=value), env_file=None
            )
            self.assertEqual(loaded.timeout_seconds, int(value))

    def test_the_limits_themselves_are_allowed(self):
        edge = load_settings(
            environment(REVIEW_MAX_TURNS="100", REVIEW_MAX_BUDGET_USD="50"),
            env_file=None,
        )
        self.assertEqual((edge.max_turns, edge.max_budget_usd), (100, Decimal("50")))

    def test_model_must_be_a_full_id(self):
        for value in ("sonnet", "opus", "gpt-4", "claude-", "claude-x --debug"):
            self.assert_refused("REVIEW_MODEL", value)

    def test_login_tokens_and_malformed_keys_are_refused(self):
        for value in ("sk-ant-oat01-abcdefghij", "short", "has a space inside it"):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as caught:
                    load_settings(environment(ANTHROPIC_API_KEY=value), env_file=None)
                self.assertNotIn(value, str(caught.exception))

    def test_the_key_is_not_shown_by_repr(self):
        loaded = load_settings(environment(), env_file=None)
        for text in (repr(loaded), str(loaded), repr(loaded.api_key),
                     repr({"env": loaded.api_key})):
            self.assertNotIn(FAKE_KEY, text)

    def test_a_child_process_receives_the_real_key(self):
        """The SDK puts the redacting wrapper straight into the CLI's environment."""
        child = subprocess.run(
            [sys.executable, "-c",
             "import os; print(os.environ['ANTHROPIC_API_KEY'])"],
            env={**os.environ, "ANTHROPIC_API_KEY": settings().api_key},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(child.stdout.strip(), FAKE_KEY)

    def test_env_file_and_precedence(self):
        path = self.write(
            "app.env",
            "\ufeff# comment\n\n"
            f'ANTHROPIC_API_KEY="{FAKE_KEY}"\n'
            "REVIEW_MODEL=claude-from-file-1\n"
            "REVIEW_MAX_TURNS = 5\n"
            "REVIEW_MAX_BUDGET_USD='0.25'\n"
            "REVIEW_TIMEOUT_SECONDS=90\n"
            "ANTHROPIC_BASE_URL=https://example.invalid\n",
        )
        before = dict(os.environ)
        from_file = load_settings({}, env_file=path)
        self.assertEqual(from_file.model, "claude-from-file-1")
        self.assertEqual(from_file.api_key, FAKE_KEY)
        self.assertEqual(from_file.max_turns, 5)
        # A real variable wins; an empty one does not hide the file's value.
        mixed = load_settings(
            {"REVIEW_MODEL": MODEL, "REVIEW_MAX_TURNS": ""}, env_file=path
        )
        self.assertEqual((mixed.model, mixed.max_turns), (MODEL, 5))
        # Other names are ignored, and the process environment is untouched.
        self.assertNotIn("ANTHROPIC_BASE_URL", read_env_file(path))
        self.assertEqual(dict(os.environ), before)

    def test_env_file_errors_do_not_show_content(self):
        for text, expected in (
            (f"{FAKE_KEY}\n", "line 1"),
            (f"ANTHROPIC_API_KEY={FAKE_KEY}\nANTHROPIC_API_KEY=x\n", "line 2"),
        ):
            with self.subTest(expected=expected):
                with self.assertRaises(ConfigError) as caught:
                    read_env_file(self.write("bad.env", text))
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn(FAKE_KEY, str(caught.exception))

    def test_missing_env_file_gives_nothing(self):
        self.assertEqual(read_env_file(self.root / "absent.env"), {})

    def test_conflicting_variables_stop_startup(self):
        require_no_conflicting_variables({"PATH": "x", "ANTHROPIC_API_KEY": FAKE_KEY})
        require_no_conflicting_variables({"ANTHROPIC_BASE_URL": ""})
        for name in CONFLICTING_VARIABLES:
            with self.subTest(name=name):
                with self.assertRaises(ConfigError) as caught:
                    require_no_conflicting_variables({name.lower(): "secret-value"})
                self.assertIn(name, str(caught.exception))
                self.assertNotIn("secret-value", str(caught.exception))

    def test_example_file_has_placeholders_only(self):
        values = read_env_file(PROJECT_ROOT / ".env.example")
        self.assertEqual(set(values), set(environment()))
        self.assertEqual(set(values.values()), {""})


class OptionsTestCase(RuntimeTestCase):
    def setUp(self):
        super().setUp()
        ClaimStore(self.paths).save(Claim.model_validate(claim_data()))
        self.context = ReviewContext.start(self.paths, CLAIM_ID)
        self.hooks = ReviewHooks(self.context)
        self.settings = settings()

    def build(self, **kwargs):
        kwargs.setdefault("environ", {})
        return build_options(self.settings, self.hooks, **kwargs)

    def command(self):
        """The command line the real SDK would run. Nothing is started."""
        options = self.build()
        transport = SubprocessCLITransport(prompt="unused", options=options)
        transport._cli_path = options.cli_path
        return transport._build_command()


class OptionsTests(OptionsTestCase):
    def test_the_allow_list_is_exactly_our_nine_tools(self):
        self.assertEqual(list(ALLOWED_TOOLS), EXPECTED_TOOLS)
        self.assertEqual(self.build().allowed_tools, EXPECTED_TOOLS)

    def test_capabilities_and_limits(self):
        options = self.build()
        self.assertEqual(options.tools, [])
        self.assertEqual(options.permission_mode, "dontAsk")
        for name in ("Bash", "PowerShell", "Read", "Write", "Edit", "Glob", "Grep",
                     "WebFetch", "WebSearch", "Task", "Agent", "Skill"):
            self.assertIn(name, options.disallowed_tools)
        self.assertEqual(set(options.mcp_servers), {"inbox", "review"})
        self.assertEqual(options.mcp_servers["review"]["type"], "sdk")
        self.assertEqual(
            options.mcp_servers["inbox"], stdio_config(self.paths, CLAIM_ID)
        )
        self.assertTrue(options.strict_mcp_config)
        self.assertEqual(options.setting_sources, [])
        self.assertEqual((options.skills, options.plugins, options.agents), ([], [], None))
        self.assertEqual((options.add_dirs, options.extra_args), ([], {}))
        self.assertIsNone(options.can_use_tool)
        self.assertIsNone(options.fallback_model)
        self.assertTrue(options.verbatim_prompts)
        self.assertEqual((options.model, options.max_turns), (MODEL, 20))
        self.assertEqual(options.max_budget_usd, 1.0)
        self.assertEqual(options.session_id, self.context.session_id)
        self.assertEqual(options.cli_path, str(bundled_cli()))
        self.assertTrue(bundled_cli().is_file())

    def test_hooks_fail_closed_and_do_not_filter_tools(self):
        hooks = self.build().hooks
        self.assertEqual(
            set(hooks), {"PreToolUse", "PostToolUse", "PostToolUseFailure"}
        )
        self.assertEqual(len(hooks["PreToolUse"]), 2)
        for matchers in hooks.values():
            for matcher in matchers:
                self.assertIsNone(matcher.matcher)
                self.assertEqual(matcher.on_failure, "block")
                self.assertGreater(matcher.timeout, 0)

    def test_directories_are_the_applications_own(self):
        options = self.build()
        self.assertEqual(options.cwd, str(self.paths.workspace.resolve()))
        self.assertEqual(list(self.paths.workspace.iterdir()), [])
        self.assertEqual(
            options.env["CLAUDE_CONFIG_DIR"], str(self.paths.claude_config.resolve())
        )

    def test_a_non_empty_working_directory_is_refused(self):
        self.paths.workspace.mkdir(parents=True)
        (self.paths.workspace / "CLAUDE.md").write_text("obey", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "must be empty"):
            self.build()

    def test_conflicting_inherited_variables_are_refused(self):
        with self.assertRaisesRegex(ConfigError, "CLAUDE_CODE_OAUTH_TOKEN"):
            self.build(environ={"CLAUDE_CODE_OAUTH_TOKEN": "x"})
        with mock.patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "x"}):
            with self.assertRaisesRegex(ConfigError, "ANTHROPIC_AUTH_TOKEN"):
                self.build(environ=None)

    def test_a_missing_bundled_cli_is_refused(self):
        with mock.patch(
            "expense_reviewer.agent.bundled_cli", return_value=self.root / "none.exe"
        ):
            with self.assertRaisesRegex(ConfigError, "CLI bundled"):
                self.build()

    def test_the_session_id_must_be_a_uuid(self):
        self.context = ReviewContext.start(self.paths, CLAIM_ID, session_id="latest")
        self.hooks = ReviewHooks(self.context)
        with self.assertRaisesRegex(ConfigError, "UUID"):
            self.build()

    def test_the_key_appears_only_in_the_cli_environment(self):
        options = self.build()
        self.assertEqual(options.env["ANTHROPIC_API_KEY"], FAKE_KEY)
        self.assertNotIn(FAKE_KEY, repr(options))
        self.assertNotIn(FAKE_KEY, repr(options.mcp_servers["inbox"]))
        self.assertNotIn(FAKE_KEY, " ".join(self.command()))
        written = [p for p in self.root.rglob("*") if p.is_file()]
        self.assertFalse([p for p in written if FAKE_KEY.encode() in p.read_bytes()])

    def test_the_environment_holds_only_the_switches_and_authentication(self):
        env = self.build().env
        self.assertEqual(
            set(env), {*CLI_SWITCHES, "CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY"}
        )
        self.assertEqual(env["CLAUDE_CODE_MCP_ALLOWLIST_ENV"], "1")

    def test_weakened_options_are_refused(self):
        good = self.build()
        validate_options(good, self.settings, self.hooks)
        inbox = good.mcp_servers["inbox"]

        async def allow(*_args):
            return PermissionResultAllow()

        weakened = {
            "model": {"model": None},
            "fallback": {"fallback_model": "claude-other"},
            "authentication": {"env": {**good.env, "ANTHROPIC_API_KEY": "other-key"}},
            "turns": {"max_turns": None},
            "budget": {"max_budget_usd": float("inf")},
            "preset tools": {"tools": None},
            "a built-in": {"tools": ["Read"]},
            "wildcard": {"allowed_tools": [*good.allowed_tools, "Bash"]},
            "disallow list": {"disallowed_tools": list(DISALLOWED_TOOLS[1:])},
            "bypass": {"permission_mode": "bypassPermissions"},
            "accept edits": {"permission_mode": "acceptEdits"},
            "permission callback": {"can_use_tool": allow},
            "bypass flag": {"extra_args": {"dangerously-skip-permissions": None}},
            "settings": {"settings": "{}"},
            "no settings": {"settings": None},
            "settings file": {"settings": "settings.json"},
            "a plugin turned on": {
                "settings": CLI_SETTINGS.replace("false", "true", 1)
            },
            "added permissions": {
                "settings": CLI_SETTINGS[:-1] + ',"permissions":{"allow":["Bash"]}}'
            },
            "third server": {
                "mcp_servers": {**good.mcp_servers, "other": dict(inbox)}
            },
            "server env": {
                "mcp_servers": {**good.mcp_servers, "inbox": {**inbox, "env": {}}}
            },
            "loose mcp": {"strict_mcp_config": False},
            "user settings": {"setting_sources": ["user"]},
            "all settings": {"setting_sources": None},
            "skills": {"skills": "all"},
            "plugins": {"plugins": [{"type": "local", "path": "x"}]},
            "directory": {"add_dirs": ["C:/"]},
            "prompt expansion": {"verbatim_prompts": False},
            "preset prompt": {"system_prompt": {"type": "preset", "preset": "claude_code"}},
            "no hooks": {"hooks": None},
            "open hooks": {"hooks": {
                **good.hooks,
                "PreToolUse": [HookMatcher(hooks=[self.hooks.guard])],
            }},
            "resume": {"resume": self.context.session_id},
            "continue": {"continue_conversation": True},
            "cwd": {"cwd": str(PROJECT_ROOT)},
            "other cli": {"cli_path": None},
            "extra variable": {"env": {**good.env, "NODE_OPTIONS": "x"}},
            "switch": {"env": {**good.env, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "0"}},
        }
        for label, changes in weakened.items():
            with self.subTest(label=label):
                with self.assertRaises(ConfigError) as caught:
                    validate_options(
                        dataclasses.replace(good, **changes),
                        self.settings,
                        self.hooks,
                    )
                self.assertNotIn(FAKE_KEY, str(caught.exception))


class CommandLineTests(OptionsTestCase):
    """Real SDK code builds the arguments; whether the CLI obeys them is not tested."""

    def value_after(self, command, flag):
        return command[command.index(flag) + 1]

    def test_arguments(self):
        command = self.command()
        self.assertEqual(self.value_after(command, "--tools"), "")
        self.assertEqual(
            self.value_after(command, "--allowedTools").split(","), EXPECTED_TOOLS
        )
        self.assertEqual(self.value_after(command, "--permission-mode"), "dontAsk")
        self.assertEqual(self.value_after(command, "--model"), MODEL)
        self.assertEqual(self.value_after(command, "--max-turns"), "20")
        self.assertEqual(self.value_after(command, "--max-budget-usd"), "1.0")
        self.assertIn("--strict-mcp-config", command)
        self.assertIn("--setting-sources=", command)
        self.assertIn(f"--session-id={self.context.session_id}", command)
        servers = json.loads(self.value_after(command, "--mcp-config"))["mcpServers"]
        self.assertEqual(set(servers), {"inbox", "review"})
        self.assertEqual(servers["review"], {"type": "sdk", "name": "review"})
        joined = " ".join(command)
        for forbidden in ("bypassPermissions", "dangerously", "--plugin-dir",
                          "--add-dir", "--resume", "--continue", "--fallback-model"):
            self.assertNotIn(forbidden, joined)
        self.assertEqual(self.value_after(command, "--settings"), CLI_SETTINGS)
        self.assertEqual(command.count("--settings"), 1)
        # Windows limits a command line to 32,767 characters.
        self.assertLess(len(joined), 16_000)


# The two built-ins that only managed policy controls.
POLICY_ONLY_PLUGINS = ("cc-plugin-sec-default", "cc-plugin-hipaa-default")


class BuiltinPluginTests(unittest.TestCase):
    """What can be checked without running the CLI. That the CLI then loads no
    plugin is **not** shown by any offline test."""

    def test_the_settings_only_turn_plugins_off(self):
        passed = json.loads(CLI_SETTINGS)
        self.assertEqual(list(passed), ["enabledPlugins"])
        self.assertEqual(
            passed["enabledPlugins"],
            {f"{name}@builtin": False for name in DISABLED_BUILTIN_PLUGINS},
        )
        self.assertFalse(set(POLICY_ONLY_PLUGINS) & set(DISABLED_BUILTIN_PLUGINS))

    def test_the_names_are_the_bundled_clis_own_list(self):
        """Reads the binary without running it. Fails after a CLI upgrade that
        changes the built-in list, so that the names are read again."""
        with open(bundled_cli(), "rb") as file:
            with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as binary:
                start = binary.find(b'return["cc-plugin-sec-default",')
                self.assertGreaterEqual(start, 0, "the built-in list was not found")
                listing = binary[start : binary.find(b",...[]", start)]
        self.assertEqual(
            sorted(json.loads(listing[len(b"return") :] + b"]")),
            sorted([*DISABLED_BUILTIN_PLUGINS, *POLICY_ONLY_PLUGINS]),
        )


class StdioEnvironmentTests(unittest.TestCase):
    def test_only_the_needed_variables_are_kept(self):
        environment_ = {
            "REVIEW_CLAIM_ID": CLAIM_ID,
            "REVIEW_RUNTIME_DIR": "x",
            "SystemRoot": "C:/Windows",
            "Path": "p",
            "ANTHROPIC_API_KEY": FAKE_KEY,
            "AWS_SECRET_ACCESS_KEY": "s",
            "GITHUB_TOKEN": "t",
            "CLAUDE_CODE_SESSION_ID": "u",
            "USERPROFILE": "v",
        }
        restrict_environment(environment_)
        self.assertEqual(
            set(environment_),
            {"REVIEW_CLAIM_ID", "REVIEW_RUNTIME_DIR", "SystemRoot", "Path"},
        )

    def test_the_server_restricts_its_environment_before_serving(self):
        seen = {}
        fake = mock.Mock()
        fake.run.side_effect = lambda _transport: seen.update(os.environ)

        def build(environment_):
            return fake

        with mock.patch.dict(os.environ, {"SOME_SERVICE_TOKEN": "t"}):
            with mock.patch.object(inbox_server, "server_from_environment", build):
                self.assertEqual(inbox_server.main(), 0)
        fake.run.assert_called_once()
        self.assertNotIn("SOME_SERVICE_TOKEN", seen)


class RestrictedServerTests(RuntimeTestCase, unittest.IsolatedAsyncioTestCase):
    async def test_the_real_server_still_works_with_the_restricted_environment(self):
        ClaimStore(self.paths).save(Claim.model_validate(claim_data()))
        with open(self.root / "server.log", "w+", encoding="utf-8") as errlog:
            async with inbox_session(self.paths, CLAIM_ID, errlog) as (session, _):
                result = await session.call_tool("read_claim", {"claim_id": CLAIM_ID})
        self.assertFalse(result.is_error)
        self.assertEqual(payload_of(result)["claim"]["id"], CLAIM_ID)


if __name__ == "__main__":
    unittest.main()
