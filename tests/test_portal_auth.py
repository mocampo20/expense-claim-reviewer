"""Portal authentication, sessions, roles and claim ownership. Offline."""

import unittest
from datetime import timedelta

from expense_reviewer import ui_service
from expense_reviewer.enterprise import (
    admin_service,
    employee_chat,
    employee_service,
    finance_service,
)
from expense_reviewer.enterprise.auth import (
    ROLE_PERMISSIONS,
    AuthenticationError,
    AuthError,
    AuthorizationError,
    Permission,
    Role,
    hash_password,
    verify_password,
)
from tests.portal_helpers import PASSWORD, PortalCase

EMPLOYEE, OTHER = "daniel.okafor", "mei.tan"


class AuthenticationTests(PortalCase):
    def test_passwords_are_salted_hashes_and_never_stored(self):
        first, second = hash_password(PASSWORD), hash_password(PASSWORD)
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("scrypt$"))
        self.assertTrue(verify_password(PASSWORD, first))
        self.assertFalse(verify_password(PASSWORD + "x", first))
        self.assertFalse(verify_password(PASSWORD, "not a hash"))
        self.login(EMPLOYEE)
        self.assertNotIn(PASSWORD, self.all_text())

    def test_valid_and_invalid_sign_in(self):
        user = self.portal.auth.user(self.login(EMPLOYEE))
        self.assertEqual((user.role, user.employee_name), (Role.EMPLOYEE, "Daniel Okafor"))
        messages = set()
        for name, password in ((EMPLOYEE, "wrong-password"), ("nobody", PASSWORD),
                               (EMPLOYEE, ""), ("", "")):
            with self.assertRaises(AuthenticationError) as caught:
                self.portal.auth.login(name, password)
            messages.add(str(caught.exception))
        self.assertEqual(len(messages), 1, "failures must not be told apart")

    def test_an_unknown_username_is_not_logged(self):
        with self.assertRaises(AuthenticationError):
            self.portal.auth.login("a-mistyped-secret-value", PASSWORD)
        self.assertNotIn("mistyped-secret", self.all_text())

    def test_repeated_failures_lock_the_name_for_a_while(self):
        for _ in range(5):
            with self.assertRaises(AuthenticationError):
                self.portal.auth.login(EMPLOYEE, "wrong-password")
        with self.assertRaisesRegex(AuthenticationError, "Too many"):
            self.login(EMPLOYEE)
        self.clock.offset = timedelta(minutes=6)
        self.login(EMPLOYEE)

    def test_sign_out_and_session_isolation(self):
        mine, theirs = self.login(EMPLOYEE), self.login(OTHER)
        self.assertNotEqual(mine, theirs)
        self.assertEqual(self.portal.auth.user(theirs).username, OTHER)
        self.portal.auth.logout(mine)
        for token in (mine, None, "", "forged-token"):
            with self.subTest(token=token), self.assertRaises(AuthenticationError):
                employee_service.my_claims(self.portal, token)
        self.assertEqual(self.portal.auth.user(theirs).username, OTHER)

    def test_sessions_expire(self):
        token = self.login(EMPLOYEE)
        self.clock.offset = timedelta(minutes=29)
        self.portal.auth.user(token)
        self.clock.offset = timedelta(minutes=60)
        with self.assertRaises(AuthenticationError):
            self.portal.auth.user(token)

    def test_deactivation_ends_sessions_and_blocks_sign_in(self):
        admin, token = self.login("admin"), self.login(EMPLOYEE)
        admin_service.set_account_active(self.portal, admin, EMPLOYEE, False)
        with self.assertRaises(AuthenticationError):
            employee_service.my_claims(self.portal, token)
        with self.assertRaises(AuthenticationError):
            self.login(EMPLOYEE)
        admin_service.set_account_active(self.portal, admin, EMPLOYEE, True)
        self.login(EMPLOYEE)
        with self.assertRaises(AuthenticationError):
            self.portal.auth.user(token)  # the old session stays ended

    def test_reset_and_role_change_end_sessions(self):
        admin, token = self.login("admin"), self.login(EMPLOYEE)
        password = admin_service.reset_password(self.portal, admin, EMPLOYEE)
        with self.assertRaises(AuthenticationError):
            self.portal.auth.user(token)
        with self.assertRaises(AuthenticationError):
            self.login(EMPLOYEE)
        token = self.portal.auth.login(EMPLOYEE, password)
        self.assertNotIn(password, self.all_text())
        admin_service.set_role(self.portal, admin, EMPLOYEE, "finance_reviewer")
        with self.assertRaises(AuthenticationError):
            self.portal.auth.user(token)


