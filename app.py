"""Streamlit interface of the Expense Claim Reviewer.

Run from the project folder:  python -m streamlit run app.py

Only three callbacks start a live request: ``start_review``, ``send_question``
and ``start_reevaluation``. Drawing a page never does.

Claim text, replies and model text are untrusted. They are shown only with
``st.text``, ``st.code`` and ``st.dataframe``, never as Markdown, which could
make the browser load a link or an image that the text names.
"""

import os
from datetime import date, datetime, timezone

import streamlit as st

from expense_reviewer import sessions, ui_service
from expense_reviewer.config import ConfigError, Paths
from expense_reviewer.models import format_timestamp
from expense_reviewer.money import format_amount
from expense_reviewer.policy_index import load_policy_index
from expense_reviewer.prompts import MAX_QUESTION_LENGTH
from expense_reviewer.storage import (
    ClaimStore,
    StorageError,
    SupplementStore,
    supplement_text_problem,
)
from expense_reviewer.terminal import safe_text
from expense_reviewer.ui_service import REQUESTS, Level, RequestKind, State

INDICATORS = {
    "approve": "🟢 Approve",
    "reject": "🔴 Reject",
    "needs_info": "🟠 Needs info",
    "escalate": "🟣 Escalate",
}
PENDING = "⚪ Pending"
SUMMARY_CARDS = {
    "approve": "🟢 Recommended approvals",
    "reject": "🔴 Rejected claims",
    "needs_info": "🟠 Need more information",
    "escalate": "🟣 Escalated claims",
}
ATTENTION = "⚠️ Needs attention"
NAVY = "#1f4e79"
EVENT_MARKS = {
    Level.PHASE: "▶",
    Level.CALL: "→",
    Level.SUCCESS: "✓",
    Level.ERROR: "✗",
    Level.RETRY: "↻",
}
EARLIEST_EXPENSE_DATE = date(2000, 1, 1)
COST_WARNING = (
    "Live requests send claim data to the Claude API and **consume API credits**."
)
CLAIM_FIELDS = (
    "employee", "expense_date", "category", "vendor", "receipt", "pre_approval",
)


def indicator(view: ui_service.SavedView) -> str:
    if view.outcome is not None:
        return INDICATORS[view.outcome]
    return PENDING if view.status == "not reviewed" else ATTENTION


def plain_table(rows: list[dict]) -> None:
    st.dataframe(rows, hide_index=True, width="stretch")


def field_table(pairs: list[tuple[str, str]]) -> None:
    plain_table([{"Field": name, "Value": safe_text(value)} for name, value in pairs])


def problem(title: str, *details: str) -> None:
    """A fixed title, then details as plain text."""
    st.error(title)
    for detail in details:
        st.text(safe_text(detail))


def choose_claim(claims: list, label: str):
    """A claim selector that keeps the choice when the page changes."""
    ids = [claim.id for claim, _ in claims]
    by_id = {claim.id: (claim, view) for claim, view in claims}
    previous = st.session_state.get("selected_claim")
    chosen = st.selectbox(
        label,
        ids,
        index=ids.index(previous) if previous in ids else 0,
        format_func=lambda i: safe_text(
            f"{i} · {by_id[i][0].employee} · {indicator(by_id[i][1])}"
        ),
    )
    st.session_state["selected_claim"] = chosen
    return by_id[chosen]


# --- Pages without live requests -----------------------------------------------


