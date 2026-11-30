# Expense Claim Reviewer

## 1. Project overview

Reviewing expense claims by hand is slow and inconsistent. In this application, a Claude agent (Claude Agent SDK) reads a claim, looks up the policy and company records through tools, and saves a **recommendation** with a draft reply. The decision is `approve`, `reject`, `needs_info` or `escalate`. Python code does the arithmetic and policy checks.

**AI recommends; people decide.** The application never pays a claim or contacts anyone.

## 2. Prerequisites and installation

You need Windows PowerShell, Git, Python 3.10 or later (tested with 3.10.11) and a [Claude API key](https://platform.claude.com/).

```powershell
git clone https://github.com/mocampo20/expense-claim-reviewer.git
cd expense-claim-reviewer
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
```

If activation is blocked, skip it. The commands below call the virtual environment's Python directly (for installation: `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`).

Set all five values in `.env`. There are no defaults. These are example settings:

```ini
ANTHROPIC_API_KEY=your-api-key
REVIEW_MODEL=claude-sonnet-5-5
REVIEW_MAX_TURNS=20
REVIEW_MAX_BUDGET_USD=0.50
REVIEW_TIMEOUT_SECONDS=300
```

- Use an API key; a Claude login token is refused. Never commit `.env` (git ignores it).
- AI reviews and chats **use paid API credits** and send claim data to the Claude API. The budget limits each request, based on an estimated cost.
- If startup asks you to unset variables such as `ANTHROPIC_BASE_URL` or `CLAUDE_CODE_OAUTH_TOKEN`, remove them from that terminal.

## 3. Running the application

Run all commands from the project folder. Each web command opens <http://127.0.0.1:8501>. Run one at a time, or use the URL Streamlit prints.

| Entry point | Purpose | Data folder |
| --- | --- | --- |
| `app.py` | Original assessment UI, no sign-in | `ui_runtime/` |
| `portal.py` | Enterprise enhancement with roles | `portal_demo_runtime/` (demo mode) |
| CLI | Original assessment, terminal | `inbox/`, `outbox/`, `sessions/`, `logs/` |

```powershell
# Original assessment application
.\.venv\Scripts\python.exe -m streamlit run app.py

# Enterprise portal, demo mode
.\.venv\Scripts\python.exe -m streamlit run portal.py -- --demo
```

**Why `--demo`?** It creates the local demo accounts below, in a separate folder, and only on a local address. Without it, the portal uses `portal_runtime/` and creates no accounts. The space around the first `--` is required.

**CLI** (`review` and `chat` are paid; add `--check` to either for an offline check, which for `chat` needs a previously reviewed claim):

```powershell
.\.venv\Scripts\python.exe -m expense_reviewer import data\claims.json
.\.venv\Scripts\python.exe -m expense_reviewer list
.\.venv\Scripts\python.exe -m expense_reviewer review CLM-3001
.\.venv\Scripts\python.exe -m expense_reviewer chat CLM-3001
```

Use `submit` to enter a claim interactively. In `chat`, ask a question or use `/add <text>`, `/reevaluate`, `/status`, `/help` or `/exit`. Running `chat` again after a restart resumes the claim's session.

## 4. Demo credentials

> **Local demonstration only.** These passwords are public. Never use them in production.

| Role | How to sign in | Password |
| --- | --- | --- |
| Administrator | Username `admin` | `admin` |
| Finance Reviewer | Username `finance` | `finance` |
| Any sample employee | Choose a name under **Employee**; leave **Username** empty | `employee` |

Sample employees (8, from `data/employees.json`): Asha Verma, Chloe Dubois, Daniel Okafor, Lucas Meyer, Mei Tan, Omar Haddad, Ravi Iyer and Sara Lindqvist. Username `employee` also signs in as Daniel Okafor. If you change an account's password or role, these instructions may no longer apply to it.

## 5. Quick start (portal)

Configure `.env`, then start the portal in demo mode. Step 2 makes a paid request.

**1. Employee: submit.** Choose **Daniel Okafor**, open **New Claim**, enter these values and click **Submit claim**:

| Field | Value |
| --- | --- |
| Expense date | A recent date, such as yesterday |
| Category | Business meals |
| Amount / Currency | `198.00` / `USD` |
| Vendor / Receipt | `Bistro 44` / attached |
| Description | `Lunch with two people from Acme Corp (Jim Rowe and Lena Park) to talk through their renewal. Receipt attached. No alcohol.` |

Note the claim ID, then **Sign out**.

**2. Finance: review.** Sign in as `finance`. In **Review Queue**, select the claim under **Open a claim**. Choose the **AI review** section, tick the API credits box and click **Run AI Review**.

**3. Inspect.** The expected recommendation is **approve, USD 198.00**: three people are within the USD 75 per-person meal limit and Daniel's monthly cap. Model output can vary, so check the amount, policy references, flags and validation results. The employee cannot see the recommendation.

**4. Authorize.** Choose **Human decision**. Select your decision and review the employee response. A justification is required if you disagree with the AI. Click **Preview decision**, tick the authorization box, click **Authorize and publish**, then sign out.

**5. Employee: result.** Sign in as Daniel again and open **My Claims**. You should see your published decision, authorized amount and response. Nothing has been paid.

## 6. Assessment requirements

| Requirement | How it is addressed |
| --- | --- |
| **R1: Intake and files** | UI or CLI intake; one JSON file per claim in `inbox/` under the data folder, with a unique ID. |
| **R2: Agent loop** | The model chooses the tool calls. It saves the seven required fields (plus a reason for escalations) to `outbox/`. Tool calls are shown and logged. |
| **R3: Sessions** | Follow-up chat resumes the claim's SDK session, including after a restart. |
| **R4: Tools and MCP** | External stdio server `inbox` (`read_claim`). In-process server `review`: `search_policy`, `read_policy_article`, `get_employee_record`, `find_related_claims`, `convert_to_usd`, `evaluate_claim`, `save_decision`, `get_saved_decision`. |
| **R5: Guardrails** | Tool allow-list with built-in tools disabled; pre- and post-tool hooks and audit logs; turn, budget and time limits; claim text treated as data. |
| **R6: Policy compliance** | A deterministic engine applies the check order and calculations; validators screen replies for hard stops; a save gate rechecks decisions and verifies the run before publishing. |

## 7. Enterprise enhancement: security and workflow layer

The portal is **optional** and goes beyond the assessment requirements. It adds accountability: who can see what, who decided, and what the employee was told.

| Role | Can do |
| --- | --- |
| **Employee** | Submit and view their own claims, add information or comments, use Employee AI Chat |
| **Finance Reviewer** | See all claims, run AI reviews, use Finance AI Chat, record and publish decisions |
| **Administrator** | Manage employees, accounts and pre-approvals; view audit activity and AI cost monitoring |

- **Access control:** hashed passwords, expiring sessions and permission checks in backend services. Administrators have no Finance permissions.
- **Human authorization:** employees see only published decisions and replies, not AI recommendations or internal notes.
- **Separate chats:** Employee AI Chat has restricted tools limited to the user's own data. It cannot make decisions.
- **New information:** employees confirm supplemental statements; Finance can then request a reevaluation. Statements remain unverified and cannot replace a receipt.
- **Traceability:** the portal records account, claim and decision events. Costs shown are estimates, not invoices.

## 8. Architecture and design decisions

```text
CLI / app.py ───────────────┐
portal.py ─ auth and roles ─┤
                            ▼
                Claude Agent SDK loop  ◄── allow-list, hooks, limits
                  │              │
        inbox MCP (stdio)   review MCP (in-process)
                  │              │── policy, records, policy engine
             claim files         └── save_decision (staged)
                                          ▼
                       run verification + save gate ──► outbox (recommendation)
                                          ▼ portal only
                       Finance authorization ──► published decision
```

The model interprets the claim text; code calculates the result. The model also drafts the reply. Data is stored in local files, not a database.

**Design decisions**

- Money is calculated with decimals in code, not by the model.
- A proposed decision is published to the outbox only after the run is verified. A failed run leaves the earlier decision unchanged.
- Follow-up questions cannot change a decision. New information must be recorded and then reevaluated.
- The portal reuses the review engine. Admin changes are stored separately; files in `data/` are not edited.

**Policy interpretations.** These are project choices, **not explicit policy requirements**:

| Code | Interpretation |
| --- | --- |
| C11 | An expense with no specific category rule needs a stated work purpose; otherwise `needs_info`. No invented spending limit applies, and a reviewer is warned. |
| C12 | Client entertainment needs a stated work purpose at any amount. EX-201 requires pre-approval over USD 200 but does not ask for a purpose. |
| C25 | The purpose must be quoted word for word from the description or supplemental information (at least two words). Code cannot tell whether it is true or a genuine work reason, so a person must judge it. |

In C11 and C12, `needs_info` cites EX-200 because it defines that outcome, not because it requires a purpose. Earlier policy checks still take priority.

## 9. Testing and assessment deliverables

The tests run offline using fake model responses, with no paid requests. They take several minutes and do not measure live model accuracy.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

Latest local run (2026-11-30, Windows, Python 3.10.11): 816 tests, **one failure** and one skipped test. `test_no_sample_data_is_written_into_application_code` fails because demo setup names a sample employee, Daniel Okafor.

| Deliverable | Location |
| --- | --- |
| Results for the ten sample claims | [`results/`](results/), `CLM-3001.json` to `CLM-3010.json` (all ten included; see below) |
| Session evidence (review, follow-ups across a restart) | **Not yet included** (there is no `evidence/` folder) |
| Single-claim tool-call trace | **Not yet included.** Local runs write logs to `logs/audit/` under the data folder (git ignores the default folders). |
| Reflection | [`reflection.md`](reflection.md) |

The saved results predate later changes to the agent, prompts, policy engine and reply validators, and have not been regenerated. Their decisions, amounts, escalation targets, flags and policy references match the current tests' expected outcomes. This comparison does not rerun the model or revalidate the replies.

## 10. Known limitations

- **AI interpretation:** the model can misread or misclassify a claim, especially an ambiguous one. Correct calculations cannot fix wrong input facts. Some non-work expenses could still be recommended for approval.
- **Unverified claims:** receipts are not uploaded or checked. Work purposes and supplemental statements may be false.
- **Reply and chat checks:** they match wording and cannot guarantee that every statement is correct.
- **Human review is required** before acting on any recommendation.
- **Local demo only:** public passwords and local authentication are not production security. `app.py` and the CLI have no sign-in.
- **Local storage:** designed for a single local server. Restarting it signs portal users out. AI reviews and Finance or `app.py` chats run one at a time.
- **Monthly cap:** checks use the recorded month-to-date amount; portal approvals do not update it.
