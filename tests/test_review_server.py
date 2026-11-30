"""The in-process ``review`` server: registration, tools and safe errors.

Calls go through the ``mcp.server.Server`` that ``create_sdk_mcp_server``
returns, using the MCP client's in-memory connection. No model is involved.
"""

import json
import unittest
from unittest import mock

from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

from expense_reviewer import review_server
from expense_reviewer.config import PROJECT_ROOT, Paths
from expense_reviewer.review_server import (
    QUALIFIED_TOOL_NAMES,
    TOOL_NAMES,
    build_review_server,
)
from expense_reviewer.storage import read_json
from mcp import Client
from tests.mcp_helpers import ReviewToolTestCase, payload_of

EXPECTED_TOOLS = [
    "search_policy", "read_policy_article", "get_employee_record",
    "find_related_claims", "convert_to_usd", "evaluate_claim", "save_decision",
    "get_saved_decision",
]
ARGUMENTS = {
    "search_policy": ["query"],
    "read_policy_article": ["article_id"],
    "get_employee_record": ["claim_id"],
    "find_related_claims": ["claim_id"],
    "convert_to_usd": ["amount", "currency"],
    "evaluate_claim": ["claim_id", "claim_digest", "facts"],
    "save_decision": [
        "evaluation_id", "claim_id", "decision", "approved_amount_usd",
        "policy_refs", "flags", "reply_to_employee", "escalate_to",
    ],
    "get_saved_decision": ["claim_id"],
}
CLAIM_TOOLS = (
    "get_employee_record", "find_related_claims", "get_saved_decision"
)


class RegistrationTests(ReviewToolTestCase):
    async def listed(self):
        async with Client(self.server, mode="legacy") as client:
            return (await client.list_tools()).tools

    def test_server_configuration(self):
        config = build_review_server(self.start())
        self.assertEqual((config["type"], config["name"]), ("sdk", "review"))
        self.assertEqual(list(TOOL_NAMES), EXPECTED_TOOLS)
        self.assertEqual(QUALIFIED_TOOL_NAMES[0], "mcp__review__search_policy")
        self.assertNotIn("record_claim_update", TOOL_NAMES)

    async def test_registered_tools_and_descriptions(self):
        self.start()
        tools = await self.listed()
        self.assertEqual([t.name for t in tools], EXPECTED_TOOLS)
        for listed in tools:
            with self.subTest(listed.name):
                self.assertGreater(len(listed.description), 80)
                self.assertEqual(
                    listed.annotations.read_only_hint, listed.name != "save_decision"
                )

    async def test_input_schemas_are_explicit_and_closed(self):
        self.start()
        for listed in await self.listed():
            with self.subTest(listed.name):
                schema = listed.input_schema
                self.assertEqual(schema["type"], "object")
                self.assertIs(schema["additionalProperties"], False)
                self.assertEqual(schema["required"], ARGUMENTS[listed.name])
                extra = set(schema["properties"]) - set(schema["required"])
                self.assertEqual(
                    extra,
                    {"escalation_reason"} if listed.name == "save_decision" else set(),
                )

    async def test_no_tool_accepts_host_state_paths_or_an_employee(self):
        self.start()
        forbidden = (
            "employee", "path", "file", "directory", "ledger", "revision",
            "session", "evaluation_record", "command",
        )

        def names(schema):
            if isinstance(schema, dict):
                yield from schema.get("properties", {})
                for value in schema.values():
                    yield from names(value)
            elif isinstance(schema, list):
                for value in schema:
                    yield from names(value)

        for listed in await self.listed():
            for name in set(names(listed.input_schema)) - {"reply_to_employee"}:
                for word in forbidden:
                    self.assertNotIn(word, name, listed.name)

    async def test_dispatch_through_the_sdk_control_bridge(self):
        """The JSON-RPC route the SDK uses for the CLI (a private SDK class)."""
        self.start()
        bridge = SdkMcpBridge("review", self.server)

        async def request(number, method, params):
            reply = await bridge.handle(
                {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
            )
            return reply["result"]

        try:
            started = await request(1, "initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "bridge-test", "version": "1"},
            })
            await bridge.handle(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}
            )
            listed = await request(2, "tools/list", {})
            good = await request(3, "tools/call", {
                "name": "read_policy_article",
                "arguments": {"article_id": "EX-200"},
            })
            bad = await request(4, "tools/call", {
                "name": "read_policy_article",
                "arguments": {"article_id": "EX-999"},
            })
        finally:
            await bridge.aclose()
        self.assertEqual(started["serverInfo"]["name"], "review")
        self.assertEqual([t["name"] for t in listed["tools"]], EXPECTED_TOOLS)
        self.assertFalse(good.get("isError", False))
        self.assertTrue(bad["isError"])
        self.assertEqual(len(self.context.ledger.entries), 1)

    async def test_unknown_tool(self):
        self.start()
        result = await self.call_raw("record_claim_update", {})
        self.assertTrue(result.is_error)
        self.assertEqual(self.context.ledger.entries, ())

    async def test_schema_violations_never_reach_a_handler(self):
        self.start()
        await self.sdk_rejects("search_policy", {})
        await self.sdk_rejects("search_policy", {"query": 7})
        await self.sdk_rejects("search_policy", {"query": "x" * 201})
        await self.sdk_rejects("read_policy_article", {"article_id": None})
        await self.sdk_rejects("convert_to_usd", {"amount": 45.0, "currency": "EUR"})
        for name in CLAIM_TOOLS:
            await self.sdk_rejects(name, self.claim_args(employee="Mei Tan"))
        await self.sdk_rejects(
            "evaluate_claim", {**self.evaluate_args("d"), "records": {}}
        )
        await self.sdk_rejects(
            "evaluate_claim",
            self.evaluate_args("d", {"items": [], "employee": "Mei Tan"}),
        )
        await self.sdk_rejects(
            "evaluate_claim",
            self.evaluate_args("d", {"items": [{"kind": "magic", "description": "x",
                                                "amount": "1", "quote": "x"}]}),
        )
        proposal = {**self.case.proposal}
        for changes in (
            {"expected_revision": 0}, {"evaluation": {}}, {"ledger": []},
            {"facts": self.case.facts}, {"decision": "pay"},
            {"approved_amount_usd": 198}, {"flags": ["invented"]},
        ):
            await self.sdk_rejects("save_decision", {**proposal, **changes})

    async def test_handlers_check_arguments_without_the_sdk(self):
        """Defence in depth: the same refusals when a handler is called directly."""
        context = self.start()
        tools = {t.name: t for t in review_server.build_tools(context)}
        for arguments in (
            {}, {"claim_id": 3}, {"claim_id": self.claim_id, "employee": "x"}, None,
            {"claim_id": "C" * 500},
        ):
            result = await tools["get_employee_record"].handler(arguments)
            self.assertTrue(result["is_error"])
            data = json.loads(result["content"][0]["text"])
            self.assertEqual(data["error"]["code"], "INVALID_ARGUMENTS")
        self.assertEqual(context.ledger.entries, ())


