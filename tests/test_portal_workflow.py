"""The claim lifecycle, human decisions and administration. Offline.

The lifecycle test runs the real review orchestration, verification, save gate
and follow-up session against the **fake** CLI with synthetic transcripts.
"""

import dataclasses
import json
import unittest
from decimal import Decimal

from expense_reviewer import ui_service
from expense_reviewer.config import Paths
from expense_reviewer.enterprise import (
    admin_service,
    employee_service,
    finance_service,
)
from expense_reviewer.enterprise.auth import AuthenticationError
from expense_reviewer.enterprise.core import Portal, ServiceError
from expense_reviewer.enterprise.workflow import Status, ai_history
from expense_reviewer.records import load_records
from tests.fake_cli import good_run, no_decision
from tests.followup_helpers import NEW_INFORMATION, reevaluate
from tests.portal_helpers import PortalCase
from tests.test_application import data_hashes

EMPLOYEE = "daniel.okafor"
REVIEW = ui_service.RequestKind.REVIEW
REEVALUATION = ui_service.RequestKind.REEVALUATION
SECRET_NOTE = "INTERNAL: the reviewer's private reasoning."


class LifecycleTests(PortalCase):
    def employee_sees(self, token, claim_id):
        return employee_service.my_claim(self.portal, token, claim_id)

    def assert_private(self, token, claim_id, *secrets):
        shown = repr(self.employee_sees(token, claim_id))
        for secret in secrets:
            self.assertNotIn(secret, shown)

    def test_the_whole_lifecycle(self):
        before = data_hashes()
        employee, finance = self.login(EMPLOYEE), self.login("finance")
        claim = self.submit(employee)
        self.assertEqual(self.state(claim.id).status, Status.SUBMITTED)
        queue, _ = finance_service.queue(self.portal, finance, search=claim.id)
        self.assertEqual([s.claim.id for s in queue], [claim.id])
        with self.assertRaisesRegex(ServiceError, "verified AI recommendation"):
            self.decide(finance, claim.id, "needs_info")

        first, complete = self.needs_information_case(claim)
        self.play(good_run, first)
        request = self.run_ai(finance, claim.id, REVIEW)
        self.assertEqual(ui_service.request_state(request), ui_service.State.PUBLISHED)
        state = self.state(claim.id)
        self.assertEqual(state.status, Status.PENDING_HUMAN_REVIEW)
        self.assertEqual(state.ai.outcome, "needs_info")
        # An AI recommendation is not a decision the employee can see.
        view = self.employee_sees(employee, claim.id)
        self.assertEqual((view.decisions, view.authorized_amount_usd), ((), None))
        self.assert_private(employee, claim.id, first.reply.splitlines()[2])
        first_record = (self.paths.reviews / claim.id / "r1.json").read_bytes()

        # A saved but unpublished human decision stays private too.
        draft = self.decide(
            finance, claim.id, "needs_info", publish=False, justification=SECRET_NOTE
        )
        self.assertFalse(draft.published)
        self.assertEqual(self.state(claim.id).status, Status.PENDING_HUMAN_REVIEW)
        self.assertEqual(self.employee_sees(employee, claim.id).decisions, ())
        finance_service.publish_decision(
            self.portal, finance, claim.id, draft.decision_id
        )
        self.assertEqual(self.state(claim.id).status, Status.NEEDS_INFORMATION)
        view = self.employee_sees(employee, claim.id)
        self.assertEqual(view.decisions[-1].response, draft.response)
        self.assert_private(employee, claim.id, SECRET_NOTE, "finance'")
        with self.assertRaisesRegex(ServiceError, "already published"):
            finance_service.publish_decision(
                self.portal, finance, claim.id, draft.decision_id
            )

        # Preview writes nothing; only the confirmed text is recorded.
        text = employee_service.check_information(
            self.portal, employee, claim.id, f"  {NEW_INFORMATION}  "
        )
        self.assertEqual(self.state(claim.id).claim.supplements, ())
        with self.assertRaisesRegex(ServiceError, "differs from the preview"):
            employee_service.add_information(
                self.portal, employee, claim.id, f"{text} "
            )
        employee_service.add_information(self.portal, employee, claim.id, text)
        state = self.state(claim.id)
        self.assertEqual(state.status, Status.INFORMATION_SUBMITTED)
        self.assertEqual([s.text for s in state.claim.supplements], [NEW_INFORMATION])
        self.assertEqual(finance_service.dashboard(self.portal, finance).new_information, 1)
        # The outdated recommendation cannot support a decision.
        with self.assertRaisesRegex(ServiceError, "does not reflect"):
            self.decide(finance, claim.id, "reject")

        # A failed run is not a review.
        record = self.portal.events("ai")[-1]
        self.assertEqual(record["published_revision"], 1)
        parent = json.loads(
            (self.paths.session_records / f"{claim.id}.json").read_text("utf-8")
        )["session_id"]
        self.play(no_decision, complete, parent=parent)
        failed = self.run_ai(finance, claim.id, REEVALUATION)
        self.assertNotEqual(ui_service.request_state(failed), ui_service.State.PUBLISHED)
        self.assertEqual(self.state(claim.id).status, Status.INFORMATION_SUBMITTED)

        self.play(reevaluate, complete, parent=parent)
        self.run_ai(finance, claim.id, REEVALUATION)
        state = self.state(claim.id)
        self.assertEqual(
            (state.status, state.ai.outcome, state.ai.revision),
            (Status.PENDING_HUMAN_REVIEW, "approve", 2),
        )
        # Until the new decision is published, only the old one is visible.
        view = self.employee_sees(employee, claim.id)
        self.assertEqual([d.decision for d in view.decisions], ["needs_info"])

        self.decide(finance, claim.id, "approve", justification="")
        view = self.employee_sees(employee, claim.id)
        self.assertEqual(view.status, Status.APPROVED)
        self.assertEqual(view.authorized_amount_usd, Decimal("198.00"))
        self.assertEqual(
            [d.decision for d in view.decisions], ["needs_info", "approve"]
        )
        self.assert_private(employee, claim.id, SECRET_NOTE)
        self.assertEqual(
            employee_service.dashboard(self.portal, employee).authorized_usd,
            Decimal("198.00"),
        )
        with self.assertRaisesRegex(ServiceError, "approved decision"):
            employee_service.check_information(self.portal, employee, claim.id, "x")

        # History is kept, and the first AI record was never rewritten.
        self.assertEqual([r.revision for r in ai_history(self.portal, claim.id)], [1, 2])
        self.assertEqual(
            (self.paths.reviews / claim.id / "r1.json").read_bytes(), first_record
        )
        old, new = self.state(claim.id).decisions
        self.assertEqual((old.ai_revision, new.ai_revision), (1, 2))
        self.assertEqual((new.reviewer, new.published_by), ("finance", "finance"))
        self.assertTrue(new.decided_at and new.published_at and new.ai_deliverable_sha256)
        self.assertFalse(new.differs_from_ai)

        executions = finance_service.executions(self.portal)
        self.assertEqual(len(executions), 3)
        self.assertEqual({e["cost_usd"] for e in executions}, {Decimal("0.0123")})
        admin = self.login("admin")
        events = {e.event for e in admin_service.audit_feed(self.portal, admin)}
        self.assertLessEqual(
            {"login_succeeded", "submitted", "information_added", "decision",
             "publication", "ai_started", "ai_finished"},
            events,
        )
        self.assertEqual(data_hashes(), before)

    def test_information_cannot_be_added_during_a_review(self):
        employee = self.login(EMPLOYEE)
        claim = self.submit(employee)
        running = ui_service.LiveRequest(self.paths.runtime_dir, claim.id, REVIEW)
        ui_service.REQUESTS._requests.append(running)
        self.assertEqual(self.state(claim.id).status, Status.UNDER_REVIEW)
        with self.assertRaisesRegex(ServiceError, "under review"):
            employee_service.check_information(self.portal, employee, claim.id, "x")

    def test_comments_follow_their_visibility(self):
        employee, finance = self.login(EMPLOYEE), self.login("finance")
        claim = self.submit(employee)
        employee_service.add_comment(self.portal, employee, claim.id, "Any news?")
        finance_service.add_reply(
            self.portal, finance, claim.id, SECRET_NOTE, visible=False
        )
        finance_service.add_reply(
            self.portal, finance, claim.id, "We are looking at it.", visible=True
        )
        with self.assertRaises(finance_service.DecisionRefused):
            finance_service.add_reply(
                self.portal, finance, claim.id, "Mei Tan did the same.", visible=True
            )
        view = self.employee_sees(employee, claim.id)
        self.assertEqual(
            [(who, text) for _, who, text in view.comments],
            [("You", "Any news?"), ("Finance", "We are looking at it.")],
        )
        self.assertNotIn(SECRET_NOTE, repr(view))
        self.assertEqual(view.status, Status.SUBMITTED)

    def test_claim_form_validation(self):
        employee = self.login(EMPLOYEE)
        for changes, other, fragment in (
            ({"description": "  "}, "", "Description is required"),
            ({"category": "yachts"}, "", "listed categories"),
            ({"category": "other"}, "", "describe the other category"),
            ({"currency": "XXX"}, "", "listed currencies"),
            ({"amount": "-1"}, "", "amount"),
            ({"expense_date": "2999-01-01"}, "", "future"),
        ):
            with self.subTest(changes=changes):
                result = employee_service.create_claim(
                    self.portal, employee, self.answers(**changes), other
                )
                self.assertIsNone(result.claim)
                self.assertIn(fragment, " ".join(result.errors))
        self.assertEqual(self.inbox_files(), [])
        result = employee_service.create_claim(
            self.portal, employee, self.answers(category="other"), "conference fee"
        )
        self.assertEqual(result.claim.category, "other: conference fee")


