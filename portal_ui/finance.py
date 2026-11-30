"""The finance pages: dashboard, review queue, human decisions and chat."""

from decimal import Decimal

import streamlit as st

import app as assessment_ui
from expense_reviewer import sessions, ui_service
from expense_reviewer.config import ConfigError
from expense_reviewer.enterprise import finance_service
from expense_reviewer.enterprise.core import Portal
from expense_reviewer.enterprise.workflow import DECISION_LABELS, Status
from expense_reviewer.engine import claim_digest
from expense_reviewer.money import format_amount, parse_amount_text
from expense_reviewer.prompts import MAX_QUESTION_LENGTH
from expense_reviewer.terminal import safe_text
from expense_reviewer.ui_service import RequestKind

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

SECTIONS = ("Claim", "AI review", "Human decision", "History and notes")
AI_KINDS = (RequestKind.REVIEW, RequestKind.REEVALUATION)
FLAG_MEANINGS = {
    "alcohol_excluded": "Alcohol was removed from the amount (EX-201).",
    "over_limit": "A policy limit reduced the amount.",
    "duplicate": "The claim repeats an earlier claim (EX-205).",
    "late_submission": "Submitted after the 60-day deadline (EX-204).",
    "split_purchase": "Same-day purchases may avoid a threshold (EX-205).",
    "missing_receipt": "A required receipt is missing (EX-204).",
    "invalid_preapproval": "A required pre-approval is missing or invalid (EX-206).",
    "prohibited_item": "An item is never reimbursable (EX-205).",
    "double_claim": "A meal is already covered by the per diem (EX-202).",
    "monthly_cap_exceeded": "The monthly cap would be exceeded (EX-205).",
    "injection_attempt": "Claim text tried to instruct the reviewer.",
}


def dashboard_page(portal: Portal) -> None:
    st.title("Financial Dashboard")
    data = finance_service.dashboard(portal, token())
    for line in (
        (
            ("Total claims", data.total),
            ("Pending AI review", data.pending_ai_review),
            ("Pending human review", data.pending_human_review),
            ("Under review now", data.under_review),
        ),
        (
            ("Requiring information", data.needs_information),
            ("Newly submitted information", data.new_information),
            ("Approved", data.approved),
            ("Rejected", data.rejected),
            ("Escalated", data.escalated),
        ),
    ):
        for column, (label, value) in zip(st.columns(len(line)), line):
            column.metric(label, value, border=True)
    st.caption(
        "Pending AI review counts Submitted and Information Submitted claims. "
        "Statuses come from published human decisions, never from the AI alone."
    )
    if data.attention:
        st.warning(f"{data.attention} claim(s) have an AI decision that cannot be trusted.")
    st.subheader("Requested versus authorized")
    if data.totals:
        rows(
            [
                {
                    "Currency": t.currency,
                    "Claims": t.claims,
                    "Requested (that currency)": format_amount(t.requested),
                    "Approved claims": t.approved_claims,
                    "Requested of approved (that currency)": format_amount(
                        t.requested_of_approved
                    ),
                    "Authorized (USD)": format_amount(t.authorized_usd),
                }
                for t in data.totals
            ]
        )
        authorized = sum((t.authorized_usd for t in data.totals), Decimal("0.00"))
        st.metric("Total authorized", money(authorized), border=True)
        st.caption(
            "Requested amounts are in their own currencies and are not added "
            "together. Authorizations are recorded in USD."
        )
    else:
        st.info("No claims yet.")
    for message in data.problems:
        problem("A claim cannot be read.", message)


# --- Review queue -------------------------------------------------------------


def _recommendation(state) -> str:
    if state.ai.decision is None:
        return "—" if state.ai.status == "not reviewed" else "⚠️ untrusted file"
    outcome = DECISION_LABELS[state.ai.outcome]
    return outcome if state.ai_current else f"{outcome} (outdated)"


