"""The portal's Streamlit pages. Offline: no AI request is started."""

import sys
import unittest
from datetime import date
from unittest import mock

from claude_agent_sdk import ClaudeSDKClient
from streamlit.testing.v1 import AppTest

from expense_reviewer import ui_service
from expense_reviewer.config import PROJECT_ROOT
from expense_reviewer.enterprise import core, employee_chat
from expense_reviewer.enterprise.paths import RUNTIME_VARIABLE
from expense_reviewer.enterprise.workflow import Status
from tests.fake_cli import good_run
from tests.followup_helpers import NEW_INFORMATION
from tests.portal_helpers import PASSWORD, PortalCase
from tests.test_portal_chat import ChatCli

APP = str(PROJECT_ROOT / "portal.py")
PAGES = {
    "daniel.okafor": ["My Dashboard", "New Claim", "My Claims", "AI Chat"],
    "finance": ["Dashboard", "Review Queue", "AI Chat"],
    "admin": [
        "Dashboard", "Employees", "Accounts and Roles", "Pre-approvals", "Audit",
        "AI Monitoring",
    ],
}


class PortalUiCase(PortalCase):
    def setUp(self):
        super().setUp()
        # A server imports these once; each test must see its own registry.
        for name in [m for m in sys.modules if m.split(".")[0] in ("app", "portal_ui")]:
            del sys.modules[name]
        home = str(self.root / "home")
        patcher = mock.patch.dict(
            "os.environ",
            {RUNTIME_VARIABLE: str(self.runtime), "HOME": home, "USERPROFILE": home},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # The app uses this test's portal, so that both see the same sessions.
        self.patch(core, "_PORTALS", {self.paths: self.portal})
        self.sdk_ban = mock.patch.object(
            ClaudeSDKClient, "connect",
            side_effect=AssertionError("the SDK was started"),
        )
        self.sdk_ban.start()
        self.addCleanup(self.sdk_ban.stop)

    def allow_fake_cli(self):
        """Let the SDK client connect to a fake. The real CLI stays forbidden."""
        self.sdk_ban.stop()

    def open(self):
        app = AppTest.from_file(APP, default_timeout=60)
        app.run()
        return app

    def sign_in(self, username, password=PASSWORD, app=None):
        app = app or self.open()
        app.text_input(key="login_username").input(username)
        app.text_input(key="login_password").input(password)
        self.press(app, "Sign in")
        return app

    def press(self, app, label):
        next(b for b in app.button if b.label == label).click().run()

    def assert_clean(self, app):
        self.assertEqual([e.value for e in app.exception], [])
        for error in app.error:
            self.assertNotIn(
                error.value, ("This page could not be shown.", "This cannot be shown.")
            )

    def go(self, app, page):
        app.radio(key="portal_page").set_value(page).run()
        self.assert_clean(app)
        return app

    def texts(self, app):
        elements = (
            *app.markdown, *app.text, *app.code, *app.success, *app.error,
            *app.warning, *app.info, *app.caption,
        )
        return "\n".join(str(e.value) for e in elements)


class NavigationTests(PortalUiCase):
    def test_nothing_is_shown_before_signing_in(self):
        app = self.open()
        self.assertEqual((len(app.radio), len(app.metric)), (0, 0))
        self.sign_in("finance", "wrong-password", app)
        self.assertIn("Invalid username or password", self.texts(app))
        self.assertEqual(len(app.radio), 0)

    def test_every_page_of_every_role(self):
        claim = self.submit(self.login("daniel.okafor"))
        self.ai_decides("CLM-3001")
        for username, pages in PAGES.items():
            app = self.sign_in(username)
            self.assertEqual(list(app.radio(key="portal_page").options), pages)
            for page in pages:
                with self.subTest(user=username, page=page):
                    self.go(app, page)
            self.assertIn(username, self.texts(app))
        app = self.sign_in("finance")
        self.go(app, "Review Queue")
        for chosen in (claim.id, "CLM-3001"):
            next(s for s in app.selectbox if s.label == "Open a claim").set_value(
                chosen
            ).run()
            for section in ("Claim", "AI review", "Human decision",
                            "History and notes"):
                with self.subTest(claim=chosen, section=section):
                    app.radio(key="finance_section").set_value(section).run()
                    self.assert_clean(app)

    def test_signing_out_clears_the_tab_and_the_session(self):
        app = self.sign_in("daniel.okafor")
        token = app.session_state["auth_token"]
        app.session_state["information_preview"] = ("x", "private")
        app.button(key="sign_out").click().run()
        self.assertEqual(len(app.radio), 0)
        self.assertNotIn("information_preview", app.session_state)
        self.assertNotIn("auth_token", app.session_state)
        self.assertNotIn(token, self.portal.auth._sessions)

    def test_a_deactivated_account_loses_the_open_page(self):
        app = self.sign_in("daniel.okafor")
        self.portal.auth.change_account("daniel.okafor", active=False)
        app.run()
        self.assertEqual((len(app.radio), len(app.metric)), (0, 0))
        self.assertIn("Your session ended", self.texts(app))


class WorkflowUiTests(PortalUiCase):
    def test_submit_decide_and_publish_through_the_pages(self):
        app = self.sign_in("daniel.okafor")
        self.go(app, "New Claim")
        self.press(app, "Submit claim")
        self.assertIn("Description is required", self.texts(app))
        self.assertEqual(self.inbox_files(), [])
        answers = self.answers()
        app.date_input(key="claim_date").set_value(
            date.fromisoformat(answers["expense_date"])
        )
        app.selectbox(key="claim_category").set_value("meals")
        app.selectbox(key="claim_currency").set_value("USD")
        app.radio(key="claim_receipt").set_value("attached")
        app.text_input(key="claim_amount").input(answers["amount"])
        app.text_input(key="claim_vendor").input(answers["vendor"])
        app.text_area(key="claim_description").input(answers["description"])
        self.press(app, "Submit claim")
        self.assert_clean(app)
        (name,) = self.inbox_files()
        claim_id = name.removesuffix(".json")
        claim = self.state(claim_id).claim
        self.assertEqual(claim.employee, "Daniel Okafor")

        # A verified recommendation, through the real engine and save gate.
        first, _ = self.needs_information_case(claim)
        self.save(first)
        finance = self.sign_in("finance")
        self.go(finance, "Review Queue")
        finance.radio(key="finance_section").set_value("Human decision").run()
        finance.button(key="preview_decision").click().run()
        self.assert_clean(finance)
        # The AI draft is offered; nothing is recorded by previewing.
        self.assertTrue(finance.button(key="publish_decision").disabled)
        self.assertEqual(self.state(claim_id).decisions, ())
        finance.checkbox(key=f"authorize_{claim_id}").check().run()
        finance.button(key="publish_decision").click().run()
        self.assert_clean(finance)
        self.assertEqual(self.state(claim_id).status, Status.NEEDS_INFORMATION)

        app.run()
        self.go(app, "My Claims")
        self.assertIn("Response from Finance", self.texts(app))
        app.text_input(key=f"information_{claim_id}").input(NEW_INFORMATION)
        app.button(key="preview_information").click().run()
        self.assertEqual(self.state(claim_id).claim.supplements, ())
        app.button(key="confirm_information").click().run()
        self.assert_clean(app)
        self.assertEqual(self.state(claim_id).status, Status.INFORMATION_SUBMITTED)

    def test_review_and_finance_chat_through_the_pages(self):
        claim = self.submit(self.login("daniel.okafor"))
        first, _ = self.needs_information_case(claim)
        self.play(good_run, first)
        self.allow_fake_cli()
        app = self.sign_in("finance")
        self.go(app, "Review Queue")
        app.radio(key="finance_section").set_value("AI review").run()
        self.assertTrue(app.button(key="portal_review").disabled)
        self.assertEqual(ui_service.REQUESTS._requests, [])
        app.checkbox(key=f"agree_review_{claim.id}").check().run()
        app.button(key="portal_review").click().run()
        (request,) = ui_service.REQUESTS._requests
        self.assertTrue(request.finished.wait(60))
        app.run()
        self.assert_clean(app)
        self.assertEqual(self.state(claim.id).status, Status.PENDING_HUMAN_REVIEW)
        shown = self.texts(app)
        for expected in ("review.save_decision", "not a human decision",
                         "published as revision 1"):
            self.assertIn(expected, shown)
        self.go(app, "AI Chat")
        self.assertEqual(len(app.chat_input), 1)
        self.assertEqual(len(ui_service.REQUESTS._requests), 1)

    def test_a_chat_proposal_is_recorded_only_by_the_confirm_button(self):
        claim = self.submit(self.login("daniel.okafor"))

        def factory(context):
            return ChatCli(
                context,
                calls=[("propose_supplement",
                        {"claim_id": claim.id, "text": NEW_INFORMATION})],
                answer="Check the preview below and confirm it.",
            )

        self.patch(employee_chat, "transport_factory", factory)
        self.allow_fake_cli()
        app = self.sign_in("daniel.okafor")
        self.go(app, "AI Chat")
        app.chat_input[0].set_value("The guests were Jim and Lena.").run()
        token = app.session_state["auth_token"]
        (turn,) = employee_chat.CONVERSATIONS.history(self.portal, token)
        self.assertTrue(turn.finished.wait(60))
        app.run()
        self.assert_clean(app)
        self.assertIn(NEW_INFORMATION, self.texts(app))
        self.assertEqual(self.state(claim.id).claim.supplements, ())
        app.button(key=f"confirm_proposal_{turn.turn_id}").click().run()
        self.assert_clean(app)
        self.assertEqual(
            [s.text for s in self.state(claim.id).claim.supplements],
            [NEW_INFORMATION],
        )

    def test_an_administrator_creates_and_deactivates_an_employee(self):
        app = self.sign_in("admin")
        self.go(app, "Employees")
        app.text_input(key="new_name").input("Nora Quill")
        app.text_input(key="new_username").input("nora.quill")
        self.press(app, "Create employee")
        self.assert_clean(app)
        self.assertIn("One-time display", self.texts(app))
        self.assertIn("nora.quill", self.portal.auth.accounts.load())
        app.run()
        self.assertNotIn("One-time display", self.texts(app))
        app.selectbox(key="employee_chosen").set_value("E-109").run()
        app.button(key="deactivate_employee").click().run()
        self.assertIn("Tick the confirmation", self.texts(app))
        self.assertTrue(self.portal.auth.accounts.load()["nora.quill"].active)
        app.checkbox(key="confirm_employee_E-109").check().run()
        app.button(key="deactivate_employee").click().run()
        self.assert_clean(app)
        self.assertFalse(self.portal.auth.accounts.load()["nora.quill"].active)


if __name__ == "__main__":
    unittest.main()
