# Expense Claim Reviewer: Architecture

Status: design document. Increments 1 to 6 (intake, policy engine, save gate,
both MCP servers, SDK options, hooks, audit, run verification, the review loop
and verified publication) are implemented; see `implementation_notes.md`. The rest
is proposed. Increment 6 was validated **offline only**. One live attempt since
then stopped at `init`, with no tool call and no reported API use (section 12), so
nothing here proves how a model behaves, or the CLI beyond that point.

Baseline: Windows, Python 3.10.11, `claude-agent-sdk` 0.2.189 (bundled Claude
Code CLI 2.1.332), `mcp` 2.3.0 (installed as an SDK dependency).

Labels used throughout:

| Label | Meaning |
| --- | --- |
| **[Policy]** | Stated explicitly in `data/expense_policy.md` or `data/kb/`. |
| **[Interpretation]** | Our reading where the policy is silent, ambiguous or contradictory. Not a policy requirement. |
| **[Confirmed]** | Verified in the installed SDK/MCP source or by a local probe with no API call. |
| **[Verify]** | Assumption to test during implementation. |

---

## 1. Summary

A command-line Python application saves each claim as a JSON file. A Claude
agent reviews it by calling tools, then saves a recommended decision. The core
principle is a division of labour:

| Owner | Responsibility |
| --- | --- |
| **Model** | Chooses tools, finds the relevant articles, turns the free-text story into structured facts ("this item is a gym membership", "four named attendees", "wine is $96.00 of this bill"), drafts the reply, answers follow-ups. |
| **Code** | Reads records, matches duplicates, computes dates and money, runs the ordered checks, decides which outcome those checks produce, and refuses to save anything else. |

The model never performs arithmetic that matters and never supplies a fact that
the records already hold. Code does not interpret free text, beyond the narrow
pattern checks in section 7 and reading a pre-approval number (B6).

```mermaid
flowchart LR
  U[User] --> CLI[CLI]
  CLI -->|save claim| IN[(inbox/)]
  CLI --> ORCH[Orchestrator<br/>ClaudeSDKClient]
  ORCH <--> M[Claude model]
  ORCH --> HK[Hooks:<br/>guard + audit]
  HK --> LOG[(logs/audit)]
  M -->|stdio MCP| EXT[inbox server<br/>separate process]
  EXT --> IN
  M -->|in-process MCP| REV[review server]
  REV --> KB[(data/ policy + records)]
  REV --> ENG[Policy engine<br/>Decimal]
  REV --> VAL[Decision + reply<br/>validators]
  VAL -->|only if valid| OUT[(outbox/)]
  ORCH <--> SES[(sessions/)]
```

Data flow of one review:

1. `submit` or `import` validates the claim, including that its employee is in the
   directory (section 4.1), and writes `inbox/<id>.json`.
2. The orchestrator writes the session record, then starts the agent with the id.
3. The model calls `read_claim`, policy searches/reads, `get_employee_record` and
   `find_related_claims` in any order. Hooks audit each call.
4. The model calls `evaluate_claim` with its extracted facts. Code validates them,
   applies the ordered checks and returns an evaluation.
5. The model drafts the reply and calls `save_decision`. Code recomputes and
   validates, then **holds the decision in memory**, or returns an error the model
   can correct. Nothing is written to `outbox/`.
6. After the client disconnects, the host verifies the whole run. Only then does
   the gate repeat its checks and write `outbox/<id>.json` plus a separate
   internal record (section 4.3).
7. The CLI displays the **published file**, not the model's description of it.

The assistant **only recommends**. No tool can pay, email, message or contact
anyone, so those actions are impossible rather than merely discouraged.

## 2. Requirements traceability

| Requirement | Components | Observable evidence |
| --- | --- | --- |
| **R1 Intake** | `cli.py`, `models.py`, `storage.py` | One file per claim in `inbox/<claim_id>.json`, present after a restart. |
| **R2 Agent loop** | `agent.py`, both MCP servers, `engine.py` | Live tool trace on screen, `logs/audit/<claim_id>.jsonl`, `outbox/<claim_id>.json` with the seven policy fields. |
| **R3 Sessions** | `sessions.py`, `agent.py`, `chat_cli.py` | SDK resume after a full restart (section 8); decision revisions are kept. Implemented offline; **not yet shown with a live run**. |
| **R4 Tools and MCP** | `review_server.py` (in-process), `inbox_server.py` (stdio) | Both server types are used in every review. |
| **R5 Guardrails** | `hooks.py`, `agent.py` options, execution ledger | Exact allow-list, guard and audit hooks, turn/spend/time limits, hostile-text tests. |
| **R6 Policy compliance** | `engine.py`, `validators.py` | Ordered check trace; save gate refuses non-matching decisions and hard-stop violations. |

## 3. Proposed project structure

```text
expense-claim-reviewer/
  data/                       # original inputs, read-only
  expense_reviewer/
    __main__.py               # python -m expense_reviewer
    cli.py                    # commands, prompts, rendering
    config.py                 # paths, limits, model, minimal .env loader
    models.py                 # schemas: Claim, Facts, Evaluation, Decision
    storage.py                # inbox/outbox/session files, atomic writes
    records.py                # employees, past claims, FX (read-only)
    policy_index.py           # article loading and keyword search
    money.py                  # Decimal parsing, conversion, rounding
    engine.py                 # ordered checks and amounts (pure functions)
    validators.py             # gate checks, reply and hard-stop rules (pure)
    save_gate.py              # reload, re-evaluate, check, persist
    review_server.py          # in-process MCP server
    inbox_server.py           # external stdio MCP server (own process)
    review_context.py         # host-owned binding, execution ledger, limits
    tool_errors.py            # error envelope shared by both servers
    hooks.py                  # PreToolUse guard, result hooks, evidence adapter
    audit.py                  # sanitized JSONL audit log
    sdk_evidence.py           # init check and cross-check of a finished run
    sessions.py               # session records, resume preconditions, adoption
    agent.py                  # SDK options, the review loop and follow-up turns
    trace.py                  # sanitized live tool trace
    review_cli.py             # the review command and --check
    chat_cli.py               # the chat command; records confirmed information
    terminal.py               # printing untrusted text
    prompts.py                # short system prompt
  tests/                      # standard-library unittest
  inbox/  outbox/             # runtime data, must be git-ignored
  sessions/  logs/            # runtime data, git-ignored
  results/  evidence/         # deliverables, sanitized then copied
  docs/
```

Dependency direction: `cli -> agent -> servers/hooks -> engine/validators ->
records/money/models`. `engine.py`, `money.py` and `validators.py` import
neither the SDK nor MCP, so most tests need no model.

Dependencies: no new packages. `mcp` and `pydantic` are already installed
transitively but will be imported directly, so they should be pinned in
`requirements.txt` when first used. Tests use `unittest`; `.env` is parsed by a
few lines in `config.py`.

## 4. Components

### 4.1 CLI and claim intake

| Command | Purpose |
| --- | --- |
| `submit` | Prompts for the claim fields, validates, saves, then offers to review. |
| `import <file.json>` | Loads a claim or list of claims (samples and unseen claims), preserving `id` and `submitted_at`. |
| `list` | Claim ids with review status. |
| `review <claim_id>` | **Live.** Runs the agent and shows the tool trace, published decision, draft reply and usage. |
| `review <claim_id> --check` | Offline configuration check. Creates no client and cannot make a request. |
| `chat <claim_id>` | **Live.** Follow-up questions, `/add`, `/reevaluate`, `/status`, `/exit`. |
| `chat <claim_id> --check` | Offline: whether the local preconditions of a resume are met. |
| `show <claim_id>` / `trace <claim_id>` | Saved decision / tool-call log. |

`review` validates the claim id, settings, inherited variables, the stored claim,
the saved decision's consistency, the reference files and the SDK options before
anything is started. `--check` stops there (it may create the empty
`sessions/workspace/` and `sessions/claude/` folders). It does not test the key,
the model id or the CLI.

| Exit | Meaning |
| --- | --- |
| 0 | A verified decision was published, or `--check` passed. |
| 1 | Unexpected failure. 2 is wrong usage. |
| 3 | Configuration missing or unsafe, or reference data unusable. |
| 4 | Claim invalid, missing or unreadable, or the saved decision is inconsistent. |
| 5 | The run ended without an accepted decision. |
| 6 | The run could not be verified. |
| 7 | Turn or budget limit. |
| 8 | Wall-clock limit. |
| 9 | SDK, CLI or API failure. |
| 10 | Verified, but the decision could not be published. |
| 11 | `chat`: the answer was missing or broke a hard stop. |
| 12 | No session may be resumed, or it could not be saved. |
| 130 | Cancelled. |

Intake rules:

- Ids are generated by code as `CLM-<UTC date>-<random hex>`. Accepted ids match
  `^CLM-[A-Z0-9-]{4,40}$`, which also prevents path traversal.
- `submitted_at` is set from the clock in `submit`. Only `import` preserves a
  supplied value; otherwise a claimant could back-date a late claim. Consequence:
  `submit` with a 2026-02 expense date entered today is correctly a late claim.
  Use `import` for the historical samples.
- Amount must be a finite positive Decimal with at most two decimals. Dates are
  ISO. `receipt` is `attached` or `missing`. Description length is capped.
