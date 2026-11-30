"""Test support for the SDK layer: a *synthetic* stand-in for the Claude CLI.

The hook inputs, tool-use ids and SDK messages here are written by the tests from
the SDK's declared types. They show how this application reacts to them, not that
the real CLI sends them. Tool results come from the real ``review`` server and
the real ``inbox`` payload function.
"""

import itertools
import json
from decimal import Decimal

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from expense_reviewer.config import ReviewSettings
from expense_reviewer.hooks import ALLOWED_TOOLS, ReviewHooks
from expense_reviewer.inbox_server import claim_payload
from expense_reviewer.review_context import INBOX_READ_TOOL, review_tool
from expense_reviewer.sdk_evidence import RunMonitor
from tests.gate_helpers import proposal_for
from tests.mcp_helpers import ReviewToolTestCase

# Invented. It has the shape of a key and authenticates nothing.
FAKE_KEY = "sk-ant-api03-TEST-ONLY-not-a-real-key"
MODEL = "claude-test-model-1"


def settings(**changes):
    values = {
        "api_key": FAKE_KEY,
        "model": MODEL,
        "max_turns": 20,
        "max_budget_usd": Decimal("1.00"),
        "timeout_seconds": 60,
    }
    values.update(changes)
    return ReviewSettings(**values)


class HookTestCase(ReviewToolTestCase):
    """A started review with hooks, a monitor and a synthetic CLI."""

    def start(self, claim_id="CLM-3001"):
        context = super().start(claim_id)
        self.hooks = ReviewHooks(context)
        self.monitor = RunMonitor(self.hooks, settings())
        self._ids = itertools.count(1)
        return context

    # --- Synthetic SDK data ---------------------------------------------------

    def hook_input(self, event, tool_name, tool_input, tool_use_id, **extra):
        return {
            "hook_event_name": event,
            "session_id": self.context.session_id,
            "transcript_path": "unused",
            "cwd": str(self.paths.workspace),
            "tool_name": tool_name,
            "tool_input": tool_input,
            "tool_use_id": tool_use_id,
            **extra,
        }

    def init_data(self, **changes):
        data = {
            "tools": list(ALLOWED_TOOLS),
            "mcp_servers": [
                {"name": "inbox", "status": "connected"},
                {"name": "review", "status": "connected"},
            ],
            "plugins": [],
            "permissionMode": "dontAsk",
            "apiKeySource": "ANTHROPIC_API_KEY",
            "model": MODEL,
            "session_id": self.context.session_id,
            "cwd": str(self.paths.workspace.resolve()),
        }
        data.update(changes)
        return data

    def init_message(self, **changes):
        return SystemMessage(subtype="init", data=self.init_data(**changes))

    def result_message(self, **changes):
        values = {
            "subtype": "success",
            "duration_ms": 1,
            "duration_api_ms": 1,
            "is_error": False,
            "num_turns": 3,
            "session_id": self.context.session_id,
            "total_cost_usd": 0.05,
        }
        values.update(changes)
        return ResultMessage(**values)

    def use_message(self, call_id, name, tool_input, **changes):
        values = {
            "content": [ToolUseBlock(id=call_id, name=name, input=tool_input)],
            "model": MODEL,
            "session_id": self.context.session_id,
        }
        values.update(changes)
        return AssistantMessage(**values)

    @staticmethod
    def result_block_message(call_id, text, is_error=False):
        return UserMessage(
            content=[
                ToolResultBlock(
                    tool_use_id=call_id,
                    content=[{"type": "text", "text": text}],
                    is_error=is_error,
                )
            ]
        )

    # --- Playing the CLI ------------------------------------------------------

    async def pre(self, name, tool_input, call_id=None, **extra):
        """Both PreToolUse callbacks. Returns (call id, guard output)."""
        call_id = call_id or f"toolu_{next(self._ids):04d}"
        data = self.hook_input("PreToolUse", name, tool_input, call_id, **extra)
        decision = await self.hooks.guard(data, call_id, {"signal": None})
        await self.hooks.audit_attempt(data, call_id, {"signal": None})
        return call_id, decision

    async def post(self, call_id, name, tool_input, response, **extra):
        data = self.hook_input(
            "PostToolUse", name, tool_input, call_id, tool_response=response, **extra
        )
        return await self.hooks.post_tool_use(data, call_id, {"signal": None})

    async def post_failure(self, call_id, name, tool_input, error):
        data = self.hook_input(
            "PostToolUseFailure", name, tool_input, call_id, error=error
        )
        return await self.hooks.post_tool_use_failure(
            data, call_id, {"signal": None}
        )

    async def execute(self, name, tool_input):
        """Run the real tool: returns (result text, is_error)."""
        if name == INBOX_READ_TOOL:
            return json.dumps(claim_payload(self.context.load_claim())), False
        result = await self.call_raw(name.rsplit("__", 1)[1], tool_input)
        return result.content[0].text, bool(result.is_error)

    async def sdk_call(self, name, tool_input):
        """One whole tool call: hooks, real execution and stream messages."""
        call_id, decision = await self.pre(name, tool_input)
        self.monitor.observe(self.use_message(call_id, name, tool_input))
        if decision:
            reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
            self.monitor.observe(self.result_block_message(call_id, reason, True))
            return call_id, reason, True
        text, is_error = await self.execute(name, tool_input)
        if is_error:
            await self.post_failure(call_id, name, tool_input, text)
        else:
            await self.post(call_id, name, tool_input, [{"type": "text", "text": text}])
        self.monitor.observe(self.result_block_message(call_id, text, is_error))
        return call_id, text, is_error

    async def succeed(self, name, tool_input):
        _, text, is_error = await self.sdk_call(name, tool_input)
        self.assertFalse(is_error, text)
        return json.loads(text)

    async def full_review(self):
        """A complete, well-behaved synthetic run that saves a decision."""
        self.monitor.observe(self.init_message())
        claim = self.claim_args()
        digest = (await self.succeed(INBOX_READ_TOOL, claim))["claim_digest"]
        article = review_tool("read_policy_article")
        for article_id in ("EX-200", "EX-201"):
            await self.succeed(article, {"article_id": article_id})
        await self.succeed(review_tool("get_employee_record"), claim)
        await self.succeed(review_tool("find_related_claims"), claim)
        evaluation = (
            await self.succeed(review_tool("evaluate_claim"), self.evaluate_args(digest))
        )["evaluation"]
        for article_id in evaluation["policy_refs"]:
            await self.succeed(article, {"article_id": article_id})
        proposal = proposal_for(
            self.claim_id, self.context.latest_evaluation.evaluation, self.case.reply
        )
        await self.succeed(review_tool("save_decision"), proposal)
        self.monitor.observe(self.result_message())

    def audit_records(self):
        path = self.paths.audit / f"{self.claim_id}.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text("utf-8").splitlines()]