class PolicyToolTests(ReviewToolTestCase):
    async def test_search(self):
        self.start()
        data = await self.ok("search_policy", {"query": "hotel nightly limit"})
        self.assertEqual(data["results"][0]["article_id"], "EX-202")
        self.assertLessEqual(len(data["results"]), 4)
        self.assertEqual(
            set(data["results"][0]), {"article_id", "title", "tags", "snippet"}
        )

    async def test_search_without_a_match_lists_the_articles(self):
        self.start()
        data = await self.ok("search_policy", {"query": "zzzzqqq"})
        self.assertEqual(data["results"], [])
        self.assertEqual(len(data["available_articles"]), 7)
        await self.refused("search_policy", {"query": "   "}, "EMPTY_QUERY")

    async def test_read_article(self):
        self.start()
        data = await self.ok("read_policy_article", {"article_id": "EX-203"})
        self.assertIn("EX-203", data["text"])
        self.assertEqual(data["article_id"], "EX-203")

    async def test_unknown_article_and_traversal(self):
        self.start()
        for article_id in ("EX-999", "../employees", "ex-200", "data/kb", ""):
            error = await self.refused(
                "read_policy_article", {"article_id": article_id}, "ARTICLE_NOT_FOUND"
            )
            self.assertIn("EX-206", error["hint"])
            self.assertNotIn("E-10", json.dumps(error))