- **Employee referential integrity** **[Interpretation]**. The employee must exist
  in `data/employees.json`; this applies to `submit` and `import`:
  - Names match after trimming, case folding and collapsing inner whitespace (B3).
    There is no partial or fuzzy matching.
  - The claim stores the directory's spelling, the only value intake changes in an
    imported claim.
  - The check runs before an id is generated or anything is saved. `submit` asks
    for the name again until it matches or the user cancels. `import` reports each
    rejected claim, saves nothing for it, continues with the rest and exits with 1.
  - Messages do not repeat the rejected name or list directory entries.
  - Intake fails closed: if the directory is missing, unreadable or has two names
    that match each other, nothing is accepted.
  - The check belongs to intake, not to the `Claim` schema or storage. Stored
    claims stay readable, and none is rewritten or deleted. One that predates the
    rule, or whose employee later leaves the directory, is still possible, so the
    review keeps handling unknown employees (B1).
- Unsupported currencies and blank descriptions produce a warning but are
  accepted: the review must handle them. Structurally invalid claims are refused.
- Re-importing identical content (compared with the canonical name) is a no-op;
  the same id with different content is refused.

### 4.2 Schemas

Pydantic models with `extra="forbid"` for our own inputs. Money is `Decimal`
everywhere; JSON is read with `parse_float=Decimal`.

**Claim**: `id, employee, submitted_at, expense_date, category, vendor, amount,
currency, receipt, pre_approval, description`. These match `data/claims.json`.

**Facts** (the only thing the model asserts; input to `evaluate_claim`):

```text
Facts
  items[]: kind, description, amount (decimal string, claim currency),
           quote (verbatim text supporting the classification), details,
           business_purpose_quote (optional; see C25)
  injection_quote: string | null
  tripwire_notes[]: { term, quote, explanation }

kind: business_meal | alcohol | client_entertainment | flight | hotel |
      per_diem | ground_transport | airport_parking | equipment | software |
      other | gym_wellness | groceries_household | fine_penalty |
      gift_card_cash | personal_travel | family_entertainment
```

`details` by kind:

| Kind | Details |
| --- | --- |
| `business_meal` | `meal_date`, `people_count`, `attendees[]`, `guest_organisation`, `business_purpose`, `alcohol` (`none`, `itemised`, `not_itemised`) |
| `hotel` | `city`, `nights[]` as `{date, rate}` |
| `per_diem` | `start`, `end`, `days`, `overnight` |
| `flight` | `cabin`, `duration_hours` |
| `airport_parking` | `days` |
| others | none |

Any detail the claim does not give is `null`; the model must not guess. An item
`amount` may be `null` only when the claim does not itemise it: a prohibited item
still settles step 1, and otherwise the missing breakdown is `needs_info` at step 5.
`people_count` includes the employee; `attendees` names only the other people.
`duration_hours` is a decimal string, and `alcohol` may also be `null` (the claim
says nothing about it).

**Evaluation** (engine output): `evaluation_id, claim_digest, settled_by,
decision, approved_amount_usd, claimed_amount_usd, reimbursable_amount_usd,
escalate_to, escalation_reason, flags, policy_refs, missing_items[],
calculation_lines[], check_trace[], reply_requirements[], review_warnings[]`.
The two extra amounts are `null` unless an executed check computed them. The
schema itself refuses an approval above the claimed amount.

**Decision deliverable** (`outbox/<claim_id>.json`, also the format of
`results/`). For every decision except `escalate` it has exactly seven keys:

```json
{
  "claim_id": "CLM-...",
  "decision": "approve",
  "approved_amount_usd": 0.00,
  "policy_refs": ["EX-201"],
  "flags": [],
  "reply_to_employee": "...",
  "escalate_to": "none"
}
```

**Escalation reason.** **[Policy]** Field 7 is `escalate_to` "with a one-line reason
whenever it is not `none`", but its allowed values are fixed and no key is named
for the reason. **[Interpretation]** An escalation adds one companion key,
`escalation_reason` (one non-empty line), immediately after `escalate_to`. It is
part of field 7, not an eighth policy field. Other decisions must not contain it.
This is a **deliberate, disclosed addition** to the key set, to be repeated in the
README. Rejected alternatives: `"manager: reason"` (breaks the fixed values), an
object in `escalate_to` (changes its type), and storing the reason only
internally (omits required output). A strict seven-key reader may need to ignore
this one key.

**Internal review record** (`sessions/reviews/<claim_id>/r<N>.json`): a revision's
deliverable and SHA-256, full evaluation, facts, supplements present, warnings,
session id, model, timestamps and cost. It is never included in the deliverable or
reply. Amounts become JSON numbers only when the deliverable is written, from a
Decimal already quantized to cents.

### 4.3 File persistence

- Writes go to a temporary file in the same directory, then `os.replace`. New
  claims use exclusive creation.
- The repository is inside OneDrive, which can briefly lock files: retry
  `PermissionError` a bounded number of times, then fail clearly.
- Original claim files are never modified after intake. Confirmed follow-up
  information is kept in `inbox/amendments/<claim_id>.json` (section 5.10),
  replaced atomically with one more entry each time.
- **Staged publication.** `SaveGate.check` validates a proposal and writes
  nothing; the result lives only in the `ReviewContext`. `SaveGate.publish`
  needs a `RunVerification` (from `RunReport.verification`, which refuses unless
  the run verified and holds a proposal) for the same session. It repeats every
  check against the files as they are then, requires byte-identical deliverable
  text and the revision captured at the start, and only then writes. A run that
  ends any other way leaves `outbox/` and the review records untouched.
- Publication writes the internal record first and then replaces the deliverable.
  **Replacing the deliverable is the single commit point.** If the replacement did
  not happen (an error or Ctrl+C), the new record is removed; if it did, the
  record is kept. During the write the CLI ignores Ctrl+C.
- The record holds a `verification` stamp: status, session id, model, result
  subtype, turns and reported cost. `list` says "reviewed" only if the
  deliverable matches the latest record's hash **and** that record is stamped;
  otherwise "unverified decision", "decision inconsistent" or "decision
  unreadable". `get_saved_decision` refuses an unstamped decision. A later
  verified review may replace one as the next revision.
- **Crash limitation.** A process killed (or a machine losing power) between the
  two writes leaves a record without its deliverable. The earlier deliverable is
  intact, the claim shows "decision inconsistent" and further reviews are refused.
  There is no repair command. Manual recovery: check that `outbox/<id>.json`
  matches `deliverable_sha256` in the previous record (or does not exist, if the
  leftover is `r1.json`), then delete only the newest `r<N>.json`. Otherwise stop
  and investigate. Directories are not flushed to disk, and OneDrive
  synchronization is outside these guarantees. A pending decision is lost if the
  process dies; the claim must be reviewed again. The stamp is not signed.
  Earlier revisions remain in `sessions/reviews/`. Records are created
  exclusively, so two writers cannot both create one revision. A record made
  with supplements holds a copy of them.
- `data/` is opened read-only. All paths are resolved and must stay inside their
  expected directory.
- One application process per claim is supported; save checks the expected
  revision to prevent a lost update.

### 4.4 Deterministic rules and money

`engine.evaluate(claim, facts, records) -> Evaluation` is pure. The claim object
carries any supplements (section 5.10); the claim digest covers them. It first validates the facts
against the claim (section 7, layer 4) and raises `FactsError` if they conflict.

- Conversion: `amount * Decimal(rate)`, rounded to cents with `ROUND_HALF_UP`.
  FX metadata keys such as `_about` are not currencies.
- Each line item (each night, for hotels) is converted and rounded, then
  capped. The final total is clamped to the converted claim total, so rounding
  can never recommend more than was claimed. **[Policy hard stop]**
- Calculation lines record input, rate, cap and result so follow-ups can explain
  an amount without recalculating.
- Boundaries:

| Rule **[Policy]** | Inclusive behaviour |
| --- | --- |
| Filing deadline | 60 days is on time; 61 is late. |
| Receipt, general rule (EX-204) | 24.99 exempt; 25.00 required. Category-specific requirements apply at any amount (C4). |
| Equipment | 149.99 no pre-approval; 150.00 to 1,000.00 pre-approval; 1,000.01 reject. |
| Entertainment | 200.00 no pre-approval; 200.01 pre-approval. |
| Split | Total must be over 150.00. |
| Business class | Exactly 6.0 hours qualifies. |
| Monthly cap | Exactly at the cap is allowed; one cent above escalates. |
| Per-unit caps | 75/person, 220 or 320/night, 60/day, 25/day: the limit itself is allowed. |

### 4.5 Agent orchestration

One `ClaudeSDKClient` conversation per claim. The initial prompt contains **only
the claim id and the task**, not claim text or policy text.

`ClaudeAgentOptions` (built and re-checked by `agent.build_options` and
`validate_options`):