class DecisionRuleTests(PortalCase):
    """Recommendations come from the real engine and save gate on sample claims."""

    def setUp(self):
        super().setUp()
        self.finance = self.login("finance")

    def options(self, claim_id):
        return finance_service.decision_options(self.portal, self.finance, claim_id)

    def refused(self, fragment, claim_id, decision, **changes):
        before = self.state(claim_id).events
        with self.assertRaisesRegex(ServiceError, fragment):
            self.decide(self.finance, claim_id, decision, **changes)
        self.assertEqual(self.state(claim_id).events, before)

    def test_mandatory_escalations_cannot_be_bypassed(self):
        for sample, target in (("CLM-3003", "manager"), ("CLM-3005", "compliance"),
                               ("CLM-3009", "finance-controller")):
            with self.subTest(sample=sample):
                self.ai_decides(sample)
                options = self.options(sample)
                self.assertEqual(options.allowed, ("needs_info", "escalate"))
                self.assertEqual(options.required_target, target)
                for decision in ("approve", "reject"):
                    self.refused("requires escalation", sample, decision)
                wrong = "manager" if target != "manager" else "compliance"
                self.refused(
                    "requires escalation to", sample, "escalate", escalate_to=wrong
                )
                self.decide(self.finance, sample, "escalate")
                self.assertEqual(self.state(sample).status, Status.ESCALATED)

    def test_a_claim_without_a_reimbursable_result_cannot_be_approved(self):
        for sample in ("CLM-3004", "CLM-3007", "CLM-3008"):
            with self.subTest(sample=sample):
                self.ai_decides(sample)
                self.assertNotIn("approve", self.options(sample).allowed)
                self.refused(
                    "did not find a reimbursable amount", sample, "approve",
                    amount_text="1.00", response="x",
                )

    def test_amounts_and_justifications(self):
        self.ai_decides("CLM-3001")
        self.refused("cannot exceed", "CLM-3001", "approve", amount_text="198.01")
        self.refused("greater than zero", "CLM-3001", "approve", amount_text="0")
        for decision, changes in (("reject", {}), ("approve", {"amount_text": "100"})):
            self.refused(
                "give a justification", "CLM-3001", decision, justification="no",
                **changes,
            )
        # A lower amount must be what the response states.
        self.refused(
            "UNKNOWN_AMOUNT|State the authorized amount", "CLM-3001", "approve",
            amount_text="100",
        )
        reduced = self.decide(
            self.finance, "CLM-3001", "approve", amount_text="100",
            response="Hi Daniel,\n\nFinance has approved USD 100.00.\n\n"
            "Finance Operations\n",
        )
        self.assertTrue(reduced.differs_from_ai)
        self.assertEqual(reduced.authorized_amount_usd, Decimal("100.00"))
        self.assertEqual(reduced.ai_amount_usd, Decimal("198.00"))
        self.assertEqual(self.state("CLM-3001").ai.amount, Decimal("198.00"))

    def test_responses_pass_the_existing_screens(self):
        self.ai_decides("CLM-3001")
        for response, code in (
            ("It will be paid on Friday.", "PAYMENT_CLAIM"),
            ("Mei Tan was also there.", "OTHER_EMPLOYEE"),
            ("This looks like fraud.", "ACCUSATION"),
            ("The flag is split_purchase.", "INTERNAL_TERM"),
            ("Your claim has been approved.", "FINAL_APPROVAL"),
            ("Reason: [write the reason]", "placeholder"),
        ):
            with self.subTest(code=code):
                self.refused(
                    code, "CLM-3001", "reject",
                    response=f"Hi Daniel,\n\n{response}\n\nFinance Operations\n",
                )

    def test_a_stale_preview_and_an_old_saved_decision_are_refused(self):
        self.ai_decides("CLM-3001")
        draft = self.draft(self.finance, "CLM-3001", "approve")
        self.refused("changed", "CLM-3001", "approve", ai_revision=7)
        saved = finance_service.record_decision(
            self.portal, self.finance, draft, publish=False
        )
        self.ai_decides("CLM-3001")  # a newer recommendation
        with self.assertRaisesRegex(ServiceError, "changed"):
            finance_service.publish_decision(
                self.portal, self.finance, "CLM-3001", saved.decision_id
            )
        self.assertIsNone(self.state("CLM-3001").published)

    def test_an_ai_decision_is_never_a_human_one(self):
        self.ai_decides("CLM-3001")
        state = self.state("CLM-3001")
        self.assertEqual(state.status, Status.PENDING_HUMAN_REVIEW)
        self.assertEqual((state.decisions, state.authorized_amount_usd), ((), None))
        data = finance_service.dashboard(self.portal, self.finance)
        self.assertEqual((data.approved, data.pending_human_review), (0, 1))
        self.assertEqual(data.totals[0].authorized_usd, Decimal("0.00"))

    def test_a_change_of_records_blocks_an_old_recommendation(self):
        self.ai_decides("CLM-3001")
        admin = self.login("admin")
        saved = self.decide(self.finance, "CLM-3001", "approve", publish=False)
        # The claim is unchanged, but it would now pass the monthly cap.
        admin_service.update_employee(
            self.portal, admin, "E-102", {"month_to_date_usd": "1400"}
        )
        self.assertEqual(self.options("CLM-3001").allowed, ())
        self.refused("records or policy result changed", "CLM-3001", "approve",
                     amount_text="198.00", response="x")
        with self.assertRaisesRegex(ServiceError, "records or policy result changed"):
            finance_service.publish_decision(
                self.portal, self.finance, "CLM-3001", saved.decision_id
            )
        self.assertIsNone(self.state("CLM-3001").published)

    def test_nobody_decides_their_own_claim(self):
        admin = self.login("admin")
        admin_service.set_role(self.portal, admin, "daniel.okafor", "finance_reviewer")
        self.ai_decides("CLM-3001")
        self.finance = self.login("daniel.okafor")
        self.assertEqual(self.options("CLM-3001").allowed, ())
        self.refused("your own claim", "CLM-3001", "needs_info")

    def test_a_second_identical_claim_cannot_also_be_approved(self):
        case = self.ai_decides("CLM-3001")
        self.decide(self.finance, "CLM-3001", "approve")
        twin = case.claim.model_copy(update={"id": "CLM-TEST-TWIN"})
        copy = self.build(twin, case.facts, case.reply)
        self.save(copy)
        self.assertIn("duplicate", self.options(twin.id).blocked["approve"])
        self.refused("duplicate", twin.id, "approve", amount_text="198.00",
                     response="x")

    def test_currencies_are_not_added_together(self):
        self.ai_decides("CLM-3001")
        self.sample("CLM-3003")  # in another currency
        totals = finance_service.dashboard(self.portal, self.finance).totals
        self.assertEqual(
            {t.currency: t.requested for t in totals},
            {"USD": Decimal("198.00"), "GBP": Decimal("795.00")},
        )