def dashboard_page(paths: Paths) -> None:
    st.title("Dashboard")
    data = ui_service.overview(paths)
    columns = st.columns(4)
    columns[0].metric("Total claims", data.total, border=True)
    columns[1].metric("Pending reviews", data.pending, border=True)
    columns[2].metric("Reviewed claims", data.reviewed, border=True)
    columns[3].metric(
        "Total recommended",
        ui_service.amount_text(data.recommended_usd),
        border=True,
    )
    for column, decision in zip(st.columns(4), ui_service.DECISIONS):
        column.metric(SUMMARY_CARDS[decision], data.count(decision), border=True)
    st.caption(
        "These are AI recommendations, not final human approvals. This application "
        "pays and escalates nothing."
    )
    if data.needs_attention:
        st.warning(
            f"{data.needs_attention} claim(s) have a decision that is unverified, "
            "inconsistent or unreadable. They are not counted as reviewed."
        )
    st.subheader("Decision distribution")
    if data.reviewed:
        st.bar_chart(
            [
                {"Decision": INDICATORS[d].split(" ", 1)[1], "Claims": data.count(d)}
                for d in ui_service.DECISIONS
            ],
            x="Decision",
            y="Claims",
            color=NAVY,
            horizontal=True,
            sort=False,
            height=220,
        )
    else:
        st.info("The chart appears once a claim has a verified decision.")
    st.subheader("Claims")
    if data.claims:
        plain_table(
            [
                {
                    "Claim ID": claim.id,
                    "Employee": safe_text(claim.employee),
                    "Expense date": claim.expense_date.isoformat(),
                    "Original amount": format_amount(claim.amount),
                    "Currency": safe_text(claim.currency),
                    "Review status": indicator(view),
                }
                for claim, view in data.claims
            ]
        )
    else:
        st.info("No claims yet. Add one on the New Claim page.")
    for message in data.problems:
        problem("A claim file cannot be read.", message)


def new_claim_page(paths: Paths) -> None:
    st.title("New Claim")
    employees, currencies = ui_service.form_choices(paths)
    with st.form("new_claim"):
        left, right = st.columns(2)
        employee = left.selectbox(
            "Employee", employees, index=None,
            placeholder="Choose an employee", key="new_employee",
        )
        expense_date = right.date_input(
            "Expense date", value=None, min_value=EARLIEST_EXPENSE_DATE,
            max_value=datetime.now(timezone.utc).date(), format="YYYY-MM-DD",
            key="new_expense_date",
        )
        category = left.text_input(
            "Category (e.g. meals, travel, equipment)", key="new_category"
        )
        vendor = right.text_input("Vendor", key="new_vendor")
        amount = left.number_input(
            "Amount", value=None, step=0.01, format="%.2f", key="new_amount"
        )
        currency = right.selectbox(
            "Currency", currencies, index=None,
            placeholder="Choose a currency", key="new_currency",
        )
        receipt = left.radio(
            "Receipt", ["attached", "missing"], index=None,
            horizontal=True, key="new_receipt",
        )
        pre_approval = right.text_input(
            "Pre-approval number (optional)", key="new_pre_approval"
        )
        description = st.text_area("Description *", key="new_description")
        submitted = st.form_submit_button("Submit claim", type="primary")
    st.caption("Saving or importing a claim never starts an AI review.")
    answers = {
        "employee": employee,
        "expense_date": expense_date.isoformat() if expense_date else "",
        "category": category,
        "vendor": vendor,
        "amount": ui_service.number_text(amount),
        "currency": currency,
        "receipt": receipt,
        "pre_approval": pre_approval,
        "description": description,
    }
    if submitted:
        saved = st.session_state.get("last_submission")
        if saved is not None and saved[0] == (paths.runtime_dir, answers):
            st.info(f"This form was already saved as {saved[1]}. Nothing new was saved.")
        else:
            result = ui_service.submit_claim(paths, answers)
            if result.claim is None:
                problem("The claim was not saved. Correct these fields:", *result.errors)
            else:
                st.session_state["last_submission"] = (
                    (paths.runtime_dir, answers), result.claim.id,
                )
                st.success(f"Saved claim {result.claim.id}. It has not been reviewed.")
                for warning in result.warnings:
                    st.warning(f"The review must resolve this: {warning}")

    st.divider()
    st.subheader("Sample claims")
    st.write("Copy the original sample claims into this runtime directory.")
    if st.button("Import sample claims"):
        report = ui_service.import_samples(paths)
        if report.imported or report.unchanged:
            st.success(
                f"Imported {report.imported}, already present {report.unchanged}."
            )
        if report.errors:
            problem("Some claims were refused.", *report.errors)


# --- Starting live requests -----------------------------------------------------


def launch(
    paths: Paths, claim_id: str, kind: RequestKind, question: str | None = None
) -> None:
    if REQUESTS.start(paths, claim_id, kind, question) is None:
        st.session_state["notice"] = (
            "A live request is already running. Nothing new was sent."
        )


def confirmed(key: str) -> bool:
    """Use up a confirmation, so that one tick allows one request."""
    ticked = st.session_state.get(key, False)
    st.session_state[key] = False
    return ticked