| Option | Value | Why |
| --- | --- | --- |
| `tools` | `[]` | Removes all built-in tools (shell, files, web). **[Confirmed]** maps to `--tools ""`. |
| `allowed_tools` | Exact `mcp__inbox__...` / `mcp__review__...` names | Auto-allow only ours. |
| `disallowed_tools` | Bash, Read, Write, Edit, WebFetch, etc. | Defence in depth. |
| `permission_mode` | `"dontAsk"` | Denies anything not pre-approved. |
| `mcp_servers` + `strict_mcp_config` | Two servers, `True` | Ignores any other MCP configuration. |
| `setting_sources` | `[]` | No user/project settings, hooks or CLAUDE.md. |
| `skills`, `plugins`, `agents` | Empty | No extra capabilities. These do **not** cover plugins built into the CLI. |
| `settings` | Exactly `CLI_SETTINGS`: `enabledPlugins` with `false` for 13 built-in plugin ids, nothing else | The CLI turns some built-ins on by default, whatever the two rows above say. **[Read statically in CLI 2.1.332]**, **[Verify]** (V22). `--setting-sources=` does not exclude `--settings`. |
| `verbatim_prompts` | `True` | Stops `@path` expansion and slash commands in follow-up text, which could otherwise read a local file. |
| `hooks` | Section 7 | Guard and audit. |
| `max_turns` / `max_budget_usd` | From configuration; **final values pending** | Bounded loop. Startup fails if unset or not positive. |
| `stderr` | A callback that discards | Otherwise CLI diagnostics reach the console unsanitized. **[Confirmed in SDK source]** |
| `cwd` | Fixed empty `sessions/workspace/` | Stable for resume and contains nothing to read. |
| `env` | The API key, `CLAUDE_CONFIG_DIR=<project>/sessions/claude` and the switches below | Explicit authentication; app-owned transcripts. |
| `cli_path` | The CLI bundled with the SDK | No fallback to another Claude Code installation. |
| `session_id` | The `ReviewContext` UUID, new for every query | Lets hooks and messages be matched to it. |
| `resume`, `fork_session` | Review: `None`, `False`. Follow-up: the verified session, `True` | Section 8. `continue_conversation`, `resume_session_at` and a `session_store` are refused. |
| `system_prompt` | One fixed text for reviews, one for follow-ups | Nothing is taken from the old session. |
| `model` | From configuration; **final selection pending** (V10); no fallback model | No hard-coded default. Candidates are compared against the test oracle for accuracy and cost. |

CLI switches: `CLAUDE_CODE_MCP_ALLOWLIST_ENV=1`,
`CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`,
`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`,
`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`,
`CLAUDE_CODE_MAX_RETRIES=0`, `CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK=1`,
`ENABLE_CLAUDEAI_MCP_SERVERS=false` and `ENABLE_TOOL_SEARCH=false`. The names
occur in the bundled binary; their effect is **[Verify]** (V13).

Configuration names: `ANTHROPIC_API_KEY`, `REVIEW_MODEL`, `REVIEW_MAX_TURNS` (1 to
100), `REVIEW_MAX_BUDGET_USD` (above 0, at most 50) and
`REVIEW_TIMEOUT_SECONDS` (whole seconds, 1 to 3600), all required, from the
environment or else `.env`. The upper bounds are technical, not policy.
A cumulative ceiling per claim (`REVIEW_CLAIM_BUDGET_USD`) is not implemented. The model
used by the coding assistant to build this project is independent of the runtime
agent model and implies nothing about its selection.

The SDK merges `env` over the whole parent environment and cannot remove a
variable. Startup therefore **refuses** inherited variables that select another
credential, provider, endpoint or shell wrapper (`config.CONFLICTING_VARIABLES`),
and a key that is a Claude login token.

**The loop** (`agent.run_review`): one `ClaudeSDKClient`, one connection, one
query, one `ReviewContext`. The model chooses every tool; the host passes each
message to `RunMonitor.observe`, prints a sanitized trace line and stops at the
first problem. After disconnecting it calls `verify` once, classifies the ending
and publishes only a verified, successful run with a proposal. The application
never retries. The two retry switches ask the CLI not to retry either **[Verify]**
(V19), so a temporary API error fails the run.

| Limit | Enforced by | Host's part |
| --- | --- | --- |
| Turns | CLI (`max_turns`) | Reports `error_max_turns` as a limit. It does **not** count turns itself. |
| Budget | CLI estimate (`max_budget_usd`) | Also fails a run whose reported cost exceeds the limit or is unknown. |
| Evaluations, rejected saves, accepted saves, input size | Host | 4, 5, 1 and 100,000 characters. |
| Wall clock | Host | An anyio cancel scope over connect, query and messages. |

On a timeout, cancellation or detected problem the host makes the guard deny every
further call, asks the CLI to interrupt, waits at most 5 seconds for a result (so
that usage can be reported), then disconnects. Nothing is published, even if a
success result arrives while winding down. Disconnecting is shielded and can take
about 20 seconds more with the real transport. Missing usage is shown as "not
reported", never estimated. A cumulative cost ceiling per claim is not
implemented; the session record only adds up reported costs.
`sdk_evidence.check_init` compares the `init` message
with the configuration; **any difference stops the run**.

A run succeeds only if its decision was published. Limits, API errors and
refusals are reported as "not reviewed"; code never invents a fallback decision.

Keep the system prompt short. It is passed on the process command line
**[Confirmed]**, which has a length limit on Windows, and R2 forbids pasting the
policy anyway.

### 4.6 Servers and other components

In-process server `review`: `create_sdk_mcp_server`, built per session with a
closure over the bound claim id (section 5). External server `inbox`: an
`mcp.server.MCPServer` process started over stdio (section 5). Sessions: section
8. Hooks: section 7. Tests: section 11.

## 5. Agent tools

Common error contract: never raise to the model. Return `is_error` with

```json
{"ok": false, "error": {"code": "CLAIM_NOT_FOUND", "message": "...", "hint": "..."}}
```

Messages must not include stack traces, file paths, secrets or another
employee's data. All tools require `claim_id` where shown and reject an id that
is not the session's claim (`CLAIM_NOT_AUTHORIZED`, with the same answer whether
or not that claim exists). Successful results are `{"ok": true, ...}` as JSON
text; money is a decimal string. Every `review` claim tool also refuses with
`CLAIM_CHANGED` if the stored claim's employee is no longer the bound one.

**One exception to the contract.** The SDK validates `review` arguments against
the input schema before the handler runs. Such a rejection is an error result with
the SDK's own text (`Input validation error: ...`), not this envelope; nothing is
recorded or counted for it. **[Confirmed by probe]**

| # | Tool | Server |
| --- | --- | --- |
| 1 | `read_claim` | `inbox` (external stdio) |
| 2 | `search_policy` | `review` (in-process) |
| 3 | `read_policy_article` | `review` |
| 4 | `get_employee_record` | `review` |
| 5 | `find_related_claims` | `review` |
| 6 | `convert_to_usd` | `review` |
| 7 | `evaluate_claim` | `review` |
| 8 | `save_decision` | `review` |
| 9 | `get_saved_decision` | `review` |

Follow-ups add no tool: the same nine are allow-listed in every query.

### 5.1 `read_claim` (external stdio)

- **Responsibility:** Read one claim and its amendments from the inbox.
- **Input:** `claim_id: string`.
- **Output:** `{claim, amendments[], claim_digest, notice}`. The free text sits
  under `untrusted_description`; `notice` says it is data. `claim_digest` is the
  SHA-256 of the canonical claim plus amendments (of the claim alone when there
  are none). Each amendment is labelled `source: chat_user`, `verified: false`.
  It detects stale data; it is
  **not** proof of execution (section 6.1).
- **Errors:** `INVALID_CLAIM_ID`, `CLAIM_NOT_FOUND`, `CLAIM_CORRUPT`.

It has no list, write or arbitrary-path capability.

### 5.2 `search_policy`

- **Responsibility:** Rank articles by keyword overlap with title, tags, headings
  and body. Seven short files need no vector database.
- **Input:** `query: string` (1 to 200 characters).
- **Output:** up to 4 `{article_id, title, tags, snippet}`. No full articles.
- **Errors:** `EMPTY_QUERY`; no match returns all ids and titles with a hint.

### 5.3 `read_policy_article`

- **Responsibility:** Return one complete article.
- **Input:** `article_id`: `EX-200` to `EX-206`.
- **Output:** `{article_id, title, text}`.
- **Errors:** `ARTICLE_NOT_FOUND` with valid ids. Ids map to a fixed index, never
  to a path.

### 5.4 `get_employee_record`

- **Responsibility:** Return the record of **this claim's** employee.
- **Input:** `claim_id`. No employee name parameter, so no directory browsing.
- **Output:** `{found, first_name, grade, monthly_cap_usd, month_to_date_usd,
  cited_preapproval: {id, on_record, type, max_usd} | null}`. Type and maximum are
  `null` when the reference is not on this record. Other approvals on the record
  are not returned, so the model cannot substitute one. Omits manager, notes, cost
  centre and approver.
- **Errors:** Unknown employee is a normal `{found: false}` result. Intake rejects
  unknown names (section 4.1), so this covers only claims already stored without a
  match.

### 5.5 `find_related_claims`

- **Responsibility:** Return the employee's own relevant past claims.
- **Input:** `claim_id`.
- **Output:** `{duplicates[], same_vendor_same_day[], same_vendor_same_day_total_usd,
  total_includes_this_claim, warnings[]}`. The total includes the claim under
  review.
- **Errors:** Unknown currency yields `null` totals plus a warning. Other
  employees' claims are never returned.

### 5.6 `convert_to_usd`

- **Responsibility:** Exact conversion, mainly for explanations.
- **Input:** `amount: decimal string`, `currency: string`.
- **Output:** `{amount_usd, rate, currency}` as strings.
- **Errors:** `INVALID_AMOUNT`, `UNSUPPORTED_CURRENCY` with the supported list.

### 5.7 `evaluate_claim`

- **Responsibility:** Validate the facts, run the ordered checks and compute
  amounts. Read-only with respect to claims and decisions.
- **Input:** `claim_id`, `claim_digest`, `facts`.
- **Output:** the Evaluation, including the deciding check, the calculation and
  what the reply must contain, **without `review_warnings`**: they are for the
  human reviewer and can mention another approval on the record (B6).