def queue_page(portal: Portal) -> None:
    st.title("Expense Claim Review Queue")
    left, right = st.columns(2)
    search = left.text_input(
        "Search by claim ID, employee, vendor, category or description",
        key="queue_search",
    )
    statuses = right.multiselect(
        "Statuses", list(Status), format_func=badge, key="queue_statuses"
    )
    states, problems = finance_service.queue(
        portal, token(), search=search, statuses=tuple(statuses)
    )
    for message in problems:
        problem("A claim cannot be read.", message)
    if not states:
        st.info("No claims match.")
        return
    rows(
        [
            {
                "Claim ID": s.claim.id,
                "Employee": s.claim.employee,
                "Status": badge(s.status),
                "Submitted": s.claim.submitted_at,
                "Vendor": s.claim.vendor,
                "Requested": money(s.claim.amount, s.claim.currency),
                "AI recommendation": _recommendation(s),
                "Authorized": money(s.authorized_amount_usd),
            }
            for s in states
        ]
    )
    ids = [s.claim.id for s in states]
    by_id = {s.claim.id: s for s in states}
    previous = st.session_state.get("finance_selected")
    chosen = st.selectbox(
        "Open a claim", ids,
        index=ids.index(previous) if previous in ids else 0,
        format_func=lambda i: safe_text(f"{i} · {by_id[i].claim.employee}"),
    )
    st.session_state["finance_selected"] = chosen
    detail = finance_service.claim_detail(portal, token(), chosen)
    st.markdown(f"**Status:** {badge(detail.state.status)}")
    section = st.radio("Section", SECTIONS, horizontal=True, key="finance_section")
    st.divider()
    {
        "Claim": _claim_section,
        "AI review": _ai_section,
        "Human decision": _decision_section,
        "History and notes": _history_section,
    }[section](portal, detail)


def _claim_section(portal: Portal, detail) -> None:
    assessment_ui.show_claim(detail.state.claim)
    st.subheader("Employee")
    employee = detail.employee
    if employee is None:
        st.warning("There is no directory record for this claimant.")
    else:
        field_table(
            [
                ("Employee number", employee.employee_id),
                ("Name", employee.name),
                ("Record", "active" if employee.active else "inactive"),
                ("Grade", employee.grade),
                ("Manager", employee.manager or "—"),
                ("Cost center", employee.cost_center or "—"),
                ("Monthly cap", money(employee.monthly_cap_usd)),
                ("Month to date (records)", money(employee.month_to_date_usd)),
                (
                    "Authorized on other portal claims",
                    money(detail.other_authorized_usd),
                ),
            ]
        )
        st.caption(
            "The policy engine applies the monthly cap to the recorded month-to-date "
            "figure. It does not add authorizations made in this portal."
        )
        if employee.preapprovals:
            st.write("Pre-approvals")
            rows(
                [
                    {
                        "Number": a.id, "Type": a.type, "Maximum": money(a.max_usd),
                        "Approved by": a.approved_by,
                        "State": "active" if a.active else "inactive",
                    }
                    for a in employee.preapprovals
                ]
            )
    if detail.portal_duplicates:
        st.warning(
            "Other portal claims with the same employee, vendor, date and amount: "
            + ", ".join(f"{i} ({status})" for i, status in detail.portal_duplicates)
        )


# --- AI review ----------------------------------------------------------------


def _start(portal: Portal, claim_id: str, kind: RequestKind, key: str) -> None:
    if assessment_ui.confirmed(key):
        act(
            lambda: finance_service.start_ai_request(portal, token(), claim_id, kind)
        )