def start_review(paths: Paths, claim_id: str, key: str) -> None:
    if confirmed(key):
        launch(paths, claim_id, RequestKind.REVIEW)


def start_reevaluation(paths: Paths, claim_id: str, key: str) -> None:
    if confirmed(key):
        launch(paths, claim_id, RequestKind.REEVALUATION)


def send_question(paths: Paths, claim_id: str, key: str) -> None:
    question = (st.session_state.get(key) or "").strip()
    if question:
        launch(paths, claim_id, RequestKind.QUESTION, question)


def event_log(request: ui_service.LiveRequest, target=st) -> None:
    target.code(
        "\n".join(
            f"{event.elapsed:6.1f}s  {EVENT_MARKS[event.level]} {event.text}"
            for event in list(request.events)
        ),
        language=None,
        wrap_lines=True,
    )


@st.fragment(run_every=1.0)
def follow_running_request(request: ui_service.LiveRequest) -> None:
    """Redraws only itself until the request ends. It starts nothing."""
    if request.done:
        st.rerun(scope="app")
    # Not used as ``with``: leaving the block would show the run as complete.
    panel = st.status(
        f"{State.RUNNING.value}: {request.kind.name.lower()} of "
        f"{request.claim_id} · {request.elapsed:.0f}s elapsed",
        state="running",
        expanded=True,
    )
    panel.write(f"Current status: {request.phase}")
    event_log(request, panel)
    panel.caption(
        "▶ phase · → tool call · ✓ result · ✗ tool error · ↻ another attempt "
        "after an error. Only tool names, allowed arguments and outcomes are "
        "shown, as the SDK reports them; they are verified after the run."
    )
    st.caption("You can change pages. The request continues and is not sent again.")


def show_progress(request: ui_service.LiveRequest) -> None:
    """The finished request's events and execution metadata."""
    state = ui_service.request_state(request)
    mark = "✅" if state in (State.PUBLISHED, State.ANSWERED) else "❌"
    with st.expander(
        f"{mark} {state.value} · {request.elapsed:.1f}s · tool trace and cost"
    ):
        event_log(request)
        outcome = request.outcome
        if outcome is not None:
            verified = "passed" if outcome.report.verified else "failed"
            field_table(
                [("Run verification", verified), *ui_service.usage_summary(outcome)]
            )


def show_result(request: ui_service.LiveRequest) -> None:
    """How a finished request ended. A decision is read from its file elsewhere."""
    outcome = request.outcome
    state = ui_service.request_state(request)
    if outcome is None:
        problem(
            f"{state.value}. Nothing was retried. Check the saved decision before "
            "trying again.",
            request.error,
        )
    elif outcome.answer is not None:
        st.caption(
            "Screened model text: it passed the wording checks, but its statements "
            "are not verified. The saved decision is the record."
        )
        st.text(outcome.answer)
    elif state is State.WITHHELD and request.kind is RequestKind.QUESTION:
        problem(
            f"{state.value}. The saved decision is unchanged. Nothing was retried.",
            *outcome.details,
        )
        st.info(
            "Your message was not recorded as claim information. If it holds new "
            "information, copy it into **Add supplemental information**, record it, "
            "then request a reevaluation."
        )
    elif outcome.reviewed:
        st.success(
            f"Verified decision published as revision {outcome.published.revision}. "
            "It is a recommendation: nothing has been paid or sent."
        )
        if "AUDIT_FAILED_AFTER_PUBLICATION" in outcome.details:
            st.warning("The audit log could not record the publication.")
    else:
        report = outcome.report
        details = [f"Outcome: {outcome.status.value}", *outcome.details]
        if report.problems:
            details.append(f"Verification codes: {', '.join(report.problems)}")
        details += [f"Init diagnostic: {line}" for line in report.init_diagnostics]
        problem(
            f"{state.value}. No decision was published. Any earlier decision is "
            "unchanged. Nothing was retried.",
            *details,
        )
    if outcome is not None and outcome.session_problem:
        st.warning(
            "The decision was published, but the follow-up session was not saved "
            f"({outcome.session_problem}). Follow-ups are not available."
        )
    show_progress(request)


# --- Claim review ---------------------------------------------------------------


