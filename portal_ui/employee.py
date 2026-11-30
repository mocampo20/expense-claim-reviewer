"""The employee pages: dashboard, new claim, my claims and the employee chat."""

from datetime import date, datetime, timezone

import streamlit as st

from expense_reviewer import ui_service
from expense_reviewer.config import ConfigError
from expense_reviewer.enterprise import employee_chat, employee_service
from expense_reviewer.enterprise.core import Portal
from expense_reviewer.enterprise.workflow import Status
from expense_reviewer.prompts import MAX_QUESTION_LENGTH
from expense_reviewer.terminal import safe_text

from .common import (
    REFUSALS,
    act,
    badge,
    field_table,
    flash,
    money,
    problem,
    rows,
    text_block,
    token,
)

EARLIEST_EXPENSE_DATE = date(2000, 1, 1)


def _claim_rows(claims) -> None:
    rows(
        [
            {
                "Claim ID": c.claim_id,
                "Status": badge(c.status),
                "Expense date": c.expense_date,
                "Category": c.category,
                "Vendor": c.vendor,
                "Claimed": money(c.amount, c.currency),
                "Authorized": money(c.authorized_amount_usd),
            }
            for c in claims
        ]
    )


def dashboard_page(portal: Portal) -> None:
    st.title("My Dashboard")
    data = employee_service.dashboard(portal, token())
    first = st.columns(3)
    first[0].metric("Total submitted claims", data.total, border=True)
    first[1].metric("Pending claims", data.pending, border=True)
    first[2].metric(
        "Requiring information", data.needs_information, border=True
    )
    second = st.columns(4)
    second[0].metric("Approved", data.approved, border=True)
    second[1].metric("Rejected", data.rejected, border=True)
    second[2].metric("Escalated", data.escalated, border=True)
    second[3].metric(
        "Approved reimbursement", money(data.authorized_usd), border=True
    )
    st.caption(
        "Only decisions that Finance has published count. An authorized amount is "
        "not a payment."
    )
    st.subheader("My latest claims")
    claims = employee_service.my_claims(portal, token())
    if claims:
        _claim_rows(claims[:10])
    else:
        st.info("You have no claims yet.")


# --- New claim ----------------------------------------------------------------


def new_claim_page(portal: Portal) -> None:
    st.title("New Expense Claim")
    user = portal.auth.user(token())
    st.text(f"Claimant: {user.employee_name}")
    categories = {c.value: c for c in employee_service.categories(portal)}
    approvals = employee_service.my_preapprovals(portal, token())
    if approvals:
        with st.expander("My pre-approvals"):
            rows(
                [
                    {"Number": i, "Type": kind, "Maximum": money(maximum)}
                    for i, kind, maximum in approvals
                ]
            )
    with st.form("employee_claim"):
        left, right = st.columns(2)
        expense_date = left.date_input(
            "Expense date *", value=None, min_value=EARLIEST_EXPENSE_DATE,
            max_value=datetime.now(timezone.utc).date(), format="YYYY-MM-DD",
            key="claim_date",
        )
        category = right.selectbox(
            "Category *", list(categories), index=None,
            format_func=lambda v: categories[v].label
            + (f" ({categories[v].article})" if categories[v].article else ""),
            placeholder="Choose a category", key="claim_category",
        )
        amount = left.text_input("Amount * (such as 198.50)", key="claim_amount")
        currency = right.selectbox(
            "Currency *", employee_service.currencies(portal), index=None,
            placeholder="Choose a currency", key="claim_currency",
        )
        vendor = left.text_input("Vendor *", key="claim_vendor")
        other = right.text_input(
            "If the category is Other, describe it", key="claim_other"
        )
        receipt = left.radio(
            "Receipt *", ["attached", "missing"], index=None, horizontal=True,
            key="claim_receipt",
        )
        pre_approval = right.text_input(
            "Pre-approval number (only if one applies)", key="claim_preapproval"
        )
        description = st.text_area(
            "Description * (what it was for, who attended, the work purpose)",
            key="claim_description",
        )
        submitted = st.form_submit_button("Submit claim", type="primary")
    st.caption(
        "Receipt files are not uploaded here: state whether you have the receipt. "
        "Submitting does not start an AI review; Finance reviews your claim."
    )
    if not submitted:
        return
    answers = {
        "expense_date": expense_date.isoformat() if expense_date else "",
        "category": category,
        "amount": amount,
        "currency": currency,
        "vendor": vendor,
        "receipt": receipt,
        "pre_approval": pre_approval,
        "description": description,
    }
    saved = st.session_state.get("employee_submission")
    if saved is not None and saved[0] == (answers, other):
        st.info(f"This form was already saved as {saved[1]}. Nothing new was saved.")
        return
    result = employee_service.create_claim(portal, token(), answers, other)
    if result.claim is None:
        problem("The claim was not saved. Correct these fields:", *result.errors)
        return
    st.session_state["employee_submission"] = ((answers, other), result.claim.id)
    st.success(f"Submitted claim {result.claim.id}. Finance can now review it.")
    for warning in result.warnings:
        st.warning(f"Finance will need to resolve this: {warning}")