def _run_controls(portal: Portal, detail) -> None:
    claim_id = detail.state.claim.id
    st.subheader("Run the AI")
    st.warning(assessment_ui.COST_WARNING)
    running = ui_service.REQUESTS.running
    try:
        settings = ui_service.live_settings()
    except ConfigError as error:
        problem(
            "Live review is unavailable. Fix the settings in your environment or "
            ".env file (see .env.example).",
            str(error),
        )
        return
    st.caption(
        f"Model {settings.model} · budget USD {settings.max_budget_usd} per run "
        f"(CLI estimate) · {settings.max_turns} turns · "
        f"{settings.timeout_seconds} s"
    )
    if running is not None:
        st.info("A live request is running. One request runs at a time.")
    if detail.state.ai.decision is not None and not detail.state.ai_current:
        try:
            session = finance_service.open_chat_session(
                portal, token(), claim_id, settings
            )
        except sessions.SessionError as error:
            st.warning(
                "A reevaluation is not possible because the earlier AI session cannot "
                "be resumed. Run a new full review instead."
            )
            st.text(safe_text(f"{error.code}: {error.message}"))
        else:
            if session.claim_changed_since_decision:
                key = f"agree_reevaluation_{claim_id}"
                agreed = st.checkbox(
                    "I understand that this reevaluation consumes API credits.", key=key
                )
                st.button(
                    "Run AI Reevaluation", type="primary", key="portal_reevaluate",
                    disabled=running is not None or not agreed,
                    on_click=_start,
                    args=(portal, claim_id, RequestKind.REEVALUATION, key),
                )
    key = f"agree_review_{claim_id}"
    agreed = st.checkbox("I understand that this review consumes API credits.", key=key)
    st.button(
        "Run AI Review", key="portal_review",
        disabled=running is not None or not agreed,
        on_click=_start, args=(portal, claim_id, RequestKind.REVIEW, key),
    )
    st.caption(
        "A new recommendation replaces the current one only if the run is verified. "
        "Earlier revisions are kept. Nothing is shown to the employee."
    )


def _validation_results(record: dict) -> None:
    evaluation = record.get("evaluation") or {}
    with st.expander("Validation results: policy checks and calculation"):
        st.caption(
            "Run by the deterministic policy engine and rechecked by the save gate "
            "before publication of the recommendation."
        )
        st.write("Policy checks, in order")
        rows(
            [
                {k: str(c.get(k, "")) for k in ("step", "check", "result", "detail")}
                for c in evaluation.get("check_trace") or []
            ]
        )
        lines = evaluation.get("calculation_lines") or []
        if lines:
            st.write("Reimbursement calculation")
            rows(
                [
                    {
                        k: "—" if line.get(k) is None else str(line.get(k))
                        for k in (
                            "label", "amount", "currency", "rate", "amount_usd",
                            "limit_usd", "reimbursable_usd", "note",
                        )
                    }
                    for line in lines
                ]
            )
        missing = evaluation.get("missing_items") or []
        if missing:
            st.write("Missing information")
            st.text(assessment_ui.bullets(tuple(missing)))


def _executions(detail) -> None:
    st.subheader("AI executions of this claim")
    if not detail.executions:
        st.caption("None recorded by the portal.")
        return
    rows(
        [
            {
                "Started": e["started_at"],
                "Kind": e["kind"],
                "By": e["actor"],
                "Result": e["state"],
                "Estimated cost": "not reported"
                if e.get("cost_usd") is None
                else f"USD {e['cost_usd']:.4f}",
                "Turns": str(e.get("turns") or "—"),
                "Verification codes": ", ".join(e.get("verification_problems") or []),
            }
            for e in detail.executions
        ]
    )
    st.caption("Costs are the CLI's estimates, not invoices.")


def _ai_section(portal: Portal, detail) -> None:
    claim_id = detail.state.claim.id
    paths = portal.paths
    running = ui_service.REQUESTS.running
    history = ui_service.REQUESTS.history(paths, claim_id, *AI_KINDS)
    if running is not None and running.runtime_dir == paths.runtime_dir:
        st.caption(f"Live request for claim {running.claim_id}")
        assessment_ui.follow_running_request(running)
    elif history and history[-1].done:
        st.subheader("Last AI run in this server session")
        assessment_ui.show_result(history[-1])
    st.info(
        "**AI recommendation — not a human decision.** The employee sees nothing "
        "until you publish your own decision."
    )
    view = detail.state.ai
    if view.decision is not None and not detail.state.ai_current:
        st.warning(
            "This recommendation is outdated: the claim has newer information."
        )
    assessment_ui.show_decision(paths, view, title="Current AI recommendation")
    if view.decision is not None:
        _validation_results(view.record)
        with st.expander("What the internal flags mean"):
            flags = view.decision["flags"]
            rows(
                [
                    {
                        "Flag": flag,
                        "On this claim": "yes" if flag in flags else "no",
                        "Meaning": meaning,
                    }
                    for flag, meaning in FLAG_MEANINGS.items()
                ]
            )
    _executions(detail)
    _run_controls(portal, detail)