class RecordToolTests(ReviewToolTestCase):
    async def test_employee_record_is_minimal(self):
        self.start("CLM-3001")
        data = await self.ok("get_employee_record", self.claim_args())
        self.assertEqual(
            data,
            {"ok": True, "found": True, "first_name": "Daniel", "grade": "L1",
             "monthly_cap_usd": "1500.00", "month_to_date_usd": "400.00",
             "cited_preapproval": None},
        )

    async def test_another_employees_preapproval_shows_nothing(self):
        # CLM-3004 cites an approval that is on Asha Verma's record.
        self.start("CLM-3004")
        data = await self.ok("get_employee_record", self.claim_args())
        self.assertEqual(
            data["cited_preapproval"],
            {"id": "PA-5002", "on_record": False, "type": None, "max_usd": None},
        )
        self.assertNotIn("Asha", json.dumps(data))

    async def test_own_cited_preapproval_and_no_others(self):
        from expense_reviewer.models import Claim
        from expense_reviewer.review_context import ReviewContext
        from expense_reviewer.storage import ClaimStore
        from tests.helpers import claim_data

        claim = Claim.model_validate(
            claim_data(employee="Mei Tan", description="Monitor, approved pa-5001.")
        )
        ClaimStore(self.paths).save(claim)
        self.claim_id = claim.id
        self.context = ReviewContext.start(self.paths, claim.id)
        self.server = build_review_server(self.context)["instance"]
        data = await self.ok("get_employee_record", self.claim_args())
        self.assertEqual(
            data["cited_preapproval"],
            {"id": "PA-5001", "on_record": True, "type": "equipment",
             "max_usd": "850.00"},
        )
        self.assertNotIn("PA-5003", json.dumps(data))

    async def test_unknown_employee_is_a_normal_result(self):
        from expense_reviewer.models import Claim
        from expense_reviewer.review_context import ReviewContext
        from expense_reviewer.storage import ClaimStore
        from tests.helpers import claim_data

        claim = Claim.model_validate(claim_data(employee="Nobody Known"))
        ClaimStore(self.paths).save(claim)
        self.claim_id = claim.id
        self.context = ReviewContext.start(self.paths, claim.id)
        self.server = build_review_server(self.context)["instance"]
        data = await self.ok("get_employee_record", self.claim_args())
        self.assertEqual(data, {"ok": True, "found": False})

    async def test_no_record_tool_reveals_other_employees(self):
        directory = read_json(Paths().employees_file)
        past = read_json(Paths().past_claims_file)
        for claim_id in sorted(self.samples):
            with self.subTest(claim_id):
                self.start(claim_id)
                text = ""
                for name in ("get_employee_record", "find_related_claims"):
                    text += json.dumps(await self.ok(name, self.claim_args()))
                own = self.context.employee
                for name, record in directory.items():
                    if name.startswith("_"):
                        continue
                    # Managers, notes, cost centres and ids are never returned.
                    for private in (record["employee_id"], record["manager"],
                                    record["cost_center"], record["notes"]):
                        self.assertNotIn(private, text)
                    if name != own:
                        self.assertNotIn(name, text)
                for entry in past:
                    if entry["employee"] != own:
                        self.assertNotIn(entry["id"], text)

    async def test_related_claims_duplicate(self):
        self.start("CLM-3007")
        data = await self.ok("find_related_claims", self.claim_args())
        self.assertEqual([c["id"] for c in data["duplicates"]], ["C-9004"])
        self.assertEqual(data["same_vendor_same_day_total_usd"], "34.80")
        self.assertEqual(data["duplicates"][0]["amount"], "1450.00")
        self.assertNotIn("employee", data["duplicates"][0])

    async def test_related_claims_split(self):
        self.start("CLM-3005")
        data = await self.ok("find_related_claims", self.claim_args())
        self.assertEqual(data["duplicates"], [])
        self.assertEqual(
            [c["id"] for c in data["same_vendor_same_day"]], ["C-9101", "C-9102"]
        )
        self.assertEqual(data["same_vendor_same_day_total_usd"], "423.00")
        self.assertEqual(data["warnings"], [])

    async def test_related_claims_without_a_rate(self):
        from expense_reviewer.models import Claim
        from expense_reviewer.review_context import ReviewContext
        from expense_reviewer.storage import ClaimStore
        from tests.helpers import claim_data

        claim = Claim.model_validate(claim_data(currency="JPY"))
        ClaimStore(self.paths).save(claim)
        self.claim_id = claim.id
        self.context = ReviewContext.start(self.paths, claim.id)
        self.server = build_review_server(self.context)["instance"]
        data = await self.ok("find_related_claims", self.claim_args())
        self.assertIsNone(data["same_vendor_same_day_total_usd"])
        self.assertEqual(len(data["warnings"]), 1)