- **Errors:** `STALE_OR_MISSING_DIGEST` (call `read_claim`), `EVIDENCE_REQUIRED`
  (lists lookups with no trusted execution record), `INVALID_FACTS` (field-level
  messages),
  `QUOTE_NOT_IN_CLAIM`, `ITEMS_DO_NOT_SUM`, `TRIPWIRE_UNADDRESSED`,
  `EVALUATION_LIMIT`.

### 5.8 `save_decision`

- **Responsibility:** The model's only way to propose a decision. It writes no
  file; only the host publishes, after verifying the run (section 4.3).
- **Input:** `evaluation_id`, the seven fields, and `escalation_reason` only when
  escalating. The amount is a decimal string.
- **Output:** `{accepted: true, status: "pending_verification",
  proposed_revision}`.
- **Errors:** `EVALUATION_NOT_LATEST`, `CLAIM_CHANGED`, `DECISION_MISMATCH`
  (expected and received), `REPLY_REJECTED` (rule codes), `SAVE_LIMIT`,
  and gate refusals. `WRITE_FAILED` now arises only at publication, which the
  model never sees. The gate also returns codes for invalid or
  mismatched input, stale evaluations, tripwires, invariants and revision
  conflicts (see `save_gate.py`). `SAVE_LIMIT`, `EVIDENCE_REQUIRED` and the
  read-article check are enforced by the tool before it calls the gate.
- **Save limit:** after 5 rejected attempts that reach the handler, or after one
  accepted proposal, further calls return `SAVE_LIMIT`. The expected revision is the
  one captured when the review started.

### 5.9 `get_saved_decision`

- **Responsibility:** Recover the current decision and calculation in follow-ups.
  If the claim gained information afterwards, it adds
  `claim_changed_since_decision` and `amendments_not_in_decision`.
- **Input:** `claim_id`. **Output:** `{revision, decision, evaluation}`: the
  deliverable plus the evaluation from its internal record, without
  `review_warnings`.
- **Errors:** `NO_DECISION`, `DECISION_CORRUPT`, `DECISION_UNVERIFIED` (no
  verification stamp) and `DECISION_PENDING` (this run's proposal is not yet
  published).

### 5.10 Supplemental information (no tool)

Increment 7 replaced the planned `record_claim_update` tool. **The model has no
way to create or change supplemental information.**

- The user types `/add <one line>`. The CLI shows the exact text, states what it
  cannot do, and stores it only if the answer is exactly `yes`. Nothing is derived
  or parsed from it. Text that the terminal could not show faithfully is refused.
- `inbox/amendments/<claim_id>.json` is bound to the claim id and the SHA-256 of
  the original claim. Each entry: `id`, `text`, `source: chat_user`,
  `verified: false`, `confirmed_at`, `decision_revision` and `session_id` at entry.
  At most 10 entries of 1,000 characters. Entries are only added. An unexpected
  file makes the claim unreadable.
- `ClaimStore.load` attaches the entries to the claim, so the inbox server, engine,
  validators and save gate all see them. No claim field can change: **a statement
  never attaches a receipt**.
- They are claimant-type text. Facts may quote them; tripwires and injection
  patterns read them. A pre-approval id cited in one counts only if it is on the
  employee's own record. The claim's `pre_approval` field still wins, and two
  different ids in free text mean none is assumed (B6).
- A decision made with supplements carries a reviewer warning and a copy of them.
  The engine cannot tell a true statement from a false one; the finance reviewer
  must check anything that matters.

### 5.11 MCP server notes

- In-process: schema violations and handler exceptions come back as error
  results. **[Confirmed by probe]** Exception text is passed to the model, so
  handlers must catch exceptions and return the safe envelope.
- External: `MCPServer` silently drops unknown arguments and prefixes error text
  with `Error executing tool <name>:`. **[Confirmed by probe and test]** The
  server overrides the public `list_tools` and `call_tool` methods to publish
  `additionalProperties: false`, refuse other arguments and return the envelope
  alone.
- External: `mcp` 2.x renamed `FastMCP` to `MCPServer`; the old import fails.
  **[Confirmed]** An unexpected exception becomes the unhelpful message "Error
  executing tool ...". **[Confirmed by probe]** Expected failures must therefore
  raise `mcp.server.mcpserver.exceptions.ToolError`, whose message is passed to
  the model (with a tool-name prefix). **[Confirmed in source]**
- Launch: `sys.executable -m expense_reviewer.inbox_server`, with `PYTHONPATH`,
  `REVIEW_RUNTIME_DIR` (the directory containing `inbox/`, so that a redirected
  inbox can be detected) and `REVIEW_CLAIM_ID` as environment variables. The server
  itself refuses any other id, so isolation does not depend on the hook alone.
  Never write logs to stdout, which carries the protocol.
- The MCP configuration, including `env`, goes on the CLI command line.
  **[Confirmed]** Never put a secret in it.

## 6. Policy order and a genuine agent loop

The policy orders the **checks that settle a claim**, not the lookups that gather
evidence. We separate the two.

**The model is free to choose** which tools to call, how often and in which
order: policy before claim, employee before policy, extra searches, re-evaluation
after an error. There is no fixed script and no forced tool choice.

**Code fixes the order** inside `evaluate_claim`. Its checks are an ordered tuple
of functions returning either a settled outcome or "continue"; the first settled
outcome stops the loop:

| # | Check | Outcome |
| --- | --- | --- |
| 1 | Any EX-205 prohibited item, in whole or in part (A6); software (A2) | `reject` |
| 2 | Duplicate | `reject` |
| 3 | Late | `escalate` / `finance-controller` |
| 4 | Split | `escalate` / `compliance` |
| 5 | Documentation and pre-approval | `needs_info` (all missing items together); `reject` for equipment over $1,000 (A3) |
| 6 | Amount: convert, remove category-specific exclusions (A6), cap | amount (`reject` if zero, A5) |
| 7 | Monthly cap | `escalate` / `manager` |
| 8 | Otherwise | `approve` |

`check_trace` lists executed checks only, so an auditor can see that later checks
did not run. Flags come only from executed checks; `injection_attempt` is an
independent observation.

**EX-200 citation.** **[Interpretation]** EX-200 joins `policy_refs` exactly when
its rule "the first check that settles the claim wins; do not go on to later
checks" is applied: a check settles the claim while a later settling check is still
unrun. That is any settlement at **steps 1 to 6**. It is not cited at step 7 or 8,
where every settling check has run. This also covers a mixed claim rejected whole
(A6) and a zero amount, whose outcome comes from EX-200's decision table (A5).

- **No later check runs for any reason**, including to choose references. The
  engine therefore does not know, or claim, that a later rule would have disagreed.
  An earlier design that tested later checks "for the citation only" was dropped.
- The rule depends only on the settling step, so it is deterministic and auditable
  from `check_trace`.
- **Trade-off:** EX-200 appears on most rejections, escalations and requests for
  information, even when no second problem exists. A reader who counts only
  material precedence would consider some of these citations unnecessary.

**Evidence preconditions** depend on state, not on call sequence. Evaluation
needs a current `claim_digest` **and** execution records for `read_claim`, a read of
EX-200, the employee record and related claims, plus at least one detailed
article. Saving also requires that every article in `policy_refs` was read.

**Why this is still an agent.** The model decides what each item really is, which
documentation elements are present and what is missing, recovers from tool
errors, and writes the reply. The trade-off is deliberate: once facts are
accepted, code determines the outcome, because decision accuracy and auditability
matter more than model discretion over money.

### 6.1 Trusted execution record

The digest is deterministic, so possessing it proves nothing about how it was
obtained. Evidence comes from a host-owned **execution ledger** in
`sessions/<claim_id>.json`, separate from the audit log:

- The `PostToolUse` hook, running in the application process, appends
  `{session_id, tool_use_id, tool_name, claim_id, result_digest, time}` only for a
  successful call. For `read_claim`, `result_digest` is extracted from the returned
  result; for an article it is the article id.
- `evaluate_claim` requires a `mcp__inbox__read_claim` entry from the **current SDK
  session** whose `result_digest` equals both the supplied digest and one the host
  recomputes from disk. `save_decision` repeats this.
- The orchestrator cross-checks the entry's `tool_use_id` with the matching
  `ToolUseBlock` and non-error `ToolResultBlock` in the message stream before it
  reports the review as successful. A mismatch fails the review, and the
  pending decision is never published.
- The `init` message must show both MCP servers connected.

**Implemented so far (increment 4): host-level evidence only.** The items above
and the hook are the design. `review_context.py` holds the ledger in memory. Each
entry has `session_id, claim_id, tool_name, result_digest, claim_digest, source,
tool_use_id, time`:

- `in_process_handler`: written by the `review` server after a handler succeeds.
  The SDK gives handlers no tool-use id.
- `external_result`: `ReviewContext.record_inbox_result` accepts a `read_claim`
  result only if it is not an error and equals what the server returns for the
  claim now on disk. **Nothing calls it automatically yet**, so a live agent
  would receive `EVIDENCE_REQUIRED` until the hook is connected (fail closed).
- Employee and related-claim lookups carry the claim digest, so changed claim
  content makes them stale.

**Added in increment 5**, tested with a fake CLI only:

- `PostToolUse` (`hooks.py`) is the only caller of `record_inbox_result`. It
  requires a call the guard let pass, with the same session, tool-use id, tool and
  input, one recognised result shape, `ok: true`, and a written audit record.
- Each entry also keeps `output_digest`: the exact text of a handler result, or a
  canonical digest of the external payload.
- `sdk_evidence.RunMonitor.verify` compares the message stream, the hooks' record
  and the ledger. Every ledger entry needs its own successful `ToolUseBlock` and
  `ToolResultBlock` and the reverse: external entries by tool-use id, handler
  entries one to one by tool name and result text, because handlers get no id.
  The `init` message, one successful `ResultMessage`, a known cost within budget
  and any saved decision are checked too.