# --- Human decision -----------------------------------------------------------


def _decision_rows(decisions) -> None:
    for decision in reversed(decisions):
        with st.container(border=True):
            state = (
                f"Published {decision.published_at} by {decision.published_by}"
                if decision.published
                else "Not published: the employee cannot see it"
            )
            st.write(f"**Human decision: {DECISION_LABELS[decision.decision]}**")
            field_table(
                [
                    ("Publication status", state),
                    ("Reviewer", decision.reviewer),
                    ("Decided at", decision.decided_at),
                    ("Authorized amount", money(decision.authorized_amount_usd)),
                    ("Escalated to", decision.escalate_to),
                    ("AI recommendation revision", str(decision.ai_revision)),
                    (
                        "AI recommended",
                        f"{DECISION_LABELS[decision.ai_decision]} · "
                        f"{money(decision.ai_amount_usd)}",
                    ),
                    (
                        "Differs from the AI",
                        "yes" if decision.differs_from_ai else "no",
                    ),
                    ("Justification (internal)", decision.justification or "—"),
                ]
            )
            text_block("Response to the employee", decision.response)


def _publish_saved(portal: Portal, claim_id: str, decision_id: int, key: str) -> None:
    if assessment_ui.confirmed(key):
        act(
            lambda: finance_service.publish_decision(
                portal, token(), claim_id, decision_id
            ),
            "Published. The employee can now see this decision.",
        )


def _record(portal: Portal, publish: bool, key: str) -> None:
    draft = st.session_state.get("decision_preview")
    if draft is None or (publish and not assessment_ui.confirmed(key)):
        return
    if act(
        lambda: finance_service.record_decision(
            portal, token(), draft, publish=publish
        ),
        "Published. The employee can now see this decision."
        if publish
        else "Saved without publishing. The employee cannot see it.",
    ):
        st.session_state.pop("decision_preview", None)


def _discard_preview() -> None:
    st.session_state.pop("decision_preview", None)


def _preview(portal: Portal, draft) -> None:
    def check() -> None:
        finance_service.check_decision(portal, token(), draft)
        st.session_state["decision_preview"] = draft

    st.session_state.pop("decision_preview", None)
    act(check)


