"""The Streamlit interface. Offline: mocked runs, or the **fake** CLI.

The environment is replaced, ``.env`` points to a missing file and starting the
real CLI fails the test, so no test can use a real credential.
"""

import asyncio
import hashlib
import threading
from datetime import date
from decimal import Decimal
from unittest import mock

from streamlit.testing.v1 import AppTest

from expense_reviewer import review_cli, ui_service
from expense_reviewer.config import PROJECT_ROOT, ConfigError
from expense_reviewer.models import Claim
from expense_reviewer.review_context import TurnMode, review_tool
from expense_reviewer.storage import ClaimStore
from tests.fake_cli import good_run, no_decision
from tests.followup_helpers import NEW_INFORMATION, answering
from tests.sdk_helpers import FAKE_KEY
from tests.test_agent_config import environment
from tests.test_application import data_hashes
from tests.helpers import claim_data
from tests.test_chat_cli import ANSWER, ChatCase
from tests.test_review_cli import CLAIM, ReviewCommandCase

APP = str(PROJECT_ROOT / "app.py")
PAGES = ("Dashboard", "New Claim", "Claims & Review", "AI Chat")
CONFIRM = f"confirm_review_{CLAIM}"


def committed_results():
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (PROJECT_ROOT / "results").iterdir()
    }


class UiMixin:
    """Runs ``app.py`` against the test's temporary runtime directory."""

    def prepare_ui(self):
        self.patch(ui_service, "REQUESTS", ui_service.LiveRequests())
        self.use_environment(environment(**self.ui_variables()))

    def ui_variables(self):
        # Streamlit needs a home directory; never the developer's own.
        home = str(self.root / "home")
        return {
            ui_service.RUNTIME_VARIABLE: str(self.runtime),
            "HOME": home,
            "USERPROFILE": home,
        }

    def open_app(self, page="Dashboard"):
        app = AppTest.from_file(APP, default_timeout=60)
        app.run()
        return self.go(app, page)

    def go(self, app, page):
        app.radio(key="page").set_value(page).run()
        self.assert_clean(app)
        return app

    def assert_clean(self, app):
        self.assertEqual([e.value for e in app.exception], [])
        shown = [e.value for e in app.error]
        self.assertNotIn("This page could not be shown.", shown)

    def wait(self):
        for request in list(ui_service.REQUESTS._requests):
            self.assertTrue(request.finished.wait(60), "a request did not finish")

    def run_review_click(self, app):
        app.checkbox(key=CONFIRM).check().run()
        app.button(key="run_review").click().run()

    def texts(self, app):
        elements = (
            *app.markdown, *app.text, *app.code, *app.success, *app.error,
            *app.warning, *app.info, *app.caption,
        )
        return "\n".join(str(e.value) for e in elements)