# --- My claims ----------------------------------------------------------------


def _post_comment(portal: Portal, claim_id: str, key: str) -> None:
    text = st.session_state.get(key, "")
    if act(
        lambda: employee_service.add_comment(portal, token(), claim_id, text),
        "Comment added.",
    ):
        st.session_state[key] = ""


def _preview_information(portal: Portal, claim_id: str, key: str) -> None:
    def preview() -> None:
        text = employee_service.check_information(
            portal, token(), claim_id, st.session_state.get(key, "")
        )
        st.session_state["information_preview"] = (claim_id, text)

    st.session_state.pop("information_preview", None)
    act(preview)


def _discard_information() -> None:
    st.session_state.pop("information_preview", None)


def _confirm_information(portal: Portal, key: str) -> None:
    pending = st.session_state.pop("information_preview", None)
    if pending is None:
        return
    claim_id, text = pending
    if act(
        lambda: employee_service.add_information(portal, token(), claim_id, text),
        "Your information was recorded. Finance can see that there is something new.",
    ):
        st.session_state[key] = ""


def _information_section(portal: Portal, claim) -> None:
    st.subheader("Add supplemental information")
    if claim.information_blocked:
        st.info(claim.information_blocked)
        return
    key = f"information_{claim.claim_id}"
    st.text_input("New information, on one line", key=key)
    st.button(
        "Preview", key="preview_information", on_click=_preview_information,
        args=(portal, claim.claim_id, key),
    )
    pending = st.session_state.get("information_preview")
    if pending is None or pending[0] != claim.claim_id:
        return
    text_block("This exact text will be added to your claim:", pending[1])
    st.warning(
        "It is recorded as your statement and cannot be edited or removed. It does "
        "not attach a receipt or grant a pre-approval."
    )
    left, right = st.columns(2)
    left.button(
        "Confirm and send to Finance", type="primary", key="confirm_information",
        on_click=_confirm_information, args=(portal, key),
    )
    right.button("Discard", key="discard_information", on_click=_discard_information)


def _show_claim(portal: Portal, claim) -> None:
    st.markdown(f"**Status:** {badge(claim.status)}")
    if claim.authorized_amount_usd is not None:
        st.metric(
            "Authorized reimbursement", money(claim.authorized_amount_usd),
            border=True,
        )
    st.subheader("Finance decisions")
    if not claim.decisions:
        st.info("Finance has not published a decision for this claim yet.")
    for position, decision in enumerate(reversed(claim.decisions)):
        label = "Latest decision" if position == 0 else "Earlier decision"
        with st.container(border=True):
            st.text(
                f"{label}: {decision.label} · {money(decision.authorized_amount_usd)}"
                f" · published {decision.published_at}"
            )
            text_block("Response from Finance", decision.response)
    if claim.decisions and claim.status not in (
        Status.APPROVED, Status.REJECTED, Status.NEEDS_INFORMATION, Status.ESCALATED,
    ):
        st.caption("The claim has been reopened. A new decision is pending.")

    st.subheader("Claim details")
    field_table(
        [
            ("Claim ID", claim.claim_id),
            ("Submitted at", claim.submitted_at),
            ("Expense date", claim.expense_date),
            ("Category", claim.category),
            ("Vendor", claim.vendor),
            ("Amount", money(claim.amount, claim.currency)),
            ("Receipt", claim.receipt),
            ("Pre-approval", claim.pre_approval or "—"),
        ]
    )
    text_block("Description", claim.description)
    if claim.supplements:
        st.write("Information you added")
        rows(
            [{"ID": i, "Added at": at, "Text": t} for i, at, t in claim.supplements]
        )

    st.subheader("Comments")
    if claim.comments:
        rows([{"Time": at, "From": who, "Comment": t} for at, who, t in claim.comments])
    key = f"comment_{claim.claim_id}"
    st.text_area("Add a comment for Finance", key=key, max_chars=1000)
    st.button(
        "Post comment", key="post_comment", on_click=_post_comment,
        args=(portal, claim.claim_id, key),
    )
    st.caption(
        "A comment is a message. To add facts that the review must consider, use "
        "supplemental information below."
    )
    _information_section(portal, claim)
    with st.expander("History"):
        rows(
            [
                {"Time": h.time, "Event": h.what, "Detail": h.detail}
                for h in claim.history
            ]
        )