def _decision_form(portal: Portal, detail) -> None:
    state = detail.state
    claim_id = state.claim.id
    options = finance_service.decision_options(portal, token(), claim_id)
    if not options.allowed:
        st.warning(next(iter(options.blocked.values())))
        return
    recommended = state.ai.decision["decision"]
    st.info(
        f"AI recommendation (revision {state.ai.revision}): "
        f"{DECISION_LABELS[recommended]} · {money(state.ai.amount)}"
    )
    for decision, reason in options.blocked.items():
        st.caption(f"Not available — {DECISION_LABELS[decision]}: {reason}")
    revision = state.ai.revision
    scope = f"{claim_id}_{revision}"
    decision = st.radio(
        "Your decision", options.allowed,
        index=options.allowed.index(recommended)
        if recommended in options.allowed else None,
        format_func=lambda d: DECISION_LABELS[d]
        + (" (accept the AI recommendation)" if d == recommended else ""),
        horizontal=True, key=f"decision_{scope}",
    )
    if decision is None:
        return
    amount_text, target = "", "none"
    amount = Decimal("0.00")
    if decision == "approve":
        amount_text = st.text_input(
            f"Authorized amount in USD (at most {format_amount(options.max_amount_usd)})",
            value=format_amount(options.max_amount_usd), key=f"amount_{scope}",
        )
        try:
            amount = parse_amount_text(amount_text)
        except ValueError as error:
            st.error(f"Authorized amount: {error}.")
            return
    if decision == "escalate":
        targets = (
            [options.required_target]
            if options.required_target
            else list(finance_service.ESCALATION_TARGETS)
        )
        target = st.selectbox("Escalate to", targets, key=f"target_{scope}")
        st.caption("The portal records the escalation. It contacts nobody.")
    justification = st.text_area(
        "Justification (internal; required if you differ from the AI)",
        key=f"justification_{scope}",
    )
    texts = finance_service.proposed_responses(
        portal, token(), claim_id, decision, amount
    )
    source = st.radio(
        "Start the employee response from", list(texts), horizontal=True,
        key=f"source_{scope}_{decision}",
    )
    response = st.text_area(
        "Response to the employee (review and edit it)", value=texts[source],
        height=220, key=f"response_{scope}_{decision}_{amount}_{source}",
    )
    draft = finance_service.Draft(
        claim_id, revision, claim_digest(state.claim), decision,
        amount_text, target, justification, response,
    )
    st.button(
        "Preview decision", key="preview_decision", on_click=_preview,
        args=(portal, draft),
    )
    pending = st.session_state.get("decision_preview")
    if pending is None or pending.claim_id != claim_id:
        return
    if pending != draft:
        st.caption("You changed the form after the preview. Preview it again.")
        return
    with st.container(border=True):
        st.write("**Confirm your decision**")
        st.text(
            f"{DECISION_LABELS[decision]} · authorized {money(amount)} · escalate to "
            f"{target} · AI revision {revision}"
        )
        text_block("The employee would see exactly this response:", response)
        key = f"authorize_{claim_id}"
        authorized = st.checkbox(
            "I authorize publication of this final decision and response to the "
            "employee.",
            key=key,
        )
        first, second, third = st.columns(3)
        first.button(
            "Authorize and publish", type="primary", key="publish_decision",
            disabled=not authorized, on_click=_record, args=(portal, True, key),
        )
        second.button(
            "Save without publishing", key="save_decision_draft",
            on_click=_record, args=(portal, False, key),
        )
        third.button("Discard", key="discard_decision", on_click=_discard_preview)


def _decision_section(portal: Portal, detail) -> None:
    claim_id = detail.state.claim.id
    decisions = detail.state.decisions
    latest = decisions[-1] if decisions else None
    if latest is not None and not latest.published:
        st.warning("The latest human decision is saved but not published.")
        key = f"authorize_saved_{claim_id}"
        authorized = st.checkbox(
            "I authorize publication of the saved decision and its response.", key=key
        )
        st.button(
            "Publish saved decision", key="publish_saved", disabled=not authorized,
            on_click=_publish_saved,
            args=(portal, claim_id, latest.decision_id, key),
        )
    st.subheader("Record a human decision")
    _decision_form(portal, detail)
    st.subheader("Human decision history")
    if decisions:
        _decision_rows(decisions)
    else:
        st.caption("No human decision yet.")


# --- History and notes --------------------------------------------------------


def _add_note(portal: Portal, claim_id: str, key: str) -> None:
    visible_key, text = f"visible_{claim_id}", st.session_state.get(key, "")
    visible = st.session_state.get(visible_key, False)
    if act(
        lambda: finance_service.add_reply(
            portal, token(), claim_id, text, visible=visible
        ),
        "Reply published to the employee." if visible else "Internal note saved.",
    ):
        st.session_state[key] = ""
        st.session_state[visible_key] = False