def show_claim(claim) -> None:
    st.subheader("Original claim")
    field_table(
        [
            ("claim_id", claim.id),
            ("submitted_at", claim.submitted_at),
            ("amount", f"{format_amount(claim.amount)} {claim.currency}"),
            *((name, str(getattr(claim, name) or "—")) for name in CLAIM_FIELDS),
        ]
    )
    st.text("Description:")
    st.code(claim.description or " ", language=None, wrap_lines=True)
    if claim.supplements:
        st.write("Supplemental information (unverified statements added in chat)")
        plain_table(
            [
                {"ID": s.id, "Confirmed at": s.confirmed_at, "Text": s.text}
                for s in claim.supplements
            ]
        )


def policy_titles(paths: Paths) -> dict[str, str]:
    try:
        return {a.article_id: a.title for a in load_policy_index(paths).articles}
    except StorageError:
        return {}


def bullets(lines: tuple[str, ...]) -> str:
    return "\n".join(f"- {safe_text(line)}" for line in lines)


def show_decision(
    paths: Paths,
    view: ui_service.SavedView,
    title: str = "Current verified decision",
) -> None:
    st.subheader(title)
    if view.decision is None:
        if view.status == "not reviewed":
            st.info("This claim has no decision yet.")
        else:
            problem("No verified decision can be shown.", view.status)
        return
    decision = view.decision
    columns = st.columns(3)
    columns[0].metric("Decision", INDICATORS[view.outcome])
    columns[1].metric("Recommended amount", ui_service.amount_text(view.amount))
    columns[2].metric("Revision", view.revision)
    st.caption("A recommendation: nothing has been paid, escalated or sent.")
    titles = policy_titles(paths)
    references = [f"{ref} · {titles.get(ref, '')}" for ref in decision["policy_refs"]]
    st.write("Policy references")
    st.text("\n".join(references) or "none")
    st.write("Flags")
    st.text(", ".join(decision["flags"]) or "none")
    if decision["escalate_to"] != "none":
        st.warning(
            f"Recommended escalation to **{decision['escalate_to']}**. "
            "Nobody has been contacted."
        )
        st.text(safe_text(decision.get("escalation_reason") or ""))
    st.write("Draft reply to the employee (read it before sending)")
    st.code(decision["reply_to_employee"], language=None, wrap_lines=True)
    notes = ui_service.reviewer_notes(view.record)
    st.write("Reviewer warnings (for the finance reviewer, not the employee)")
    st.text(bullets(notes.warnings) or "none")
    if notes.purpose_notes or notes.quoted_purposes:
        st.write("Business purpose notes (advisory)")
        st.caption(
            "These notes come from this project's interpretation, not from the "
            "expense policy. They are not flags or policy violations, and writing "
            "them does not change the decision."
        )
        if notes.purpose_notes:
            st.info("Check the business purpose before you decide.")
            st.text(bullets(notes.purpose_notes))
        if notes.quoted_purposes:
            st.write("Purpose text quoted from the claim (unverified)")
            st.text(bullets(notes.quoted_purposes))
    stamp = view.record.get("verification") or {}
    with st.expander("Verification metadata of this revision"):
        field_table(
            [
                (name, str(value))
                for name, value in stamp.items()
                if value is None or isinstance(value, (str, int, float))
                or name == "total_cost_usd"
            ]
        )


def review_page(paths: Paths) -> None:
    st.title("Claims & Review")
    data = ui_service.overview(paths)
    for message in data.problems:
        problem("A claim file cannot be read.", message)
    if not data.claims:
        st.info("No claims yet. Add one on the New Claim page.")
        return
    claim, view = choose_claim(list(data.claims), "Claim")
    running = REQUESTS.running
    st.write(f"Review status: **{indicator(view)}**")
    # Progress and then the result are shown above the tabs: a finished run
    # redraws the page, which selects the first tab again.
    history = REQUESTS.history(paths, claim.id, RequestKind.REVIEW)
    if running is not None:
        follow_running_request(running)
    elif history and history[-1].done:
        st.subheader("Last review in this server session")
        show_result(history[-1])
    details, live = st.tabs(["Details and decision", "AI review"])
    with details:
        show_claim(claim)
        show_decision(paths, view)
    with live:
        st.warning(COST_WARNING)
        if view.decision is not None:
            st.write(
                "A new review replaces the current decision only if it is verified. "
                "It also starts a new chat session for this claim."
            )
        blocked = running is not None
        try:
            settings = ui_service.live_settings()
        except ConfigError as error:
            blocked = True
            problem(
                "Live review is unavailable. Fix the settings in your environment "
                "or .env file (see .env.example).",
                str(error),
            )
        else:
            columns = st.columns(3)
            columns[0].metric(
                "Budget per run", f"USD {settings.max_budget_usd}", border=True
            )
            columns[1].metric("Turn limit", settings.max_turns, border=True)
            columns[2].metric(
                "Time limit", f"{settings.timeout_seconds} s", border=True
            )
            st.caption(
                f"Model: {settings.model}. The budget is enforced on the CLI's cost "
                "estimate, which is not a billing amount."
            )
        key = f"confirm_review_{claim.id}"
        agreed = st.checkbox(
            "I understand that this review consumes API credits.",
            key=key,
            disabled=blocked,
        )
        st.button(
            "Run AI Review",
            type="primary",
            key="run_review",
            disabled=blocked or not agreed,
            on_click=start_review,
            args=(paths, claim.id, key),
        )