def my_claims_page(portal: Portal) -> None:
    st.title("My Claims")
    status = st.selectbox(
        "Filter by status", [None, *Status],
        format_func=lambda s: "All statuses" if s is None else badge(s),
        key="my_status",
    )
    claims = employee_service.my_claims(portal, token(), status)
    if not claims:
        st.info("No claims match.")
        return
    _claim_rows(claims)
    by_id = {c.claim_id: c for c in claims}
    chosen = st.selectbox(
        "Open a claim", list(by_id), key="my_claim",
        format_func=lambda i: safe_text(f"{i} · {by_id[i].vendor}"),
    )
    _show_claim(portal, employee_service.my_claim(portal, token(), chosen))


# --- Employee chat ------------------------------------------------------------


def _send(portal: Portal, key: str) -> None:
    question = st.session_state.get(key) or ""

    def start() -> None:
        settings = ui_service.live_settings()
        employee_chat.CONVERSATIONS.start(portal, token(), question, settings)

    try:
        act(start)
    except ConfigError:
        flash("error", "The AI chat is not available. Contact an administrator.")


def _resolve_proposal(portal: Portal, turn_id: str, confirm: bool) -> None:
    conversations = employee_chat.CONVERSATIONS
    if confirm:
        act(
            lambda: conversations.confirm(portal, token(), turn_id),
            "Your information was recorded. Finance can see that there is "
            "something new.",
        )
    else:
        act(
            lambda: conversations.discard(portal, token(), turn_id),
            "Discarded. Nothing was recorded.",
        )


def _show_turn(portal: Portal, turn) -> None:
    with st.chat_message("user"):
        st.text(turn.question)
    if not turn.done:
        return
    result = turn.result
    with st.chat_message("assistant"):
        if result.state == "answered":
            st.text(result.answer)
        elif result.state == "withheld":
            st.warning(
                "The assistant's answer was withheld by the safety checks. Check "
                "your claim on My Claims, or post a comment to ask Finance."
            )
        else:
            st.error(
                "The assistant could not answer. Nothing was changed. A request "
                "that was sent may still have been billed."
            )
        if result.proposal is None:
            return
        claim_id, text = result.proposal
        with st.container(border=True):
            st.write("**Proposed supplemental information (preview)**")
            st.text(f"For claim {claim_id}")
            st.code(safe_text(text), language=None, wrap_lines=True)
            if turn.proposal_state is not None:
                st.caption(f"This proposal was {turn.proposal_state}.")
                return
            st.warning(
                "Nothing is recorded yet. Check that the text is exactly what you "
                "mean. Once confirmed it cannot be edited or removed."
            )
            left, right = st.columns(2)
            left.button(
                "Confirm and send to Finance", type="primary",
                key=f"confirm_proposal_{turn.turn_id}",
                on_click=_resolve_proposal, args=(portal, turn.turn_id, True),
            )
            right.button(
                "Discard", key=f"discard_proposal_{turn.turn_id}",
                on_click=_resolve_proposal, args=(portal, turn.turn_id, False),
            )


@st.fragment(run_every=1.0)
def _wait_for(turn) -> None:
    if turn.done:
        st.rerun(scope="app")
    st.status("Waiting for the assistant…", state="running")


def chat_page(portal: Portal) -> None:
    st.title("AI Chat")
    st.caption(
        "Ask about your own claims, the expense policy or how to fill in a claim. "
        "The assistant cannot decide or change anything. Answers are screened but "
        "not verified: the published decision on My Claims is the record."
    )
    try:
        turns = employee_chat.CONVERSATIONS.history(portal, token())
    except REFUSALS as error:
        problem("The chat is not available.", str(error))
        return
    for turn in turns:
        _show_turn(portal, turn)
    running = next((t for t in turns if not t.done), None)
    if running is not None:
        _wait_for(running)
        return
    try:
        ui_service.live_settings()
    except ConfigError:
        st.info("The AI chat is not available. Contact an administrator.")
        return
    st.caption(
        f"Each message is one paid AI request and is sent to the Claude API. "
        f"{len(turns)} of {employee_chat.MAX_MESSAGES_PER_SESSION} messages used "
        "in this sign-in."
    )
    st.chat_input(
        "Ask about your claims or the expense policy", key="employee_question",
        max_chars=MAX_QUESTION_LENGTH, on_submit=_send,
        args=(portal, "employee_question"),
    )