class NoAutomaticRequestTests(UiMixin, ChatCase):
    """CLM-3001 is reviewed, so every live control is reachable."""

    def setUp(self):
        super().setUp()
        self.prepare_ui()
        self.no_sdk()
        self.runs = []
        for name in ("run_review", "run_follow_up"):
            self.patch(ui_service, name, mock.Mock(side_effect=self.runs.append))

    def test_loading_rerunning_and_navigating_start_nothing(self):
        app = self.open_app()
        for page in (*PAGES, *PAGES):
            self.go(app, page).run()
        self.assertEqual(ui_service.REQUESTS._requests, [])
        self.assertEqual(self.runs, [])

    def test_the_dashboard_is_computed_from_the_runtime_records(self):
        def cards(app):
            return {m.label: m.value for m in app.metric}

        amount = ui_service.saved_view(self.paths, CLAIM).amount
        shown = cards(self.open_app())
        self.assertEqual(
            [shown[k] for k in ("Total claims", "Reviewed claims", "Pending reviews")],
            ["1", "1", "0"],
        )
        self.assertEqual(shown["🟢 Recommended approvals"], "1")
        self.assertEqual(shown["Total recommended"], f"USD {amount}")

        ClaimStore(self.paths).save(Claim.model_validate(claim_data()))
        (self.paths.outbox / f"{CLAIM}.json").write_text("{}", encoding="utf-8")
        app = self.open_app()
        shown = cards(app)
        self.assertEqual(
            [shown[k] for k in ("Total claims", "Reviewed claims", "Pending reviews")],
            ["2", "0", "1"],
        )
        # A decision that no longer matches its record counts for nothing.
        self.assertEqual(shown["Total recommended"], "USD 0.00")
        self.assertIn("not counted as reviewed", self.texts(app))

    def test_reevaluation_is_delegated_once_after_authorization(self):
        calls = []

        async def run(context, settings, **options):
            calls.append((context.claim_id, context.mode, options["question"]))
            raise RuntimeError

        self.patch(ui_service, "run_follow_up", run)
        # The run is mocked, so no transport is used.
        self.patch(review_cli, "transport_factory", lambda: None)
        app = self.open_app("AI Chat")
        app.text_input(key=f"supplement_{CLAIM}").input(NEW_INFORMATION)
        app.button(key="preview_supplement").click().run()
        app.button(key="confirm_supplement").click().run()
        app.checkbox(key=f"confirm_reevaluation_{CLAIM}").check().run()
        self.assertEqual(calls, [])
        app.button(key="run_reevaluation").click().run()
        self.wait()
        app.run()
        app.run()
        self.assert_clean(app)
        self.assertEqual(calls, [(CLAIM, TurnMode.REEVALUATION, None)])

    def test_information_is_recorded_only_after_confirmation(self):
        app = self.open_app("AI Chat")
        app.text_input(key=f"supplement_{CLAIM}").input(NEW_INFORMATION)
        app.button(key="preview_supplement").click().run()
        self.assertEqual(ClaimStore(self.paths).load(CLAIM).supplements, ())
        app.button(key="confirm_supplement").click().run()
        self.assert_clean(app)
        stored = ClaimStore(self.paths).load(CLAIM).supplements
        self.assertEqual([s.text for s in stored], [NEW_INFORMATION])
        # Recording is offline; reevaluation still needs its own confirmation.
        self.assertTrue(app.button(key="run_reevaluation").disabled)
        app.run()
        self.assertEqual(ui_service.REQUESTS._requests, [])

    def test_a_session_that_cannot_resume_offers_no_chat(self):
        (self.paths.session_records / f"{CLAIM}.json").unlink()
        app = self.open_app("AI Chat")
        self.assertEqual(len(app.chat_input), 0)
        shown = self.texts(app)
        self.assertIn("cannot be resumed", shown)
        self.assertIn("SESSION_MISSING", shown)

    def test_missing_settings_are_reported_without_values(self):
        self.use_environment(self.ui_variables())
        app = self.open_app("AI Chat")
        self.assertEqual(len(app.chat_input), 0)
        self.assertIn("missing settings: ANTHROPIC_API_KEY", self.texts(app))


class RunButtonTests(UiMixin, ReviewCommandCase):
    def setUp(self):
        super().setUp()
        self.prepare_ui()

    def block_runs(self):
        """A run that waits, so that the app is used while it is in progress."""
        release, calls = threading.Event(), []

        async def run(context, settings, **options):
            calls.append(context.claim_id)
            release.wait(30)
            raise RuntimeError("private detail")

        self.patch(ui_service, "run_review", run)
        self.addCleanup(self.wait)
        self.addCleanup(release.set)
        return release, calls

    def test_one_confirmed_click_sends_exactly_one_request(self):
        release, calls = self.block_runs()
        app = self.open_app("Claims & Review")
        self.assertTrue(app.button(key="run_review").disabled)
        cards = {m.label: m.value for m in app.metric}
        self.assertEqual(cards["Budget per run"], "USD 1.50")
        self.assertIn("consume API credits", self.texts(app))

        self.run_review_click(app)
        self.assert_clean(app)
        self.assertTrue(app.button(key="run_review").disabled)
        app.run()
        for page in PAGES:
            self.go(app, page)
        # Another browser tab cannot start one either.
        other = self.open_app("Claims & Review")
        self.assertTrue(other.button(key="run_review").disabled)
        self.assertIsNone(
            ui_service.REQUESTS.start(self.paths, CLAIM, ui_service.RequestKind.REVIEW)
        )

        release.set()
        self.wait()
        self.go(app, "Claims & Review").run()
        self.assertEqual(calls, [CLAIM])
        self.assertEqual(len(ui_service.REQUESTS._requests), 1)
        # The confirmation was used up, and the error shows its type only.
        self.assertFalse(app.checkbox(key=CONFIRM).value)
        self.assertIn("RuntimeError", self.texts(app))
        self.assertNotIn("private detail", self.texts(app))

    def test_a_verified_review_is_published_and_a_failed_one_keeps_it(self):
        results, data = committed_results(), data_hashes()
        self.play(good_run, persist={"parent": None})
        app = self.open_app("Claims & Review")
        self.run_review_click(app)
        self.wait()
        app.run()
        self.assert_clean(app)
        self.assertEqual(self.status(), "reviewed: approve")
        self.assertIn("published as revision 1", self.texts(app))
        decision = (self.paths.outbox / f"{CLAIM}.json").read_bytes()

        self.play(no_decision)
        self.run_review_click(app)
        self.wait()
        app.run()
        self.assert_clean(app)
        self.assertIn("No decision was published", self.texts(app))
        self.assertEqual((self.paths.outbox / f"{CLAIM}.json").read_bytes(), decision)
        self.assertEqual(len(self.clis), 2)
        self.assertEqual((committed_results(), data_hashes()), (results, data))


