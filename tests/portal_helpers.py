"""Portal test support. Offline: a temporary runtime and the **fake** CLI."""

import types
from datetime import datetime, timedelta, timezone
from unittest import mock

from expense_reviewer import config, review_cli, ui_service
from expense_reviewer.enterprise import (
    admin_service,
    employee_chat,
    employee_service,
    finance_service,
    setup_demo,
    workflow,
)
from expense_reviewer.enterprise.core import Portal
from expense_reviewer.enterprise.paths import PortalPaths
from expense_reviewer.engine import claim_digest
from expense_reviewer.review_context import ReviewContext
from expense_reviewer.save_gate import SaveGate
from tests.fake_cli import ScriptedCli, forbid_real_cli
from tests.followup_helpers import COMPLETE_FACTS, INCOMPLETE_FACTS, TRIPWIRE_NOTE
from tests.gate_helpers import SAMPLE_REPLIES, GateTestCase
from tests.test_agent_config import environment

PASSWORD = "demo-password-123"


class Clock:
    def __init__(self):
        self.offset = timedelta()

    def __call__(self):
        return datetime.now(timezone.utc) + self.offset


class PortalCase(GateTestCase):
    """A portal with the demo accounts, all with the same test password."""

    def setUp(self):
        super().setUp()
        forbid_real_cli(self)
        self.paths = PortalPaths(runtime_dir=self.runtime.resolve())
        self.inbox = self.paths.inbox
        self.clock = Clock()
        self.portal = Portal(self.paths, self.clock)
        self.gate = SaveGate(self.paths)
        setup_demo.initialize(self.portal, password=lambda: PASSWORD)
        self.patch(ui_service, "REQUESTS", ui_service.LiveRequests())
        self.patch(employee_chat, "CONVERSATIONS", employee_chat.Conversations())
        self.patch(config, "ENV_FILE", self.root / "no.env")
        patcher = mock.patch.dict("os.environ", environment(), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def login(self, username):
        return self.portal.auth.login(username, PASSWORD)

    # --- Claims ---------------------------------------------------------------

    def answers(self, **changes):
        values = {
            "expense_date": (
                datetime.now(timezone.utc).date() - timedelta(days=5)
            ).isoformat(),
            "category": "meals",
            "vendor": "Bistro 44",
            "amount": "198.00",
            "currency": "USD",
            "receipt": "attached",
            "pre_approval": "",
            "description": "Lunch with Acme Corp. Receipt attached. No alcohol.",
        }
        values.update(changes)
        return values

    def submit(self, token, **changes):
        result = employee_service.create_claim(self.portal, token, self.answers(**changes))
        self.assertEqual(result.errors, ())
        return result.claim

    def state(self, claim_id):
        return workflow.load_state(self.portal, claim_id)

    def ai_decides(self, sample_id):
        """A verified AI recommendation for a sample claim, through the save gate."""
        case = self.sample(sample_id)
        self.save(case, expected_revision=self.gate.current_revision(sample_id))
        return case

    # --- Live requests with the fake CLI --------------------------------------

    def needs_information_case(self, claim):
        """The scripted model reading for a claim that lacks the attendees."""
        notes = {"tripwire_notes": [TRIPWIRE_NOTE]}
        first = self.build(
            claim,
            {**INCOMPLETE_FACTS, **notes},
            SAMPLE_REPLIES["CLM-3004"].replace("Hi Lucas,", "Hi Daniel,"),
        )
        complete = types.SimpleNamespace(
            facts={**COMPLETE_FACTS, **notes}, reply=SAMPLE_REPLIES["CLM-3001"]
        )
        return first, complete

    def play(self, script, case, *, parent=None):
        contexts, real_start = [], ReviewContext.start.__func__

        def start(cls, *args, **kwargs):
            contexts.append(real_start(cls, *args, **kwargs))
            return contexts[-1]

        self.patch(ReviewContext, "start", classmethod(start))
        self.patch(
            review_cli,
            "transport_factory",
            lambda: ScriptedCli(contexts[-1], case, script, persist={"parent": parent}),
        )

    def run_ai(self, token, claim_id, kind, question=None):
        request = finance_service.start_ai_request(
            self.portal, token, claim_id, kind, question
        )
        self.assertTrue(request.finished.wait(60), "the request did not finish")
        return request

    # --- Decisions ------------------------------------------------------------

    def draft(self, token, claim_id, decision, **changes):
        state = self.state(claim_id)
        amount = state.ai.amount if decision == "approve" else None
        options = finance_service.decision_options(self.portal, token, claim_id)
        target = "none"
        if decision == "escalate":
            target = options.required_target or "manager"
        response = finance_service.proposed_responses(
            self.portal, token, claim_id, decision, amount or finance_service.ZERO
        )["Standard template"]
        response = response.replace("[write the reason]", "the policy does not allow it")
        response = response.replace("[write what is needed]", "the names of the guests")
        values = {
            "claim_id": claim_id,
            "ai_revision": state.ai.revision or 0,
            "claim_digest": claim_digest(state.claim),
            "decision": decision,
            "amount_text": "" if amount is None else str(amount),
            "escalate_to": target,
            "justification": "Checked against the policy and the receipt.",
            "response": response,
        }
        values.update(changes)
        return finance_service.Draft(**values)

    def decide(self, token, claim_id, decision, *, publish=True, **changes):
        return finance_service.record_decision(
            self.portal, token, self.draft(token, claim_id, decision, **changes),
            publish=publish,
        )

    def all_text(self):
        """Every file the portal wrote, as one string."""
        return "\n".join(
            p.read_text("utf-8", errors="replace")
            for p in self.runtime.rglob("*")
            if p.is_file()
        )

    def new_admin(self, token):
        return admin_service.create_account(
            self.portal, token, username="admin.two", display_name="Second Admin",
            role="administrator",
        )