class ConversionToolTests(ReviewToolTestCase):
    async def test_exact_half_up_conversion(self):
        self.start()
        for amount, currency, usd in (
            ("45.00", "EUR", "49.50"), ("795", "gbp", "1033.50"),
            ("1450.00", "INR", "17.40"), ("0.05", "EUR", "0.06"),
            ("10.50", "USD", "10.50"),
        ):
            with self.subTest(amount=amount, currency=currency):
                data = await self.ok(
                    "convert_to_usd", {"amount": amount, "currency": currency}
                )
                self.assertEqual(data["amount_usd"], usd)
                self.assertEqual(data["currency"], currency.upper())
                self.assertIsInstance(data["rate"], str)

    async def test_bad_amounts_and_currencies(self):
        self.start()
        for amount in ("abc", "-1", "0", "1.234", "NaN", "1e9", "1,000", ""):
            await self.refused(
                "convert_to_usd", {"amount": amount, "currency": "EUR"},
                "INVALID_AMOUNT",
            )
        for currency in ("JPY", "_about", "", "../x"):
            error = await self.refused(
                "convert_to_usd", {"amount": "1.00", "currency": currency},
                "UNSUPPORTED_CURRENCY",
            )
            self.assertIn("EUR, GBP, INR, USD", error["hint"])


class AuthorizationTests(ReviewToolTestCase):
    async def test_only_the_bound_claim(self):
        self.sample("CLM-3004")  # another stored claim
        self.start("CLM-3001")
        digest = self.case.evaluation.claim_digest
        calls = {name: {} for name in CLAIM_TOOLS}
        calls["evaluate_claim"] = self.evaluate_args(digest)
        calls["save_decision"] = self.case.proposal
        for name, arguments in calls.items():
            with self.subTest(name):
                for other in ("CLM-3004", "CLM-9999"):
                    await self.refused(
                        name, {**arguments, "claim_id": other},
                        "CLAIM_NOT_AUTHORIZED",
                    )
                for bad in ("../CLM-3004", "CLM-3001/../CLM-3004", "data"):
                    await self.refused(
                        name, {**arguments, "claim_id": bad}, "INVALID_CLAIM_ID"
                    )
        self.assert_nothing_saved()

    async def test_missing_claim_after_the_review_started(self):
        self.start()
        (self.inbox / f"{self.claim_id}.json").unlink()
        for name in CLAIM_TOOLS:
            await self.refused(name, self.claim_args(), "CLAIM_NOT_FOUND")

    async def test_corrupt_claim(self):
        self.start()
        (self.inbox / f"{self.claim_id}.json").write_text("{", encoding="utf-8")
        await self.refused("get_employee_record", self.claim_args(), "CLAIM_CORRUPT")

    async def test_employee_cannot_be_switched(self):
        self.start("CLM-3001")
        path = self.inbox / f"{self.claim_id}.json"
        path.write_text(
            path.read_text(encoding="utf-8").replace("Daniel Okafor", "Mei Tan"),
            encoding="utf-8",
        )
        self.assertEqual(self.context.employee, "Daniel Okafor")
        with self.assertRaises(AttributeError):
            self.context.employee = "Mei Tan"
        with self.assertRaises(AttributeError):
            self.context.claim_id = "CLM-3002"
        for name in CLAIM_TOOLS:
            error = await self.refused(name, self.claim_args(), "CLAIM_CHANGED")
            self.assertNotIn("Mei", json.dumps(error))


class SanitizedErrorTests(ReviewToolTestCase):
    def assert_safe(self, error):
        text = json.dumps(error)
        for secret in (str(self.root), str(PROJECT_ROOT), "Traceback", "SECRET",
                       "\\\\", ".json"):
            self.assertNotIn(secret, text)

    async def test_unexpected_exception(self):
        self.start()
        secret = RuntimeError(f"SECRET at {PROJECT_ROOT}")
        with mock.patch.object(review_server, "load_records", side_effect=secret):
            with self.assertLogs("expense_reviewer.review_server", "ERROR") as logs:
                error = await self.refused(
                    "get_employee_record", self.claim_args(), "INTERNAL_ERROR"
                )
        self.assert_safe(error)
        self.assertNotIn("SECRET", "".join(logs.output))

    async def test_unreadable_reference_data_and_policy(self):
        empty = self.root / "empty-data"
        empty.mkdir()
        self.start()
        broken = Paths(runtime_dir=self.runtime, data_dir=empty)
        with mock.patch.object(self.context, "_paths", broken):
            for name, arguments, code in (
                ("get_employee_record", self.claim_args(),
                 "REFERENCE_DATA_UNAVAILABLE"),
                ("search_policy", {"query": "hotel"}, "POLICY_UNAVAILABLE"),
                ("read_policy_article", {"article_id": "EX-200"},
                 "POLICY_UNAVAILABLE"),
            ):
                self.assert_safe(await self.refused(name, arguments, code))


if __name__ == "__main__":
    unittest.main()