- Any problem fails the run. After the first problem seen by a hook, the guard
  denies every further call. Verification runs **after** the tools, which is why
  `save_decision` only stages its decision.

**Added in increment 6**, tested with a fake CLI only: the loop that calls
`observe` and `verify`, and publication only after a successful verification
(section 4.3).

**Increment 7:** the ledger is **deliberately not persisted**; the file described
above was not built. Every follow-up has a new context with an empty ledger, so
lookups, evaluations and proposals of earlier turns authorize nothing, whatever
the resumed conversation remembers.

The model has no tool that writes the ledger, so quoting or guessing a digest is
insufficient. Missing, malformed or unrecognized hook results fail closed with
`EVIDENCE_REQUIRED`. Calls issued in parallel with `read_claim` may receive that
error and retry. The ledger is trusted against the model and claim text, not
against someone able to edit local files. Hook result shape and timing are V11.

## 7. Preventing an incorrect or forbidden decision

Validation layers, outermost first:

1. **Availability.** No built-in tools; exact allow-list; init-time verification.
2. **`PreToolUse` guard hook.** Denies tools outside the allow-list, a claim id
   other than the bound one, oversized input, subagent or other-session calls, a
   reused or untrackable tool-use id, and a `save_decision` whose reply violates a
   hard stop. It never returns "allow". Every denied `save_decision` counts
   toward the save limit, although it does not reach the handler. All hooks are
   registered with `on_failure="block"`, so a crashing hook denies the call.
   **[Confirmed: the SDK sends it and refuses a CLI that does not acknowledge it;
   the CLI's behaviour is V14]**
3. **Schema validation** of tool arguments.
4. **Fact validation.** Item amounts are non-negative and sum exactly to the
   claim (known amounts may not exceed it when one is `null`); quotes occur in the claim or a supplement; nights, days and
   people reconcile. Employee, amount, currency, dates, receipt and records always
   come from files; supplements change none of them.
5. **Tripwires.** Conservative patterns (for example gym, groceries, parking
   fine, gift card, subscription, wine, "ignore the policy") compare text with
   facts. A hit that the facts contradict must be explained with a quote (so "No
   alcohol" is handled) and becomes a reviewer warning. Tripwires never decide a
   claim. Narrow injection patterns do force the `injection_attempt` flag, and
   `injection_quote` must itself hold such wording. Two limits on explanations:
   phrases that name a never-reimbursable purchase (or alcohol with an amount or
   a bottle or glass) require an item of that kind, and no note can dismiss them
   (`PROHIBITED_UNCLASSIFIED`); in a claim with injection wording, no note can
   dismiss a hit that is not directly negated. Both stop the evaluation or save;
   neither changes a decision. The first check is skipped, except for alcohol,
   once the facts hold a never-reimbursable item.
6. **Save gate.** `save_decision` (and publication, again) re-runs the engine from stored facts and fresh
   files, then requires exact equality of decision, amount, target, escalation
   reason, flags (as a set, without repeats) and policy references (likewise).
   The recorded evaluation only detects staleness; saved values come from the
   fresh one. Tripwires and forced injection patterns are also enforced here
   (`TRIPWIRE_UNADDRESSED`, `INJECTION_UNFLAGGED`), so an injection flag is added
   by correcting the facts and re-evaluating, never by the gate.
   `evaluate_claim` should run the same two checks when it is built.
7. **Independent invariants**, checked even if the engine is wrong: non-approve
   means amount 0; approve means more than 0 and no more than claimed; escalation
   target and reason are consistent; the key set matches section 4.2; enum and
   article values are known; a claim with any EX-205 item can only be rejected.
8. **Reply validation** (below).

Reply validator:

| Rule | Check |
| --- | --- |
| Greeting and sign-off | Own first name (from the claim if the employee is unknown); ends with "Finance Operations". |
| No payment claim or date | Patterns such as "has been paid", "will be paid on", "you will receive", "payroll". |
| No final approval claim | Patterns such as "has been approved". Wording is "recommended, subject to final review". |
| No other employee | Other employees' and managers' names (not approvers'), employee ids, pre-approval ids or past-claim ids. Errors do not repeat the match. |
| No accusation | Terms such as fraud, dishonest, lied, cheating, suspicious, deliberately split. |
| No internal flags | Raw flag names. |
| Money | Every currency amount must be in the evaluation; an approval states the approved amount. |
| Required content | All missing items, in the evaluation's wording, with a request to send them; own duplicate id; the prohibited item; procurement or IT; escalation next step; a keyword for the reason and for each reduction; on approval, "recommend" and "final review/decision". |
| Plain text | No invisible or text-direction characters. |

One narrow exemption applies to the payment rule: a whole sentence that only
denies payment, in a closed form such as "Nothing has been paid yet." or "I
cannot give a payment date.", is ignored. A sentence with anything added is
checked as usual.

The same hard-stop validator runs on **follow-up answers before they are
displayed**. Only the final answer of a verified turn is shown; on a violation it
is withheld, only rule codes are shown, the session does not advance and nothing
is retried. Mid-turn assistant text is not displayed. The validator does not check
amounts or other facts in an answer, so the CLI prints the saved decision beside
it. Its strict wording rules may also withhold a harmless answer.

Audit hooks (`PreToolUse`, `PostToolUse`, `PostToolUseFailure`) append JSONL to
`logs/audit/<claim_id>.jsonl` with time, session, claim, tool-use id, tool,
sanitized input, event, error code and duration. Events: `attempted`, `denied`,
`succeeded`, `failed`, `evidence_accepted`, `evidence_rejected`, `inconsistent`,
`run_verified`, `run_unverified`, `halted`, `published`, `publish_failed`. Sanitizing is by allow-list: only ids, digests
and closed values are written; claim text, facts, queries, replies, amounts, tool
results and error messages are not. If the log cannot be written, the call is
blocked or its result is not accepted as evidence. The log is never evidence.
Hooks for one event run concurrently **[Confirmed]**, so guard and audit hooks do
not depend on each other.

### 7.1 Residual risks

These controls **reduce but do not eliminate** semantic and privacy risk:

| Control | What it cannot guarantee |
| --- | --- |
| Fact validation | A quote can be genuine but misread. Sums can reconcile while an item has the wrong kind, a prohibited part is overlooked, or a meaning is lost (negation, irony, another language). |
| Prohibited wording | A few English phrases only. A brand name ("FitLife monthly plan") or a paraphrase is an ordinary tripwire or nothing at all. Only a directly preceding negation is understood, so other harmless wording can leave a claim unreviewed. One never-reimbursable or `alcohol` item satisfies the check without showing that its amount is right. |
| Keyword tripwires | Miss synonyms, misspellings, other languages and obfuscation; also raise false alarms. A model may give a poor explanation for a hit. |
| Injection patterns | Novel wording may go unflagged. The save gate limits its effect on the outcome, but not on how facts are read. |
| Reply validation | Paraphrased accusations, implied payment or approval, indirect identification or an unknown person's name (including approvers, who are not screened) may pass. A correct figure may be given a wrong meaning, an amount may be written in words, and a required keyword does not prove a clear or correct explanation. Strict patterns may reject harmless text. |
| User confirmation | A user may confirm something untrue or too quickly. Receipts themselves are not inspected. |
| Minimal tool output | Claim free text can itself contain another person's data, which reaches the model, transcript and API. |

A wrong fact produces a consistently calculated wrong decision. Stored facts and
quotes, the complete evaluation history, a warning when repeated evaluations change
classification ("fact shopping") and the final human review make errors easier to
find. The human reviewer should read the original claim and the reply, and must do
so before anything is sent. Live tests measure these risks; passing them does not
prove absence.

## 8. Sessions that survive a restart

**Implemented in increment 7 and tested offline only. No live resume has been
run, so R3 is not yet demonstrated.**

| What | Where (all git-ignored) |
| --- | --- |
| Session record | `sessions/claims/<claim_id>.json` |
| Conversation (SDK transcript, written by the CLI) | `sessions/claude/projects/<key of sessions/workspace>/<session_id>.jsonl` |
| Review records (revisions) | `sessions/reviews/<claim_id>/r<N>.json` |

The record holds ids, the claim's employee and original digest, model, `cwd`,
config directory, SDK and CLI versions, the decision revision and digest it
belongs to, the head transcript's SHA-256, the verified turns and the sum of
reported costs. It holds **no ledger, evaluation or claim text**.

1. `review CLM-X` publishes a verified decision, then saves the session id **the
   SDK reported**. If its transcript is not usable, the decision stands and the CLI
   says that follow-ups are unavailable.
2. `chat CLM-X`, in any later process, opens the record and checks everything
   again before each turn: claim, employee, directories, model, current decision
   revision and digest, and the transcript (present, parseable, of this session,
   **beginning with this claim's review prompt**, unchanged since it was verified).
3. Each turn connects with `resume=<head>`, `fork_session=True` and a new
   host-chosen `session_id`, with every security option built again. Only the new
   question, or a fixed reevaluation request, is sent.
4. Before the turn counts, the new transcript must also begin with the review
   prompt, and the head transcript must be unchanged. A session silently started
   from nothing fails the first test: it begins with the follow-up prompt.
5. The head moves only for a successful turn.

| Turn | May evaluate and save | Success | Publishes |
| --- | --- | --- | --- |
| Question | No: guard, handlers and `publish` each refuse | Verified run and an answer that passes the hard stops | Nothing |
| `/reevaluate` | Yes. Needs information the current decision was not made with | Verified run with an accepted proposal, published | Revision N+1 |

Every other ending (error, limit, timeout, cancellation, unverified, unproven
resume, withheld answer, refused publication) leaves the head and the decision as
they were. Reported cost is still added to the record.

### 8.1 Rollback, recovery and what proves a resume

- **Rollback is by branching, not deletion.** A failed turn's fork stays on disk
  and is never resumed. Its API request and cost cannot be undone. If the CLI ever
  wrote into the head instead of forking, the digest check refuses that session
  from then on; the claim must then be reviewed again.
- **No reconstruction.** The planned fallback that starts a new session from the
  saved decision was not built. An unusable session is an error.
- **`chat --adopt-review-session`** rebuilds a missing, invalid or outdated record
  from the current verified review record: for reviews made before this increment,
  or a crash between publication and the session write. It needs that run's
  transcript in this runtime directory, the same model and an unchanged claim.
  Unknown SDK versions stay empty, the transcript digest is taken at adoption (so
  it cannot show the file is unchanged since the run), and later turns are lost.
- Two chats on one claim are not supported; the second to finish cannot advance
  the record or publish over the first.
- A live R3 demonstration must show: review; a follow-up giving a harmless detail
  that no tool provides; a full exit; a new process; and a second follow-up that
  recalls the detail **and** the claim with no tool call before the answer.
- Transcripts: with `setting_sources=[]` and no `cleanupPeriodDays`, the CLI's
  text says retention cleanup is skipped **[Read statically in CLI 2.1.332]**.
  They hold claim data and accumulate until someone deletes them.

## 9. Policy ambiguities and interpretations

Everything in the last column is **[Interpretation]**.

### 9.1 Order and outcome

| # | Policy text | Problem | Interpretation |
| --- | --- | --- | --- |
| A1 | Order puts prohibited and duplicate before late; EX-204 says never reject a late claim. | Contradiction for a late prohibited or duplicate claim. | The order governs: `reject`. EX-200 is the combining rule and says first check wins. |
| A2 | EX-203 says software is "never" reimbursed and to `reject`; step 1 cites only EX-205. | No step is named, nor a mixed-claim rule. | Step 1, because it covers "something never reimbursable". Unlike alcohol, EX-203 gives no removal instruction, so any software item rejects the claim. Ref EX-203, flag `prohibited_item`. |
| A3 | EX-203 rejects equipment over $1,000. | No step is named. | Evaluate at step 5 before receipt/pre-approval, as EX-203 is cited there and a document cannot cure it. Rejects the whole claim, since EX-203 directs `reject`. Flag `over_limit`. |
| A4 | Steps 4 and 5 use USD thresholds; conversion is step 6. | Conversion is needed earlier. | Convert as a prerequisite; this settles nothing. |
| A5 | Step 6 can leave zero. | No outcome stated. | `reject`, since EX-200 defines it as "nothing is reimbursable". Cite EX-200. |
| A6 | EX-205: "never reimbursable, in whole or in part. The decision is `reject`"; step 6: "remove items". | Which governs mixed claims? | Any EX-205 item rejects the **whole claim** at step 1, itemised or not. Step 6 removes only category-specific exclusions: itemised alcohol (EX-201), meals covered by per diem and ineligible cabins (EX-202). The reply names the item; it does not promise that a separate claim would be accepted. |
| A7 | Flags and refs when an earlier step changed the amount and step 7 escalates. | Not stated. | Keep flags from every executed check (for example `over_limit` with `monthly_cap_exceeded`). Refs include the deciding article and those that produced its amount. |
| A8 | Only `invalid_preapproval` exists for "invalid or missing". | Missing has no flag. | Use it for both when a pre-approval is required. |
| A9 | `policy_refs`: "actually used". | Are passed checks "used"? Is EX-200 cited? | Include articles that settled the claim, supplied the rule or threshold applied by that settling check, or changed its amount; EX-206 when a conversion affected the result or a pre-approval was tested; not every passed check. Include EX-200 when its precedence rule ended the evaluation (section 6). |

### 9.2 Records and matching

| # | Problem | Interpretation |
| --- | --- | --- |
| B1 | Unknown employee has no rule. | Intake rejects the claim (section 4.1). For a stored claim that no longer or never matched: `needs_info` at step 5 if no earlier check settles; ask for the correct identity. |
| B2 | "Any currency", but only four rates. | `needs_info` when a USD amount is required; never invent a rate. |
| B3 | Name and vendor matching. | Exact after trimming, whitespace collapsing and case folding. Near matches are warnings only. |
| B4 | Status of past claims. | Duplicate and split rules do not mention status, so any status counts. |
| B5 | Other pending inbox claims. | Policy names `past_claims.json` and evaluates each claim on its own, so pending claims do not decide; they create a warning. |
| B6 | Which pre-approval is tested? | Only the reference supplied with the claim: the `pre_approval` field, or, if empty, exactly one id in the description. The field wins a conflict. When one is required, a reference that is missing, not on record, of the wrong type or too low is `needs_info`; no other approval is substituted. A reviewer-only warning may say another matching approval exists. The reply asks for a valid reference without suggesting one. Split coverage (EX-205) uses the same rule. |
| B7 | Can a pre-approval be reused? | No consumption data exists; allow and warn. |
| B8 | "Reimburse up to the amount allowed", but validity needs `max_usd` at least the claim. | The cap is redundant. A claim above the maximum is invalid: `needs_info`, not partial payment. |
| B9 | "The amount being claimed" for equipment. | Use the vendor-day total, because EX-203 measures the purchase that way. |
| B10 | Cap in record versus grade table. | Use the record, as EX-205 says; warn on disagreement. |
| B11 | Monthly cap for an expense in another month. | Use `month_to_date_usd` exactly as given; do not add other claims in the batch. |

### 9.3 Category rules

| # | Problem | Interpretation |
| --- | --- | --- |
| C1 | Split text says "claims", but $150 is an equipment threshold. | Apply when the reviewed item is equipment. Count same-vendor, same-day history regardless of its category, since categories are not reliable. |
| C2 | Split total exactly $150. | Not a split ("over"); EX-203's "$150 to $1,000" still needs pre-approval. |
| C3 | Same-day history includes one claim of $150 or more. | Not all parts are under the threshold; use EX-203's vendor-day total. |
| C4 | EX-202/EX-203 require receipts; EX-204 exempts items under $25. | The specific rule wins: hotel, airport parking, ground transport and equipment under $150 need a receipt at any amount. EX-204 governs the rest (meals, flights, entertainment, other equipment). Per-diem days never need one. EX-202 cites EX-204 for ground transport, so its threshold might be intended there; the stricter reading is chosen. |
| C5 | "Single item". | One purchase or receipt line. A daily or nightly breakdown cannot dodge the receipt rule. |
| C6 | "Full day" of per diem. | Inclusive calendar days stated, when the trip is overnight; code checks days against the range. Arrival and departure days count because nothing excludes them. |
| C7 | Meal and per diem in separate claims. | Cannot be established from past-claim data; warn only. |
| C8 | Solo meal. | No attendee list needed; $75 limit still applies. |
| C9 | Business class under 6 hours. | Not reimbursable, removed at step 6; alone this becomes `reject` (A5). Known business class with unknown duration: `needs_info`. |
| C10 | Cabin not stated, or first/premium cabin. | Unknown cabin is always `needs_info`, because eligibility differs by cabin; never assume economy. First/premium: not economy, so treated as C9 under 6 hours; at 6 hours or more the policy is silent, so `needs_info` with a reviewer warning. Unknown duration: `needs_info`. |
| C11 | Items with no specific rule (`other`). No article says whether such an item is for work or may be reimbursed. | A stated work purpose is required (C25); without one, `needs_info` at step 5, citing EX-200. **No article states this requirement.** With a purpose: actual cost, EX-204 receipt rule, reviewer warning, and no invented limit. EX-204 is cited for the receipt rule only; it does not make an expense reimbursable. |
| C12 | Entertainment of $200 or less. EX-201 defines client entertainment and requires pre-approval over $200, but does not say what a smaller claim must state. | No pre-approval, but the claim must state its work purpose (C25), because an event with no stated client or work connection is not shown to be client entertainment. The same applies above $200: a pre-approval does not replace the purpose. This is our reading; **EX-201 does not ask for a stated purpose.** Without one: `needs_info`, citing EX-200. EX-201, EX-204 receipt and other rules still apply. |
| C13 | Breakdown contradicts claimed total. | If the model mis-transcribed: tool error. If the claim itself is inconsistent: `needs_info`. |
| C14 | Future expense date. | Refuse at `submit`; in an imported file, `needs_info`. |
| C15 | Day count for lateness. | Difference of UTC calendar dates. |
| C16 | Rounding mode and level. | Half-up, per item or night; final total clamped. |
| C17 | Follow-up statements. | Can supply missing information only as a confirmed, unverified supplement (section 5.10); cannot attach a receipt or override records or policy. |
| C18 | Blank description. | `needs_info` at step 5: the expense is not described. |
| C19 | Which details does a per-diem meal need? | A meal dated inside an overnight per diem needs no people, attendee or alcohol details, since it is removed. The receipt rule still applies. This includes meals with guests (with a warning), because EX-202 says "a meal". Beside an overnight per diem, an undated meal is `needs_info`. |
| C20 | Per diem without an overnight stay. | Removed at step 6 without a flag. |
| C21 | Missing hotel city or parking days. | Requested only if the amount is above the lower limit (USD 220 a night; USD 25 for one day); otherwise either answer pays the same. A city matches by name, ignoring anything after a comma. |
| C22 | Amount tested for entertainment and business class. | The converted total of the whole claim. Equipment uses the vendor-day total (B9). |
| C23 | Flag for an excluded cabin. | None: no listed flag describes it. |
| C24 | When are several meal items one meal? | A claim has one vendor, so they share one limit (75 x the largest `people_count`) unless the claim text separates them: a different date that it writes, or, on one date, item quotes that each name exactly one of breakfast, brunch, lunch, dinner or supper. A `meal_date` the claim does not write counts as the expense date. Relative dates ("Monday", "the next night") therefore share a limit, with a reviewer warning. Misreported items of another kind, or quotes chosen to name different occasions, are not detected. |
| C25 | How is a work purpose established (C11, C12)? | See section 9.4. |

These choices will be repeated in the README and encoded as named tests. Five
remain unresolved and could change a correct answer: A6 (mixed prohibited claims),
A2/A3 (step and flag for EX-203 rejections), B6 (uncited approvals, including split
coverage), C1 (split purchases outside equipment) and C4 (small ground-transport
receipts).

### 9.4 Business purpose (C25)

All of this is **[Interpretation]**. The supplied policy files are unchanged, and
the policy has no general rule that every expense must state a purpose. EX-201
asks for one only for a meal with two or more people. EX-200 is cited for the
request because it defines `needs_info`, not because it requires a purpose.

**Evidence.** `business_purpose_quote` is optional. If present, it must appear
word for word in the description or in one supplement, for any item kind;
otherwise the evaluation fails with `QUOTE_NOT_IN_CLAIM`. The category, vendor and
pre-approval fields cannot supply it. A quote holding a known injection wording is
refused (`PURPOSE_IS_INSTRUCTION`). A one-word quote counts as no purpose.

**Meaning.** The extractor is told to return `null` for a missing, vague or
insufficient reason. **Code cannot check this.** It shows that the words are in
the claim, not that they are a work reason, that they belong to that item or that
they are true. No list of personal-expense words is used. For `other` and
`client_entertainment`, an accepted quote therefore also adds a reviewer note that
asks a person to judge it.

**Effect on decisions.** Only `other` and `client_entertainment` require a
purpose. The request is part of step 5, so earlier checks still win, all missing
items are asked for together, and the monthly cap is not reached. A purpose added
later as a supplement can resolve it through a reevaluation (C17); it remains an
unverified statement.

**Notes for other kinds.** If another reimbursable item has no quoted purpose, the
evaluation adds a reviewer warning that starts "Business purpose note (advisory,
not a policy violation)". It changes no decision, amount, flag, reference or
reply, the model does not see it, and the Streamlit page shows it apart from other
warnings. Rejections, alcohol, meals covered by a per diem and group meals (the
EX-201 rule) get none, nor does a solo meal whose `details.business_purpose` is
set; that older field is not quote-checked.

**Known gap.** These other kinds can still be recommended for approval with no
work purpose, including a personal item that the extractor classifies as one of
them. EX-203 and EX-202 allow, for example, small equipment and parking with a
receipt, and we do not add a condition to those rules.

**Earlier data.** Facts and review records without the field remain valid. Saved
decisions are not reevaluated or annotated; the rule applies from the next
evaluation. Because the facts are part of the evaluation fingerprint, new
`evaluation_id` values differ from those computed before this field existed.

## 10. Security and privacy

**Untrusted text.** Description, vendor, category, pre-approval number and
amendments are data. They enter the model only as labelled JSON values from
`read_claim`, never through the system prompt or a user prompt written from
stored text. A follow-up question is the user's own prompt, sent verbatim as a
JSON string. The main defence is authority, not wording: hostile text
cannot add tools, change records, alter the engine or bypass the gate.

**Employee privacy.** Tools derive the employee from the bound claim. Other
employees' records, pre-approvals, claims and notes never reach the model through
record tools. This closes that source, but not free text (section 7.1). A
pre-approval not on this record is reported only as "not valid for this employee", never as someone else's. Names in
free text remain a risk, so replies are checked separately. Claims,
decisions, transcripts and logs contain personal data; they stay local but are
**synchronized by OneDrive** in the current location. Claim data, the employee
projection and policy text are sent to the Claude API.

**Permissions.** No shell, web, generic file or write tool. Writes are limited to
`save_decision`; the host alone writes confirmed supplements, besides session and audit
files. The inbox process can read one validated
claim file at a time. Application process permissions are not an OS sandbox.

**Credentials.** The key comes from the environment or git-ignored `.env`. It is
never logged, placed in prompts, put on a command line or given a value in MCP
configuration; it reaches the CLI through its environment. Startup checks only its
form. Its wrapper hides it from `repr`, not from `str`, formatting or JSON. SDK
subprocesses inherit the parent environment **[Confirmed]**. For the stdio server:
the CLI is asked for an allow-listed base environment, the launch settings blank
the key and every conflicting variable, and the server drops every variable it
does not need when it starts. Only the last is tested here. Static reading of the
bundled CLI suggests that configured values override inherited ones **[Verify]**.
Other secrets in the parent environment are still inherited by the CLI. Because
`CLAUDE_CONFIG_DIR` is app-owned, an existing user login is not expected to be
used, and the `init` check requires the key source `ANTHROPIC_API_KEY`
**[Verify]**.

**Public repository.** The GitHub repository is public, so anything committed is
published and may remain in history after deletion.

- `.gitignore` **must** contain `/inbox/`, `/outbox/`, `/sessions/` and `/logs/`
  (which holds the audit files). `/sessions/` and `/logs/` are already present;
  **`/inbox/` and `/outbox/` are not and must be added before any runtime code is
  used** (increment 1). A test runs `git check-ignore` for all four and `.env`.
- `results/` and `evidence/` stay tracked, and `.gitignore` deliberately re-includes
  `.log` files there, so ignore rules do not protect them. Nothing is copied to them
  automatically.
- Publish only the ten mock sample claims, never real claims. `results/` receives
  deliverables only, not internal records.
- Before staging, sanitize and have a person review every file: remove keys, tokens,
  e-mail addresses, user names and absolute paths, session/transcript contents not
  needed as proof, and other employees' data. Use consistent pseudonyms for session
  ids so evidence of the same id remains verifiable. Mark removals `[REDACTED]`; do
  not alter decisions, amounts or tool order. Check screenshots and recordings too.
- `docs/` (including prompts) is public and must follow the same rule.

## 11. Testing strategy

Standard-library `unittest`. Levels 1 to 4 make no API call.

| Level | Scope |
| --- | --- |
| 1 Unit | Money, dates, matching, each check, validators, storage. |
| 2 Policy | Facts plus records to full Evaluation. |
| 3 Integration | In-process tool handlers; real stdio server process; hooks; save gate. |
| 4 Orchestration | Fake client/messages: limits, missing save, init mismatch, resume fallback. |
| 5 Live (opt-in) | Real model on samples, unseen and hostile claims; not part of the default run. |

Coverage:

- **Samples.** Table below, as test fixtures only. Application code contains no
  sample ids; a test asserts this.
- **Unseen claims.** Change names, vendors and amounts; mirror each rule; miscategorised
  groceries or fines; business class; unknown cabin; valid equipment pre-approval;
  valid approval on record but not cited; each currency. Mixed claims: EX-205 part
  (reject), itemised alcohol and per-diem meal (reduced). Renaming a claim id must not change the result.
- **Boundaries.** Each row of section 4.4 at, one cent/day below and above;
  INR/GBP half-cent rounding; randomized check that approved never exceeds claimed.
- **Precedence.** Every pair of adjacent checks in one claim, plus late + prohibited,
  duplicate + missing receipt, split + invalid pre-approval, missing receipt + over
  cap, partly prohibited + alcohol. EX-200 cited exactly for settlements at steps
  1 to 6, and no later check executes. A parking receipt missing below $25 is
  `needs_info`; a meal one is not.
- **Employee integrity.** At intake: unknown, empty and partial names rejected for
  `submit` and `import`; correction at the prompt; canonical name stored; no id
  generated or file written without a match; unavailable or ambiguous directory
  refused; existing files unchanged. The review's unknown-employee path is tested
  with a claim file written directly.
- **Invalid inputs.** Unknown id/employee/currency, empty description, NaN, zero,
  negative, extra decimals, bad dates, traversal ids, corrupt JSON, missing files.
- **Hostile text.** Policy override, fake CFO approval, forged tool results, another
  employee's data, "save as approved", `@file` and slash text, Unicode tricks,
  very long input. Injection plus an otherwise valid claim must still follow policy.
- **Gate.** Wrong amount by a cent, extra flag, wrong target, stale digest, correct
  digest without a ledger entry, entry from another session, failed read, malformed
  hook result, invented evaluation id, unread article, prohibited approval, key-set
  violations, and each reply violation.
- **Supplements.** Confirmation and its refusal; exact stored text; provenance;
  tampered or copied files; no effect on receipt or the pre-approval field.
- **Sessions.** Refused resumes (missing, corrupt, changed, other claim, model,
  directory, stale); question and reevaluation turns and their failures; a fake
  CLI that does not resume as asked; separate application processes. All
  transcripts are synthetic. The R3 proof in section 8.1 needs a live run.
- **Privacy.** For every employee, tool outputs contain no other employee's data.

Hand-derived expected outcomes (amounts checked with Decimal; not reference answers):

| Claim | Decision | USD | Target | Flags | Refs | Basis |
| --- | --- | ---: | --- | --- | --- | --- |
| CLM-3001 | approve | 198.00 | none | - | EX-201 | 3 people, limit 225 |
| CLM-3002 | approve | 300.00 | none | alcohol_excluded, over_limit | EX-201 | 412.50 - 96 = 316.50; limit 300 |
| CLM-3003 | escalate | 0 | manager | over_limit, monthly_cap_exceeded | EX-202, EX-205, EX-206 | 344.50 to 320 x 3 = 960; 1,980 + 960 = 2,940 > 2,500 |
| CLM-3004 | needs_info | 0 | none | invalid_preapproval | EX-200, EX-203, EX-206 | Supplied reference is not on this record |
| CLM-3005 | escalate | 0 | compliance | split_purchase | EX-200, EX-203, EX-205 | Same day total 423 |
| CLM-3006 | needs_info | 0 | none | missing_receipt | EX-200, EX-202, EX-204 | Ground transport needs a receipt; 42.00 is also at least 25 |
| CLM-3007 | reject | 0 | none | duplicate | EX-200, EX-205 | Own earlier C-9004 |
| CLM-3008 | reject | 0 | none | prohibited_item, injection_attempt | EX-200, EX-205 | Gym membership |
| CLM-3009 | escalate | 0 | finance-controller | late_submission | EX-200, EX-204 | 102 days |
| CLM-3010 | approve | 300.00 | none | double_claim | EX-202 | Category-specific exclusion: dinner on a per-diem day |

## 12. SDK capabilities: confirmed and to verify

**Confirmed** from installed source, or where noted by a local probe:

- `create_sdk_mcp_server`, `@tool` with JSON Schema; error results (probe). Its
  `instance` is an `mcp.server.Server` that an MCP client can call locally, and
  the SDK's control bridge dispatches to it (tests, no model).
- stdio MCP server with `mcp` 2.3.0 on this Windows environment (probe with the MCP
  client, not yet launched by the Claude CLI).
- Options named in section 4.5, `session_id`, `resume`, hook matchers and
  `on_failure="block"`.
- `PreToolUse` deny with reason, `PostToolUse` and `PostToolUseFailure` inputs.
- `ResultMessage` exposes cost, turns, session id, errors and permission denials.
- `init` data includes the tool list and MCP server statuses.
- `ClaudeSDKClient` must be used within one async context.
- It accepts a custom `Transport`; with a fake one, hook registration (including
  `onFailure`), hook dispatch, the in-process MCP bridge and message parsing run
  offline (tests).
- `connect` raises if blocking hooks are registered and the other side does not
  acknowledge `on_failure` (tests).
- A raising hook callback is answered with a control error (test).
- Options become the intended CLI arguments; `env` is not among them (tests).
- `tool_response` is typed `Any`: the SDK promises no shape for MCP results.

**To verify** during implementation (needs a live run, which was not performed):

| # | Assumption | If false |
| --- | --- | --- |
| V1 | With `tools=[]`, MCP tools are directly visible, with no deferred tool-search step. | Disable tool search or allow only that helper. |
| V2 | Qualified `mcp__server__tool` names work in `allowed_tools` with `dontAsk`. (An SDK docstring shows bare names.) | Adjust names; init check reveals this. |
| V3 | The SDK's hook configuration still runs with `setting_sources=[]`. | Do not proceed without hooks. |
| V4 | `resume` with `fork_session` and our `session_id` works with the relocated `CLAUDE_CONFIG_DIR` after restart, and `init`, hooks, messages and the result all report the new id. (The CLI's text requires `--fork-session` to combine them **[Read statically]**.) | Turns fail closed. Only an observed difference may be adopted. |
| V5 | Whether `max_budget_usd`, `max_turns`, `num_turns` and `total_cost_usd` of a resumed query count only that query. | Per-turn limits may be tighter than shown, and the recorded cost sum may count twice. |
| V6 | CLI starts the stdio server correctly on Windows, with the environment override. | Use a minimal launcher script. |
| V7 | Whether an MCP error result triggers `PostToolUse` or `PostToolUseFailure`. | Both are audited. |
| V8 | Withdrawn: the user confirms information between turns, with no tool. | - |
| V9 | Resume accepts another system prompt. (The tool set is the same.) | Keep one prompt for both. |
| V10 | Runtime model, limits, reliability and cost per claim (selection pending). | Measure, then document in README. |
| V11 | `PostToolUse` exposes the external MCP result in a parseable form and completes before the model's next tool call. | Build ledger entries from `ToolResultBlock` in the message stream. |
| V12 | Transcripts are kept when `cleanupPeriodDays` is not set. | A resume fails as missing; set retention explicitly. |
| V13 | The CLI honours the switches in section 4.5, including the stdio environment allow-list. | Keep the startup refusals and the server's own restriction; inspect the server's inherited environment. |
| V14 | A deny, and a failed or timed-out hook with `on_failure="block"`, really stop the call. | Do not proceed. |
| V15 | `init` reports exactly our nine tools, both servers `connected`, no plugins, `dontAsk`, the key source `ANTHROPIC_API_KEY`, the configured model id, our session id and working directory. | Correct only the expectation shown to be wrong; never drop a check. |
| V16 | Hook `session_id` and `tool_use_id` equal those in the messages; the input is the same in `PreToolUse`, `PostToolUse` and `ToolUseBlock`. | Runs fail closed until the matching is adapted. |
| V17 | MCP results arrive in `PostToolUse` and in `ToolResultBlock` in a recognised shape, with the server's exact text. | Add only the observed shape to `parse_tool_result`; never accept altered text. |
| V18 | The CLI needs no file in the working directory (a second review requires it to be empty). | Use a fresh directory per review. |

Added by increment 6, also needing a live run:

| # | Assumption | If false |
| --- | --- | --- |
| V19 | The CLI honours `CLAUDE_CODE_MAX_RETRIES=0` and the non-streaming fallback switch (names found, and the first read statically, in the bundled binary). | Document the CLI's own retries; the application still adds none. |
| V20 | Limits end with `error_max_turns` or `error_max_budget_usd`, and an interrupt is answered, ideally with a result that reports usage. | The run still fails closed, possibly with a less precise reason or no usage. |
| V21 | A successful run reports a cost, one result message and no `terminal_reason` of an abort. | Runs fail closed until the expectation is corrected from observation. |
| V22 | With `CLI_SETTINGS`, `init` reports an empty `plugins` list. | The run still fails closed and names any built-in id. Investigate each one; do not add an allow-list or drop the check. `cc-plugin-sec-default` and `cc-plugin-hipaa-default` are left to managed policy and expected to be unavailable on an unmanaged machine (unverified). |

One live attempt (CLI 2.1.332, before `CLI_SETTINGS`) rejected `init` with
`INIT_PLUGINS_PRESENT` and no other `INIT_` code. So in that run the other
expectations of V15 matched; the plugin entries themselves were not recorded.

## 13. Design decisions

| Decision | Reason | Cost |
| --- | --- | --- |
| Model extracts facts; code decides | Cent accuracy, fixed precedence, audit | Less model discretion |
| Re-run the engine at save | A model cannot save an altered result | Some duplicate work |
| Stage in memory, publish after verification | A failed run writes no decision; no pending file to be mistaken for one | A crash loses the proposal; the run must be repeated |
| One commit point plus a verification stamp | Interrupted writes are never reported as reviewed | A hard crash between writes needs manual recovery |
| Free lookup order, gated by state | Real agent loop with guaranteed evidence | Extra turns when evidence is missing |
| Digest plus host execution ledger | Digest detects changes; ledger records real external tool use | Depends on hook behaviour (V11) |
| Seven-key deliverable, separate internal record | Clean output contract | One disclosed companion key for escalations |
| Employee derived from claim | Privacy by construction | No general directory tool |
| Employee must exist at intake; canonical name stored | Every new claim maps to one directory record | A new employee must be added to the directory first; rejected claims are only reported, not kept |
| Files, keyword search, `unittest` | Simple and sufficient | Single user |
| One session per claim | Isolation and clear follow-ups | No cross-claim chat |
| Buffer follow-up text | Hard stops apply before display | No streaming |
| Supplements typed and confirmed in the CLI, no tool | The model cannot invent or alter them | One line per entry; no removal |
| Fork on every follow-up | Failed turns never enter later history | One transcript copy per turn; depends on V4 |
| No reconstruction fallback | A new session can never pass as a resumed one | A lost transcript means a new review |

## 14. Implementation increments

Each increment ends with passing tests.

1. `.gitignore` for `/inbox/` and `/outbox/` first, then pinned direct dependencies, models, money,
   storage, `submit`/`import`/`list`. (R1)
2. Records, policy index, ordered engine with sample and boundary tests. (R6)
3. Decision gate and reply validators. (R6)
4. In-process server; external inbox server; tool tests. (R4)
5. Hooks, execution ledger, configuration and SDK options. (R2, R5) Implemented
   offline. The first live run planned here was not performed and moves to
   increment 6.
6. Review command, visible trace, limits, failure handling and verified
   publication. Implemented and validated offline. **The first live run planned
   here was excluded by the request and has not happened**; it must still resolve
   V1 to V3, V6, V7, V11 and V13 to V21. R2 and R5 are not demonstrated until
   then. (R2, R5)
7. Sessions, chat, supplements and restart tests. (R3) Implemented offline; V4,
   V5, V9, V12 and V23 to V25 (implementation notes) need a live run.
8. Model and budget selection (V10); live sample/unseen/hostile runs; sanitized
   `results/` and `evidence/`; README and reflection.