class AdministrationTests(PortalCase):
    def setUp(self):
        super().setUp()
        self.admin = self.login("admin")

    def create(self, **changes):
        values = {
            "name": "Nora Quill", "grade": "L2", "manager": "", "cost_center": "CC-1",
            "monthly_cap_usd": "", "username": "nora.quill", "role": "employee",
        }
        values.update(changes)
        return admin_service.create_employee(self.portal, self.admin, **values)

    def test_the_portal_starts_with_exactly_the_supplied_records(self):
        self.assertEqual(load_records(self.paths), load_records(Paths()))

    def test_a_new_employee_can_sign_in_and_submit(self):
        before = data_hashes()
        employee_id, password = self.create()
        token = self.portal.auth.login("nora.quill", password)
        claim = self.submit(token)
        self.assertEqual(claim.employee, "Nora Quill")
        record = load_records(self.paths).employee("Nora Quill")
        self.assertEqual(
            (record.employee_id, record.monthly_cap_usd), (employee_id, Decimal("2500"))
        )
        self.assertNotIn(password, self.all_text())
        self.assertEqual(data_hashes(), before)

    def test_invalid_employees_are_refused_without_a_trace(self):
        events = self.portal.events("admin")
        for changes, fragment in (
            ({"name": "Daniel Okafor"}, "already exists"),
            ({"name": "Finance Team"}, "cannot contain"),
            ({"name": "Solo"}, "first and last"),
            ({"grade": "L9"}, "Grade"),
            ({"role": "root"}, "supported role"),
            ({"username": "admin"}, "already used"),
            ({"monthly_cap_usd": "-5"}, "Monthly cap"),
        ):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(Exception, fragment):
                    self.create(**changes)
        self.assertEqual(self.portal.events("admin"), events)
        self.assertIsNone(load_records(self.paths).employee("Finance Team"))

    def test_deactivation_and_reactivation_keep_history(self):
        token = self.login(EMPLOYEE)
        claim = self.submit(token)
        admin_service.deactivate_employee(self.portal, self.admin, "E-102")
        with self.assertRaises(AuthenticationError):
            employee_service.my_claims(self.portal, token)
        with self.assertRaises(AuthenticationError):
            self.login(EMPLOYEE)
        with self.assertRaisesRegex(ServiceError, "Reactivate the employee"):
            admin_service.set_account_active(self.portal, self.admin, EMPLOYEE, True)
        data = admin_service.dashboard(self.portal, self.admin)
        self.assertEqual((data.inactive_employees, data.claims), (1, 1))
        # Finance still sees the claim and its record.
        detail = finance_service.claim_detail(
            self.portal, self.login("finance"), claim.id
        )
        self.assertFalse(detail.employee.active)
        self.assertIsNotNone(load_records(self.paths).employee("Daniel Okafor"))

        admin_service.reactivate_employee(self.portal, self.admin, "E-102")
        mine = employee_service.my_claims(self.portal, self.login(EMPLOYEE))
        self.assertEqual([c.claim_id for c in mine], [claim.id])

    def test_changes_are_recorded_and_survive_a_restart(self):
        admin_service.update_employee(
            self.portal, self.admin, "E-101", {"month_to_date_usd": "10.25"}
        )
        event = self.portal.events("admin")[-1]
        self.assertEqual(
            (event["previous"], event["changes"], event["actor"]),
            ({"month_to_date_usd": "1980"}, {"month_to_date_usd": "10.25"}, "admin"),
        )
        self.paths.employees_file.unlink()
        Portal(self.paths)  # rebuilds the effective records
        records = load_records(self.paths)
        changed = [
            e for e in records.employees.values() if e.employee_id == "E-101"
        ]
        self.assertEqual(changed[0].month_to_date_usd, Decimal("10.25"))
        with self.assertRaisesRegex(ServiceError, "cannot change"):
            admin_service.update_employee(
                self.portal, self.admin, "E-101", {"name": "Other Name"}
            )

    def test_preapprovals_reach_the_policy_engine_and_keep_history(self):
        def approvals():
            return {
                a.id for e in load_records(self.paths).employees.values()
                for a in e.preapprovals
            }

        before = data_hashes()
        number = admin_service.create_preapproval(
            self.portal, self.admin, employee_id="E-104", kind="equipment",
            max_usd="400.50", approved_by="Team Lead",
        )
        record = load_records(self.paths).employee("Lucas Meyer")
        self.assertEqual(record.preapproval(number).max_usd, Decimal("400.50"))
        with self.assertRaisesRegex(ServiceError, "already used"):
            admin_service.create_preapproval(
                self.portal, self.admin, employee_id="E-101", kind="equipment",
                max_usd="1", approved_by="x", preapproval_id=number.lower(),
            )
        admin_service.update_preapproval(
            self.portal, self.admin, employee_id="E-104", preapproval_id=number,
            active=False,
        )
        self.assertNotIn(number, approvals())
        listed = {
            a.id: a.active
            for _, a in admin_service.list_preapprovals(self.portal, self.admin)
        }
        self.assertFalse(listed[number])  # deactivated, not deleted
        self.assertEqual(
            [e["type"] for e in self.portal.events("admin")][-2:],
            ["preapproval_created", "preapproval_updated"],
        )
        self.assertEqual(data_hashes(), before)

    def test_the_audit_feed_holds_no_credential(self):
        _, password = self.create()
        reset = admin_service.reset_password(self.portal, self.admin, "nora.quill")
        shown = repr(admin_service.audit_feed(self.portal, self.admin))
        for secret in (password, reset, "scrypt$", "password_hash"):
            self.assertNotIn(secret, shown)
        self.assertIn("password_reset", shown)


if __name__ == "__main__":
    unittest.main()