# --- AI chat --------------------------------------------------------------------


def show_conversation(paths: Paths, claim_id: str) -> None:
    history = REQUESTS.history(
        paths, claim_id, RequestKind.QUESTION, RequestKind.REEVALUATION
    )
    for request in history:
        with st.chat_message("user"):
            st.text(request.question or "Reevaluate with the recorded information.")
        if request.done:
            with st.chat_message("assistant"):
                show_result(request)


def preview_supplement(claim_id: str, revision: int, session_id: str) -> None:
    text = (st.session_state.get(f"supplement_{claim_id}") or "").strip()
    st.session_state["pending_supplement"] = (claim_id, text, revision, session_id)


def discard_supplement() -> None:
    st.session_state.pop("pending_supplement", None)


def record_supplement(paths: Paths) -> None:
    """Store exactly the previewed text, once."""
    pending = st.session_state.pop("pending_supplement", None)
    if pending is None or REQUESTS.running is not None:
        return
    claim_id, text, revision, session_id = pending
    try:
        entry = SupplementStore(paths).add(
            claim_id,
            text,
            confirmed_at=format_timestamp(datetime.now(timezone.utc)),
            decision_revision=revision,
            session_id=session_id,
        )
    except StorageError as error:
        st.session_state["notice"] = safe_text(str(error))
        return
    st.session_state[f"supplement_{claim_id}"] = ""
    st.session_state["notice"] = (
        f"Recorded as {entry.id}. The saved decision is unchanged until a "
        "reevaluation is verified."
    )


def supplement_section(paths: Paths, session: sessions.OpenSession) -> None:
    claim_id = session.record.claim_id
    with st.expander("Add supplemental information (offline)"):
        st.text_input("New information, on one line", key=f"supplement_{claim_id}")
        st.button(
            "Preview",
            key="preview_supplement",
            on_click=preview_supplement,
            args=(claim_id, session.revision, session.record.session_id),
        )
        pending = st.session_state.get("pending_supplement")
        if pending is None or pending[0] != claim_id:
            return
        text = pending[1]
        reason = supplement_text_problem(text)
        if reason is not None:
            st.error(f"This cannot be recorded: {reason}.")
            return
        st.write("This exact text will be recorded:")
        st.code(text, language=None, wrap_lines=True)
        st.warning(
            "It is stored as an UNVERIFIED statement by the chat user. It does not "
            "attach a receipt, grant a pre-approval or change a claim field. It "
            "cannot be edited or removed, and later live requests send it to the "
            "Claude API."
        )
        left, right = st.columns(2)
        left.button(
            "Confirm and record",
            type="primary",
            key="confirm_supplement",
            on_click=record_supplement,
            args=(paths,),
        )
        right.button("Discard", key="discard_supplement", on_click=discard_supplement)


def reevaluation_section(paths: Paths, session: sessions.OpenSession) -> None:
    claim_id = session.record.claim_id
    st.subheader("Reevaluation")
    if not session.claim_changed_since_decision:
        st.caption(
            "The saved decision reflects all recorded information. Record new "
            "information to enable a reevaluation."
        )
        return
    st.warning("The saved decision does not reflect all recorded information.")
    key = f"confirm_reevaluation_{claim_id}"
    agreed = st.checkbox(
        "I understand that this reevaluation consumes API credits.", key=key
    )
    st.button(
        "Reevaluate decision",
        type="primary",
        key="run_reevaluation",
        disabled=not agreed,
        on_click=start_reevaluation,
        args=(paths, claim_id, key),
    )