class AuthorizationTests(PortalCase):
    def protected_calls(self, claim_id):
        """Every protected service call, with the one permission it needs."""
        p = self.portal
        draft = finance_service.Draft(
            claim_id, 1, "0" * 64, "reject", "", "none", "x" * 20, "text"
        )
        kinds = ui_service.RequestKind
        return {
            Role.EMPLOYEE: [
                lambda t: employee_service.dashboard(p, t),
                lambda t: employee_service.my_claims(p, t),
                lambda t: employee_service.my_claim(p, t, claim_id),
                lambda t: employee_service.create_claim(p, t, self.answers()),
                lambda t: employee_service.add_comment(p, t, claim_id, "hello"),
                lambda t: employee_service.check_information(p, t, claim_id, "more"),
                lambda t: employee_service.add_information(p, t, claim_id, "more"),
                lambda t: employee_service.my_preapprovals(p, t),
                lambda t: employee_chat.CONVERSATIONS.history(p, t),
                lambda t: employee_chat.CONVERSATIONS.start(p, t, "hi", None),
                lambda t: employee_chat.screen_answer(p, t, set(), "hello"),
            ],
            Role.FINANCE: [
                lambda t: finance_service.dashboard(p, t),
                lambda t: finance_service.queue(p, t),
                lambda t: finance_service.claim_detail(p, t, claim_id),
                lambda t: finance_service.start_ai_request(p, t, claim_id, kinds.REVIEW),
                lambda t: finance_service.start_ai_request(
                    p, t, claim_id, kinds.REEVALUATION
                ),
                lambda t: finance_service.start_ai_request(
                    p, t, claim_id, kinds.QUESTION, "why?"
                ),
                lambda t: finance_service.open_chat_session(p, t, claim_id, None),
                lambda t: finance_service.decision_options(p, t, claim_id),
                lambda t: finance_service.proposed_responses(p, t, claim_id, "reject"),
                lambda t: finance_service.check_decision(p, t, draft),
                lambda t: finance_service.record_decision(p, t, draft, publish=True),
                lambda t: finance_service.publish_decision(p, t, claim_id, 1),
                lambda t: finance_service.add_reply(p, t, claim_id, "x", visible=True),
                lambda t: finance_service.add_reply(p, t, claim_id, "x", visible=False),
            ],
            Role.ADMIN: [
                lambda t: admin_service.dashboard(p, t),
                lambda t: admin_service.list_employees(p, t),
                lambda t: admin_service.list_accounts(p, t),
                lambda t: admin_service.create_employee(
                    p, t, name="Nora Quill", grade="L1", manager="", cost_center="",
                    monthly_cap_usd="", username="nora", role="administrator",
                ),
                lambda t: admin_service.update_employee(p, t, "E-101", {"grade": "L3"}),
                lambda t: admin_service.deactivate_employee(p, t, "E-101"),
                lambda t: admin_service.reactivate_employee(p, t, "E-101"),
                lambda t: admin_service.create_account(
                    p, t, username="x.y", display_name="X Y", role="administrator"
                ),
                lambda t: admin_service.set_role(p, t, EMPLOYEE, "administrator"),
                lambda t: admin_service.set_account_active(p, t, "admin", False),
                lambda t: admin_service.reset_password(p, t, "admin"),
                lambda t: admin_service.role_permissions(p, t),
                lambda t: admin_service.list_preapprovals(p, t),
                lambda t: admin_service.create_preapproval(
                    p, t, employee_id="E-101", kind="equipment", max_usd="9",
                    approved_by="x",
                ),
                lambda t: admin_service.update_preapproval(
                    p, t, employee_id="E-101", preapproval_id="PA-5002", active=False
                ),
                lambda t: admin_service.ai_monitoring(p, t),
                lambda t: admin_service.audit_feed(p, t),
                lambda t: admin_service.tool_audit(p, t, claim_id),
                lambda t: admin_service.audited_claims(p, t),
            ],
        }

    def test_every_protected_call_refuses_the_other_roles(self):
        claim = self.submit(self.login(OTHER))
        calls = self.protected_calls(claim.id)
        tokens = {
            Role.EMPLOYEE: self.login(EMPLOYEE),
            Role.FINANCE: self.login("finance"),
            Role.ADMIN: self.login("admin"),
        }
        before = self.state(claim.id)
        accounts = self.paths.accounts_file.read_bytes()
        employees = self.paths.employees_file.read_bytes()
        for needed, functions in calls.items():
            for role, token in tokens.items():
                if role is needed:
                    continue
                for number, call in enumerate(functions):
                    with self.subTest(needed=needed, role=role, call=number):
                        with self.assertRaises(AuthorizationError):
                            call(token)
            for number, call in enumerate(functions):
                with self.subTest(needed=needed, call=number, signed_in=False):
                    with self.assertRaises(AuthenticationError):
                        call(None)
        self.assertEqual(self.state(claim.id), before)
        self.assertEqual(self.paths.accounts_file.read_bytes(), accounts)
        self.assertEqual(self.paths.employees_file.read_bytes(), employees)
        self.assertEqual(ui_service.REQUESTS._requests, [])

    def test_roles_share_no_permission(self):
        sets = list(ROLE_PERMISSIONS.values())
        self.assertEqual(sum(map(len, sets)), len(frozenset().union(*sets)))
        for finance_only in (Permission.DECISION_RECORD, Permission.DECISION_PUBLISH,
                             Permission.AI_REVIEW, Permission.CLAIM_VIEW_ALL):
            self.assertNotIn(finance_only, ROLE_PERMISSIONS[Role.ADMIN])

    def test_an_employee_reaches_only_their_own_claims(self):
        mine, theirs = self.login(EMPLOYEE), self.login(OTHER)
        claim = self.submit(theirs)
        self.assertEqual(employee_service.my_claims(self.portal, mine), [])
        self.assertEqual(employee_service.dashboard(self.portal, mine).total, 0)
        messages = set()
        for claim_id in (claim.id, "CLM-TEST-MISSING", "../accounts"):
            for call in (
                lambda i: employee_service.my_claim(self.portal, mine, i),
                lambda i: employee_service.add_comment(self.portal, mine, i, "x"),
                lambda i: employee_service.check_information(self.portal, mine, i, "x"),
                lambda i: employee_service.add_information(self.portal, mine, i, "x"),
            ):
                with self.assertRaises(AuthorizationError) as caught:
                    call(claim_id)
                messages.add(str(caught.exception))
        self.assertEqual(messages, {employee_service.NOT_FOUND})
        self.assertEqual(self.state(claim.id).claim.supplements, ())

    def test_a_claim_is_always_filed_for_the_signed_in_employee(self):
        token = self.login(EMPLOYEE)
        result = employee_service.create_claim(
            self.portal, token, self.answers(employee="Mei Tan")
        )
        self.assertEqual(result.claim.employee, "Daniel Okafor")
        self.assertEqual(ui_service.REQUESTS._requests, [])

    def test_the_last_administrator_cannot_lose_access(self):
        admin = self.login("admin")
        for call in (
            lambda: admin_service.set_account_active(self.portal, admin, "admin", False),
            lambda: admin_service.set_role(
                self.portal, admin, "admin", "finance_reviewer"
            ),
        ):
            with self.assertRaisesRegex(AuthError, "last active administrator"):
                call()
        self.portal.auth.user(admin)  # nothing changed

    def test_an_employee_who_is_the_last_administrator_cannot_be_deactivated(self):
        admin = self.login("admin")
        admin_service.set_role(self.portal, admin, OTHER, "administrator")
        second = self.login(OTHER)
        admin_service.set_account_active(self.portal, second, "admin", False)
        with self.assertRaisesRegex(AuthError, "last active administrator"):
            admin_service.deactivate_employee(self.portal, second, "E-103")
        employees = admin_service.list_employees(self.portal, second)
        self.assertTrue(all(e.active for e in employees))


if __name__ == "__main__":
    unittest.main()