def _history_section(portal: Portal, detail) -> None:
    state = detail.state
    claim_id = state.claim.id
    st.subheader("Comments and notes")
    comments = [e for e in state.events if e["type"] == "comment"]
    if comments:
        rows(
            [
                {
                    "Time": e["time"], "By": e["actor"],
                    "Visibility": "employee can see it"
                    if e["visibility"] == "employee" else "internal",
                    "Text": e["text"],
                }
                for e in comments
            ]
        )
    key = f"note_{claim_id}"
    st.text_area("Add a note or a reply", key=key, max_chars=2000)
    st.checkbox(
        "I authorize the employee to see this reply (otherwise it stays internal)",
        key=f"visible_{claim_id}",
    )
    st.button(
        "Save", key="add_note", on_click=_add_note, args=(portal, claim_id, key)
    )
    st.subheader("AI recommendation revisions")
    if not detail.ai_history:
        st.caption("No AI recommendation yet.")
    for revision in reversed(detail.ai_history):
        decision = revision.deliverable
        with st.expander(
            f"Revision {revision.revision} · "
            f"{DECISION_LABELS.get(decision.get('decision'), 'unknown')} · "
            f"USD {decision.get('approved_amount_usd')} · {revision.saved_at}"
        ):
            field_table(
                [
                    ("Verified", "yes" if revision.verified else "no"),
                    ("Policy references", ", ".join(decision.get("policy_refs", []))),
                    ("Flags", ", ".join(decision.get("flags", [])) or "none"),
                    ("Escalate to", str(decision.get("escalate_to"))),
                ]
            )
            text_block("AI draft reply", str(decision.get("reply_to_employee", "")))
            notes = ui_service.reviewer_notes(revision.record)
            st.text(assessment_ui.bullets(notes.warnings) or "No reviewer warnings.")
    st.subheader("Claim lifecycle events")
    rows(
        [
            {
                "Time": e["time"], "Event": e["type"], "By": e.get("actor", ""),
                "Detail": str(e.get("decision") or e.get("supplement_id") or ""),
            }
            for e in state.events
        ]
    )


# --- Chat ---------------------------------------------------------------------


def _ask(portal: Portal, claim_id: str, key: str) -> None:
    question = (st.session_state.get(key) or "").strip()
    if question:
        act(
            lambda: finance_service.start_ai_request(
                portal, token(), claim_id, RequestKind.QUESTION, question
            )
        )


def chat_page(portal: Portal) -> None:
    st.title("Finance AI Chat")
    states, _ = finance_service.queue(portal, token())
    reviewed = {s.claim.id: s for s in states if s.ai.decision is not None}
    paths = portal.paths
    running = ui_service.REQUESTS.running
    if running is not None:
        # Files change while a request runs, so no session is inspected now.
        if running.runtime_dir == paths.runtime_dir:
            assessment_ui.show_conversation(paths, running.claim_id)
            assessment_ui.follow_running_request(running)
        else:
            st.info("A live request is running.")
        return
    if not reviewed:
        st.info("Chat is available after a claim has a verified AI recommendation.")
        return
    ids = list(reviewed)
    previous = st.session_state.get("finance_selected")
    claim_id = st.selectbox(
        "Claim to discuss", ids,
        index=ids.index(previous) if previous in ids else 0,
        format_func=lambda i: safe_text(f"{i} · {reviewed[i].claim.employee}"),
    )
    st.session_state["finance_selected"] = claim_id
    state = reviewed[claim_id]
    st.warning(f"{assessment_ui.COST_WARNING} Each message is one live request.")
    st.write(
        f"AI recommendation: **{DECISION_LABELS[state.ai.outcome]}** · "
        f"{money(state.ai.amount)} · revision {state.ai.revision} · claim status "
        f"{badge(state.status)}"
    )
    if st.toggle("Show the full AI recommendation", key=f"inspect_{claim_id}"):
        assessment_ui.show_decision(paths, state.ai, title="AI recommendation")
    try:
        settings = ui_service.live_settings()
        finance_service.open_chat_session(portal, token(), claim_id, settings)
    except ConfigError as error:
        assessment_ui.show_conversation(paths, claim_id)
        problem("Chat is unavailable: the configuration is not usable.", str(error))
        return
    except sessions.SessionError as error:
        assessment_ui.show_conversation(paths, claim_id)
        problem(
            "The earlier conversation cannot be resumed. Nothing was sent.",
            f"{error.code}: {error.message}",
            "Run a new AI review of this claim in the Review Queue.",
        )
        return
    except REFUSALS as error:
        flash("error", str(error))
        return
    assessment_ui.show_conversation(paths, claim_id)
    st.caption(
        "Questions change nothing. Employees add information in their own portal; "
        "reevaluate it from the Review Queue."
    )
    key = f"finance_question_{claim_id}"
    st.chat_input(
        "Ask about this claim, the policy or the calculation (consumes API credits)",
        key=key, max_chars=MAX_QUESTION_LENGTH, on_submit=_ask,
        args=(portal, claim_id, key),
    )