def chat_page(paths: Paths) -> None:
    st.title("AI Chat")
    data = ui_service.overview(paths)
    reviewed = [(c, v) for c, v in data.claims if v.decision is not None]
    running = REQUESTS.running
    if running is not None:
        # Files change while a request runs, so the session is not inspected now.
        show_conversation(paths, running.claim_id)
        follow_running_request(running)
        return
    if not reviewed:
        st.info("Chat is available after a claim has a verified decision.")
        return
    claim, view = choose_claim(reviewed, "Claim to discuss")
    st.warning(f"{COST_WARNING} Each message you send is one live request.")
    st.write(
        f"Saved decision: **{INDICATORS[view.outcome]}** · "
        f"{ui_service.amount_text(view.amount)} · revision {view.revision} "
        "(a recommendation)"
    )
    try:
        settings = ui_service.live_settings()
        session = sessions.open_session(paths, claim.id, settings)
    except ConfigError as error:
        show_conversation(paths, claim.id)
        problem("Chat is unavailable: the configuration is not usable.", str(error))
        return
    except sessions.SessionError as error:
        show_conversation(paths, claim.id)
        problem(
            "The earlier conversation cannot be resumed, so the assistant does not "
            "remember it here. No new session was started and nothing was sent.",
            f"{error.code}: {error.message}",
            error.hint,
        )
        return
    record = session.record
    st.caption(
        f"SDK session {record.session_id} · {len(record.turns)} verified turn(s) · "
        f"session cost as reported USD {record.reported_cost_usd:.4f} "
        f"({record.turns_without_cost} turn(s) without a reported cost). "
        f"Limits per request: {settings.max_turns} turns, USD "
        f"{settings.max_budget_usd}, {settings.timeout_seconds} seconds. "
        "There is no total limit for the chat."
    )
    st.caption(
        "The conversation is kept in the SDK transcript. This page lists only the "
        "messages sent since the server started."
    )
    if st.toggle("Show the full verified decision", key=f"inspect_{claim.id}"):
        show_decision(paths, view)
    supplement_section(paths, session)
    reevaluation_section(paths, session)
    st.divider()
    show_conversation(paths, claim.id)
    key = f"question_{claim.id}"
    st.caption(
        "Chat messages are questions only: they are not added to the claim and "
        "cannot change the decision. To provide new information, use **Add "
        "supplemental information** above, then request a reevaluation."
    )
    st.chat_input(
        "Ask about this decision (live: consumes API credits)",
        key=key,
        max_chars=MAX_QUESTION_LENGTH,
        on_submit=send_question,
        args=(paths, claim.id, key),
    )


# --- The application ------------------------------------------------------------

PAGES = {
    "Dashboard": dashboard_page,
    "New Claim": new_claim_page,
    "Claims & Review": review_page,
    "AI Chat": chat_page,
}


def main() -> None:
    st.set_page_config(
        page_title="Expense Claim Reviewer", page_icon="🧾", layout="wide"
    )
    try:
        paths = ui_service.runtime_paths(os.environ)
    except ConfigError as error:
        problem("The runtime directory cannot be used.", str(error))
        return
    with st.sidebar:
        st.header("Expense Claim Reviewer")
        page = st.radio("Navigation", list(PAGES), key="page")
        st.divider()
        st.caption("Runtime data directory")
        st.code(str(paths.runtime_dir), language=None, wrap_lines=True)
        st.caption("Decisions are recommendations. Nothing is paid or sent.")
        if REQUESTS.running is not None:
            st.info("A live request is running.")
    notice = st.session_state.pop("notice", None)
    if notice:
        st.info(notice)
    try:
        PAGES[page](paths)
    except StorageError as error:
        problem("Stored data cannot be read.", str(error))
    except Exception as error:  # the type only: the text may hold private data
        problem("This page could not be shown.", type(error).__name__)


# Streamlit runs this file as __main__. The portal (portal.py) imports it to
# reuse the display functions, which must not draw this application.
if __name__ == "__main__":
    main()