class LiveProgressTests(UiMixin, ReviewCommandCase):
    def test_events_appear_while_the_agent_is_still_working(self):
        self.prepare_ui()
        paused, release = threading.Event(), threading.Event()

        async def script(driver):
            await driver.init()
            evaluate = review_tool("evaluate_claim")
            # Refused: nothing has been looked up yet.
            _, is_error = await driver.call(
                evaluate,
                {**driver.claim, "claim_digest": "0" * 64, "facts": driver.case.facts},
            )
            assert is_error
            paused.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            await driver.save()
            driver.result()

        self.play(script, persist={"parent": None})
        self.addCleanup(self.wait)
        self.addCleanup(release.set)
        app = self.open_app("Claims & Review")
        self.run_review_click(app)
        self.assertTrue(paused.wait(60))
        request = ui_service.REQUESTS.running
        # The last result is read from the stream just after the script pauses.
        for _ in range(500):
            if any(e.level is ui_service.Level.ERROR for e in list(request.events)):
                break
            release.wait(0.01)
        app.run()
        self.assert_clean(app)
        during = self.texts(app)
        for expected in ("Agent started", "review.evaluate_claim", "✗"):
            self.assertIn(expected, during)
        for later in ("review.save_decision", "verifying it", "publish"):
            self.assertNotIn(later, during)
        self.assertEqual(len(app.status), 1)
        self.assertIn("Execution in progress", app.status[0].label)
        self.assertIn("elapsed", app.status[0].label)

        release.set()
        self.wait()
        app.run()
        self.assert_clean(app)
        texts = [event.text for event in request.events]
        retry = "The agent calls review.evaluate_claim again after an error"
        self.assertEqual(texts.count(retry), 1)
        phases = [
            e.text for e in request.events if e.level is ui_service.Level.PHASE
        ]
        self.assertEqual(phases, list(ui_service.PHASES.values()))
        self.assertIs(
            ui_service.request_state(request), ui_service.State.PUBLISHED
        )
        self.assertIn("review.save_decision", self.texts(app))
        # Claim text, replies and the key never enter the progress events.
        shown = "\n".join(texts)
        for private in (self.case.claim.description, self.case.reply, FAKE_KEY):
            self.assertNotIn(private, shown)


class ChatMessageTests(UiMixin, ChatCase):
    def test_one_message_is_one_resumed_request(self):
        self.prepare_ui()
        self.turns(answering(ANSWER))
        app = self.open_app("AI Chat")
        app.chat_input[0].set_value("Why was this approved?").run()
        self.wait()
        app.run()
        app.run()
        self.go(app, "Dashboard")
        self.go(app, "AI Chat")
        self.assertEqual(len(self.clis), 1)
        self.assertEqual(len(ui_service.REQUESTS._requests), 1)
        self.assertIn(ANSWER, self.texts(app))
        self.assertEqual(len(self.record().turns), 2)
        self.assertNotEqual(self.record().session_id, self.origin)

    def test_a_withheld_message_explains_how_to_record_information(self):
        self.prepare_ui()
        self.turns(answering('The saved recommendation is "needs_info".'))
        decision = (self.paths.outbox / f"{CLAIM}.json").read_bytes()
        app = self.open_app("AI Chat")
        self.assertIn("not added to the claim", self.texts(app))
        app.chat_input[0].set_value(NEW_INFORMATION).run()
        self.wait()
        app.run()
        app.run()
        self.assert_clean(app)
        shown = self.texts(app)
        self.assertIn("Your message was not recorded", shown)
        self.assertIn("INTERNAL_TERM", shown)
        self.assertNotIn("No decision was published", shown)
        self.assertEqual(len(self.clis), 1)
        self.assertEqual(len(ui_service.REQUESTS._requests), 1)
        self.assertEqual(ClaimStore(self.paths).load(CLAIM).supplements, ())
        self.assertEqual((self.paths.outbox / f"{CLAIM}.json").read_bytes(), decision)
        self.assertEqual(self.record().session_id, self.origin)


