"""Support for follow-up tests: a claim that new information can resolve.

Everything here runs against the **fake** CLI and **synthetic** transcripts.
"""

import asyncio
import types
import unittest
from datetime import datetime, timezone
from decimal import Decimal

from expense_reviewer import sessions
from expense_reviewer.agent import run_follow_up, run_review
from expense_reviewer.models import Claim, format_timestamp
from expense_reviewer.review_context import (
    INBOX_READ_TOOL,
    ReviewContext,
    TurnMode,
    review_tool,
)
from expense_reviewer.storage import SupplementStore
from tests.fake_cli import ScriptedCli, forbid_real_cli, good_run
from tests.gate_helpers import SAMPLE_REPLIES, GateTestCase
from tests.helpers import claim_data
from tests.sample_facts import facts, item
from tests.sdk_helpers import settings

CLAIM = "CLM-TEST-3001"
ARTICLE = review_tool("read_policy_article")
EVALUATE = review_tool("evaluate_claim")
SAVE = review_tool("save_decision")
SAVED = review_tool("get_saved_decision")

# What is added after intake, and the facts it makes possible.
NEW_INFORMATION = (
    "The two guests were Jim Rowe and Lena Park of Acme Corp, to talk through "
    "their renewal."
)
INCOMPLETE_FACTS = facts(
    item("business_meal", "Lunch with Acme Corp", "198.00", "Lunch with Acme Corp",
         alcohol="none")
)
COMPLETE_FACTS = facts(
    item(
        "business_meal", "Lunch with Acme Corp", "198.00", "Lunch with Acme Corp",
        people_count=3, attendees=["Jim Rowe", "Lena Park"],
        guest_organisation="Acme Corp",
        business_purpose="to talk through their renewal", alcohol="none",
    )
)
TRIPWIRE_NOTE = {
    "term": "alcohol",
    "quote": "No alcohol.",
    "explanation": "The claim states that there was no alcohol.",
}


def incomplete_claim(**changes):
    return Claim.model_validate(
        claim_data(
            **{
                "id": CLAIM,
                "employee": "Daniel Okafor",
                "vendor": "Bistro 44",
                "amount": Decimal("198.00"),
                "description": "Lunch with Acme Corp. Receipt attached. No alcohol.",
                **changes,
            }
        )
    )


def supplement(paths, claim_id, text=NEW_INFORMATION, revision=1):
    return SupplementStore(paths).add(
        claim_id,
        text,
        confirmed_at=format_timestamp(
            __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
        ),
        decision_revision=revision,
        session_id="test-session",
    )


# --- Scripts ------------------------------------------------------------------


def answering(text, **result):
    """A question turn that looks up the decision and answers."""

    async def script(driver):
        await driver.init()
        await driver.ok(SAVED, driver.claim)
        driver.result(result=text, num_turns=2, **result)

    return script


async def reevaluate(driver, **result):
    """A well-behaved reevaluation: fresh lookups, evaluation and proposal."""
    await driver.init()
    await driver.save()
    driver.result(result="Saved.", **result)


class FollowUpCase(GateTestCase, unittest.IsolatedAsyncioTestCase):
    """A reviewed claim that needs information, with its saved session."""

    def setUp(self):
        super().setUp()
        forbid_real_cli(self)
        noted = {"tripwire_notes": [TRIPWIRE_NOTE]}
        self.case = self.build(
            incomplete_claim(),
            {**INCOMPLETE_FACTS, **noted},
            SAMPLE_REPLIES["CLM-3004"].replace("Hi Lucas,", "Hi Daniel,"),
        )
        self.complete = types.SimpleNamespace(
            facts={**COMPLETE_FACTS, **noted}, reply=SAMPLE_REPLIES["CLM-3001"]
        )
        self.lines = []

    async def review(self, claim_id=CLAIM, case=None, persist=True):
        """A simulated verified review that leaves a synthetic transcript."""
        context = ReviewContext.start(self.paths, claim_id)
        cli = ScriptedCli(
            context, case or self.case, good_run,
            persist={"parent": None} if persist else None,
        )
        outcome = await asyncio.wait_for(
            run_review(context, settings(), transport=cli, environ={}), 60
        )
        if cli.script_error is not None:
            raise cli.script_error
        return context, outcome

    async def turn(
        self, script, *, question="Why was this decided?", mode=TurnMode.QUESTION,
        history="resume", limits=None, cancel=None, case=None, **cli_options,
    ):
        """One follow-up. ``history`` is what the fake does with the transcript."""
        head = sessions.load_record(self.paths, CLAIM).session_id
        self.context = ReviewContext.start(self.paths, CLAIM, mode=mode)
        persist = {"resume": {"parent": head}, "fresh": {"parent": None}, None: None}
        self.cli = ScriptedCli(
            self.context, case or self.case, script,
            persist=persist[history], **cli_options,
        )
        outcome = await asyncio.wait_for(
            run_follow_up(
                self.context,
                settings(**(limits or {})),
                question=question if mode is TurnMode.QUESTION else None,
                transport=self.cli,
                show=self.lines.append,
                cancel=cancel,
                environ={},
            ),
            60,
        )
        if self.cli.script_error is not None:
            raise self.cli.script_error
        return outcome

    async def reevaluation(self, script=reevaluate, **options):
        options.setdefault("case", self.complete)
        return await self.turn(script, mode=TurnMode.REEVALUATION, **options)

    def record(self, claim_id=CLAIM):
        return sessions.load_record(self.paths, claim_id)

    def open(self, claim_id=CLAIM):
        return sessions.open_session(self.paths, claim_id, settings())

    def decision_files(self):
        """The deliverables and review records, byte for byte."""
        return {
            name: content
            for name, content in self.runtime_files().items()
            if name.startswith(("outbox/", "sessions/reviews/"))
        }
