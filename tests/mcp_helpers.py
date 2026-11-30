"""MCP test support: local clients for both servers. No model or API is involved."""

import contextlib
import json
import os
import unittest

from mcp import Client, ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from expense_reviewer.inbox_server import claim_payload, stdio_config
from expense_reviewer.review_context import ReviewContext
from expense_reviewer.review_server import build_review_server
from tests.gate_helpers import GateTestCase, proposal_for, verified_for


def payload_of(result):
    """The JSON object in a tool result, or None for plain SDK/MCP error text."""
    text = result.content[0].text
    try:
        return json.loads(text)
    except ValueError:
        return None


@contextlib.asynccontextmanager
async def inbox_session(paths, claim_id, errlog):
    """A real stdio connection to the inbox server in its own process."""
    config = stdio_config(paths, claim_id)
    parameters = StdioServerParameters(
        command=config["command"], args=config["args"], env=config["env"]
    )
    async with stdio_client(parameters, errlog=errlog) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=30) as session:
            initialized = await session.initialize()
            yield session, initialized


def without_api_keys():
    return {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}


class ReviewToolTestCase(GateTestCase, unittest.IsolatedAsyncioTestCase):
    """Calls ``review`` tools through the server the SDK factory builds."""

    def start(self, claim_id="CLM-3001"):
        """Store a sample claim and start a review of it."""
        self.case = self.sample(claim_id)
        self.claim_id = claim_id
        self.context = ReviewContext.start(self.paths, claim_id)
        self.server = build_review_server(self.context)["instance"]
        return self.context

    async def call_raw(self, name, arguments):
        async with Client(self.server, mode="legacy") as client:
            return await client.call_tool(name, arguments)

    async def ok(self, name, arguments):
        result = await self.call_raw(name, arguments)
        self.assertFalse(result.is_error, result.content[0].text)
        data = payload_of(result)
        self.assertIs(data["ok"], True)
        return data

    async def refused(self, name, arguments, code):
        """The call is an error result carrying the envelope with ``code``."""
        before = len(self.context.ledger.entries)
        result = await self.call_raw(name, arguments)
        text = result.content[0].text
        self.assertTrue(result.is_error, text)
        data = payload_of(result)
        self.assertIsNotNone(data, text)
        self.assertEqual(set(data), {"ok", "error"}, text)
        self.assertEqual(set(data["error"]), {"code", "message", "hint"}, text)
        self.assertEqual(data["error"]["code"], code, text)
        self.assertEqual(len(self.context.ledger.entries), before, "evidence recorded")
        return data["error"]

    async def sdk_rejects(self, name, arguments):
        """Refused by the SDK's schema check, before any handler runs."""
        before = len(self.context.ledger.entries), self.context.rejected_saves
        result = await self.call_raw(name, arguments)
        self.assertTrue(result.is_error)
        self.assertIn("Input validation error", result.content[0].text)
        after = len(self.context.ledger.entries), self.context.rejected_saves
        self.assertEqual(after, before)

    # --- Review steps ---------------------------------------------------------

    def claim_args(self, **extra):
        return {"claim_id": self.claim_id, **extra}

    def record_read(self):
        """Hand the host the result the inbox server would return."""
        text = json.dumps(claim_payload(self.context.load_claim()))
        self.assertTrue(self.context.record_inbox_result(text, is_error=False))
        return json.loads(text)["claim_digest"]

    async def gather(self, skip=(), articles=("EX-200", "EX-201")):
        """Make the evidence calls, except the ones named in ``skip``."""
        digest = None
        if "read_claim" not in skip:
            digest = self.record_read()
        for article_id in articles:
            await self.ok("read_policy_article", {"article_id": article_id})
        for name in ("get_employee_record", "find_related_claims"):
            if name not in skip:
                await self.ok(name, self.claim_args())
        return digest or self.case.evaluation.claim_digest

    def evaluate_args(self, digest, facts=None):
        return self.claim_args(claim_digest=digest, facts=facts or self.case.facts)

    async def evaluate(self, digest, facts=None):
        data = await self.ok("evaluate_claim", self.evaluate_args(digest, facts))
        return data["evaluation"]

    async def ready_to_save(self):
        """Gather, evaluate and read every cited article. Returns the proposal."""
        evaluation = await self.evaluate(await self.gather())
        for article_id in evaluation["policy_refs"]:
            await self.ok("read_policy_article", {"article_id": article_id})
        return proposal_for(
            self.claim_id, self.context.latest_evaluation.evaluation, self.case.reply
        )

    def assert_nothing_saved(self):
        self.assertEqual(self.runtime_files(), {})
        self.assertIsNone(self.context.pending)
        self.assertIsNone(self.context.published)

    def publish(self):
        """What the host does after verifying a run; no run is verified here."""
        return self.context.publish(verified_for(self.context))