class IntakeAndRuntimeTests(UiMixin, ReviewCommandCase):
    def setUp(self):
        super().setUp()
        self.prepare_ui()
        self.no_sdk()

    def test_the_form_reports_errors_and_saves_a_valid_claim_once(self):
        before = self.inbox_files()
        app = self.open_app("New Claim")
        submit = next(b for b in app.button if b.label == "Submit claim")
        submit.click().run()
        self.assertIn("amount:", self.texts(app))
        self.assertEqual(self.inbox_files(), before)

        app.selectbox(key="new_employee").set_value("Asha Verma")
        app.date_input(key="new_expense_date").set_value(date(2026, 2, 26))
        app.selectbox(key="new_currency").set_value("USD")
        app.text_input(key="new_category").input("meals")
        app.text_input(key="new_vendor").input("Test Vendor")
        app.number_input(key="new_amount").set_value(10.555)
        app.radio(key="new_receipt").set_value("attached")
        app.text_area(key="new_description").input("Lunch.")
        next(b for b in app.button if b.label == "Submit claim").click().run()
        # The widget value is not rounded into something the user did not enter.
        self.assertIn("at most two decimal places", self.texts(app))
        self.assertEqual(self.inbox_files(), before)

        app.number_input(key="new_amount").set_value(10.5)
        app.radio(key="new_receipt").set_value("attached")
        app.text_area(key="new_description").input("Lunch.")
        for _ in range(2):  # a repeated submission saves nothing new
            next(b for b in app.button if b.label == "Submit claim").click().run()
        self.assert_clean(app)
        (added,) = set(self.inbox_files()) - set(before)
        claim = ClaimStore(self.paths).load(added.removesuffix(".json"))
        self.assertEqual(claim.amount, Decimal("10.50"))
        self.assertIn(claim.id, self.texts(app))
        self.assertEqual(ui_service.REQUESTS._requests, [])

    def manual_answers(self, description):
        return {
            "employee": "Asha Verma",
            "expense_date": "2026-02-26",
            "category": "meals",
            "vendor": "Test Vendor",
            "amount": "10.50",
            "currency": "USD",
            "receipt": "attached",
            "pre_approval": "",
            "description": description,
        }

    def test_the_service_requires_a_description(self):
        before = self.inbox_files()
        missing = self.manual_answers("")
        del missing["description"]
        cases = [self.manual_answers(d) for d in (None, "", "   ", " \t\r\n ")]
        for answers in (*cases, missing):
            with self.subTest(description=answers.get("description")):
                result = ui_service.submit_claim(self.paths, answers)
                self.assertIsNone(result.claim)
                self.assertEqual(result.errors, ("Description is required.",))
        self.assertEqual(self.inbox_files(), before)
        saved = ui_service.submit_claim(self.paths, self.manual_answers(" Lunch. "))
        self.assertEqual(saved.claim.description, "Lunch.")

    def test_the_form_refuses_a_blank_description(self):
        before = self.inbox_files()
        app = self.open_app("New Claim")
        self.assertEqual(app.text_area(key="new_description").label, "Description *")
        app.selectbox(key="new_employee").set_value("Asha Verma")
        app.date_input(key="new_expense_date").set_value(date(2026, 2, 26))
        app.selectbox(key="new_currency").set_value("USD")
        app.text_input(key="new_category").input("meals")
        app.text_input(key="new_vendor").input("Test Vendor")
        app.number_input(key="new_amount").set_value(10.5)
        app.radio(key="new_receipt").set_value("attached")
        app.text_area(key="new_description").input("  \n ")
        next(b for b in app.button if b.label == "Submit claim").click().run()
        self.assert_clean(app)
        self.assertIn("Description is required.", [t.value for t in app.text])
        self.assertEqual([s.value for s in app.success], [])
        self.assertEqual(self.inbox_files(), before)
        self.assertEqual(ui_service.REQUESTS._requests, [])

    def test_a_stored_claim_without_a_description_is_still_accepted(self):
        claim = Claim.model_validate(claim_data(description=""))
        ClaimStore(self.paths).save(claim)
        self.assertEqual(ClaimStore(self.paths).load(claim.id).description, "")

    def test_committed_and_reference_directories_cannot_be_the_runtime(self):
        for directory in ("results", "results/nested", "data"):
            with self.subTest(directory=directory), self.assertRaises(ConfigError):
                ui_service.runtime_paths(
                    {ui_service.RUNTIME_VARIABLE: str(PROJECT_ROOT / directory)}
                )
        self.assertEqual(
            ui_service.runtime_paths({}).runtime_dir,
            (PROJECT_ROOT / "ui_runtime").resolve(),
        )
