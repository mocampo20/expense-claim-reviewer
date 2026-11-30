"""Demo mode sign-in for every supplied employee. Offline: no AI request."""

import json
import sys
import unittest
from decimal import Decimal
from unittest import mock

import streamlit as st

from expense_reviewer.config import PROJECT_ROOT
from expense_reviewer.enterprise import (
    admin_service,
    core,
    directory,
    employee_service,
    finance_service,
    setup_demo,
)
from expense_reviewer.enterprise.auth import (
    AuthenticationError,
    AuthorizationError,
    Role,
)
from expense_reviewer.enterprise.core import Portal
from expense_reviewer.enterprise.paths import RUNTIME_VARIABLE, PortalPaths
from tests.test_portal_ui import PortalUiCase

SUPPLIED_FILE = PROJECT_ROOT / "data" / "employees.json"
SUPPLIED = json.loads(SUPPLIED_FILE.read_text("utf-8"), parse_float=Decimal)
NAMES = sorted(SUPPLIED)


def username_of(name):
    if name == setup_demo.PUBLIC_DEMO_EMPLOYEE:
        return "employee"
    return setup_demo.username_for(name)


class DemoCase(PortalUiCase):
    def setUp(self):
        super().setUp()
        self.supplied_bytes = SUPPLIED_FILE.read_bytes()
        # Demo mode needs a runtime without other accounts.
        self.runtime = self.root / "demo"
        self.paths = PortalPaths(runtime_dir=self.runtime.resolve())
        self.portal = Portal(self.paths, self.clock)
        self.patch(core, "_PORTALS", {self.paths: self.portal})
        patcher = mock.patch.dict("os.environ", {RUNTIME_VARIABLE: str(self.runtime)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.patch(sys, "argv", ["portal.py", "--demo"])
        real_option = st.get_option
        self.patch(
            st, "get_option",
            lambda key: "127.0.0.1" if key == "server.address" else real_option(key),
        )

    def tearDown(self):
        self.assertEqual(SUPPLIED_FILE.read_bytes(), self.supplied_bytes)
        super().tearDown()

    def choose(self, name, password="employee", username="", app=None):
        app = app or self.open()
        app.selectbox(key="login_employee").set_value(name)
        app.text_input(key="login_username").input(username)
        app.text_input(key="login_password").input(password)
        self.press(app, "Sign in")
        return app

    def token_for(self, name):
        return self.portal.auth.login(username_of(name), "employee")


class DemoSignInTests(DemoCase):
    def test_the_dropdown_lists_the_supplied_employees(self):
        app = self.open()
        box = app.selectbox(key="login_employee")
        self.assertEqual(list(box.options), NAMES)
        self.assertIsNone(box.value)
        shown = self.texts(app)
        self.assertIn(f"Any of the {len(NAMES)} sample employees", shown)

    def test_every_employee_signs_in_as_themselves(self):
        identities = []
        for name in NAMES:
            with self.subTest(employee=name):
                app = self.choose(name)
                self.assert_clean(app)
                user = self.portal.auth.user(app.session_state["auth_token"])
                self.assertEqual(
                    (user.role, user.employee_name, user.display_name,
                     user.employee_id, user.username),
                    (Role.EMPLOYEE, name, name, SUPPLIED[name]["employee_id"],
                     username_of(name)),
                )
                # No way to change identity once signed in.
                self.assertEqual(len(app.selectbox), 0)
                self.assertNotIn("login_employee", app.session_state)
                identities.append((user.username, user.employee_id))
        self.assertEqual(len(set(identities)), len(NAMES))
        hashes = [a.password_hash for a in self.portal.auth.accounts.load().values()]
        self.assertEqual(len(set(hashes)), len(hashes))
        self.assertTrue(all(h.startswith("scrypt$") for h in hashes))

    def test_admin_and_finance_are_unchanged(self):
        for username, role in (("admin", Role.ADMIN), ("finance", Role.FINANCE),
                               ("employee", Role.EMPLOYEE)):
            with self.subTest(username=username):
                app = self.sign_in(username, username)
                user = self.portal.auth.user(app.session_state["auth_token"])
                self.assertEqual(user.role, role)

    def test_refused_sign_ins(self):
        self.open()
        other = next(n for n in NAMES if n != setup_demo.PUBLIC_DEMO_EMPLOYEE)
        for arguments, message in (
            ({"password": "wrong"}, "Invalid username or password"),
            ({"password": "admin", "username": "admin"}, "not both"),
            ({"username": "employee"}, "not both"),
        ):
            with self.subTest(arguments=arguments):
                app = self.choose(other, **arguments)
                self.assertNotIn("auth_token", app.session_state)
                self.assertIn(message, self.texts(app))

    def test_the_dropdown_never_signs_in_to_another_role(self):
        self.open()
        name = "Mei Tan"
        admin = self.portal.auth.login("admin", "admin")
        admin_service.set_role(self.portal, admin, username_of(name), "finance_reviewer")
        app = self.choose(name)
        self.assertNotIn("auth_token", app.session_state)

    def test_normal_mode_has_no_dropdown_and_refuses_the_demo_runtime(self):
        self.open()  # creates the demo accounts
        sys.argv[:] = ["portal.py"]
        app = self.open()
        self.assertEqual((len(app.selectbox), len(app.text_input)), (0, 0))
        self.assertIn("demo mode only", self.texts(app))

    def test_normal_mode_accounts_get_no_demo_password(self):
        sys.argv[:] = ["portal.py"]
        app = self.open()
        self.assertEqual(len(app.selectbox), 0)
        self.assertEqual(self.portal.auth.accounts.load(), {})


class DemoOwnershipTests(DemoCase):
    def test_each_employee_reaches_only_their_own_data(self):
        setup_demo.initialize_public_demo(self.portal)
        tokens = {name: self.token_for(name) for name in NAMES}
        claims = {}
        for number, name in enumerate(NAMES):
            # Naming somebody else files the claim for the signed-in employee.
            result = employee_service.create_claim(
                self.portal, tokens[name],
                self.answers(
                    employee=NAMES[number - 1], vendor=f"Vendor {number}",
                    amount=f"{10 + number}.00",
                ),
            )
            self.assertEqual(result.errors, ())
            self.assertEqual(result.claim.employee, name)
            claims[name] = result.claim.id

        records = directory.employees(self.portal.paths)
        for name, token in tokens.items():
            with self.subTest(employee=name):
                self.assertEqual(
                    [c.claim_id for c in employee_service.my_claims(self.portal, token)],
                    [claims[name]],
                )
                self.assertEqual(
                    employee_service.dashboard(self.portal, token).total, 1
                )
                employee_service.my_claim(self.portal, token, claims[name])
                for owner, claim_id in claims.items():
                    if owner == name:
                        continue
                    for call in (
                        employee_service.my_claim,
                        lambda p, t, i: employee_service.add_comment(p, t, i, "x"),
                        lambda p, t, i: employee_service.add_information(p, t, i, "x"),
                    ):
                        with self.assertRaises(AuthorizationError):
                            call(self.portal, token, claim_id)
                with self.assertRaises(AuthorizationError):
                    finance_service.queue(self.portal, token)
                with self.assertRaises(AuthorizationError):
                    admin_service.list_accounts(self.portal, token)
                self.assertEqual(
                    employee_service.my_preapprovals(self.portal, token),
                    [(a["id"], a["type"], a["max_usd"])
                     for a in SUPPLIED[name]["preapprovals"]],
                )
                record = records[SUPPLIED[name]["employee_id"]]
                self.assertEqual(
                    (record.monthly_cap_usd, record.month_to_date_usd),
                    (SUPPLIED[name]["monthly_cap_usd"],
                     SUPPLIED[name]["month_to_date_usd"]),
                )

        self.portal.auth.logout(tokens[NAMES[0]])
        with self.assertRaises(AuthenticationError):
            employee_service.my_claims(self.portal, tokens[NAMES[0]])
        self.assertEqual(
            self.portal.auth.user(tokens[NAMES[1]]).employee_name, NAMES[1]
        )

    def test_a_three_account_demo_runtime_keeps_its_records(self):
        everyone = directory.employees
        with mock.patch.object(directory, "employees", return_value={}), \
             mock.patch.object(
                 directory, "find_by_name",
                 lambda paths, name: next(
                     e for e in everyone(paths).values() if e.name == name
                 ),
             ):
            setup_demo.initialize_public_demo(self.portal)
        before = self.portal.auth.accounts.load()
        self.assertEqual(sorted(before), ["admin", "employee", "finance"])
        claim = self.submit(self.portal.auth.login("employee", "employee"))
        files = {
            p: p.read_bytes() for p in self.runtime.rglob("*")
            if p.is_file() and p != self.paths.accounts_file
        }

        setup_demo.initialize_public_demo(self.portal)
        after = self.portal.auth.accounts.load()
        self.assertEqual(len(after), len(NAMES) + 2)
        self.assertEqual({name: after[name] for name in before}, before)
        for path, content in files.items():
            self.assertEqual(path.read_bytes(), content, path.name)
        self.assertEqual(
            [c.claim_id for c in employee_service.my_claims(
                self.portal, self.portal.auth.login("employee", "employee"))],
            [claim.id],
        )
        saved = self.paths.accounts_file.read_bytes()
        setup_demo.initialize_public_demo(self.portal)  # nothing more to create
        self.assertEqual(self.paths.accounts_file.read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
