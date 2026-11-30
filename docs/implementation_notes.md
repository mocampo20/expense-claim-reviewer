# Implementation Notes

## Increment 1: claim intake (R1)

Scope: validate and save expense claims from a command line. No policy engine, MCP
server, agent or model call exists yet, and no API key is needed.

### Commands

Run from the project root with the virtual environment active.

```powershell
python -m expense_reviewer --help
python -m expense_reviewer submit              # interactive entry
python -m expense_reviewer import data/claims.json
python -m expense_reviewer list
python -m unittest discover -s tests -t .      # all tests
```

`--runtime-dir DIR`, given before the command, keeps `inbox/` and `outbox/` in
another directory. Tests always use a temporary one. Choose a directory outside the
repository or one that Git ignores: the rules cover only the default locations.

Exit codes: 0 success, 1 something was refused or unreadable, 2 wrong usage,
130 entry cancelled.

### Modules

| Module | Responsibility |
| --- | --- |
| `config.py` | Paths. |
| `money.py` | Exact amount validation, parsing and formatting. |
| `models.py` | `Claim` schema, ids, structural errors and review warnings. |
| `storage.py` | Safe paths, atomic creation, JSON reading, review status. |
| `cli.py` | `submit`, `import`, `list`. |

Pinned direct dependencies, all already installed: `claude-agent-sdk` 0.2.189
(unchanged), `mcp` 2.3.0 and `pydantic` 2.14.4. Only `pydantic` is used so far.

### Structural errors and warnings

| Refused (nothing saved) | Accepted with a warning |
| --- | --- |
| Missing or unknown field, wrong type, invalid id | Currency without an exchange rate |
| Non-finite, zero or negative amount; more than two decimals | Blank description |
| Invalid date; timestamp without a timezone | Imported expense date after the submission date |
| Blank employee, category, vendor or currency; text too long | |
| Employee not in the directory (see increment 1.1) | |
| Future expense date, in `submit` only | |

Warnings are shown at intake and are not stored; they can be recomputed from the
claim at any time.

### Design decisions

- **Text is kept exactly as imported**, including `submitted_at`, except the
  employee name (increment 1.1). `submit` trims typed answers and upper-cases the
  currency code.
- **Amounts never pass through float.** JSON is read with `parse_float=Decimal`, and
  amounts are written as JSON numbers with two decimals.
- **A new file never replaces an existing one.** Content goes to a temporary file,
  then is published with an operation that fails if the target exists (`os.rename`
  on Windows, a hard link elsewhere). This holds even if two processes race.
- **Locked files** (OneDrive) are retried for at most 0.75 s, then fail clearly.
- **Re-import compares field values**, so `10.5` and `10.50` are the same claim. A
  different claim with a used id is refused, and a corrupt file is never overwritten.
- **Batch import is per claim.** Valid claims are saved and invalid ones reported,
  with exit code 1. Repeating the import after a correction is safe.
- **An import needs `id` and `submitted_at`**; they are never invented. A missing
  `pre_approval` means none, because the field is optional.
- **Ambiguous JSON** (duplicate keys) is refused.
- **`list` prints no control or text-direction characters**, so claim text cannot
  manipulate the terminal. Validation messages omit field values.
- **Review status** is read from `outbox/<id>.json`: `not reviewed`,
  `reviewed: <decision>` or `decision unreadable`.

### Deviations from the architecture

1. `submit` does not offer to review: review belongs to a later increment.
2. `config.py` has no `.env` loader or model settings yet; nothing needs them.
3. Employee and currency names for warnings are read by a small helper in
   `storage.py`. `records.py` (increment 2) should take this over.
4. Added choices where the architecture is silent: limits of 200 characters for short
   text and 5,000 for the description, and at most 12 integer digits in an amount.
   These are technical bounds, not policy.
5. `os.replace` is not used yet, because claims are only ever created. It will be
   needed for decision files.

### Limitations

- "Future date" uses the UTC calendar day, so someone ahead of UTC may be refused
  an expense dated today during their first local hours.
- A submission timestamp without a timezone is refused instead of assuming UTC.
- `Z` and `+00:00` are different text, so re-importing with the other form conflicts.
- A crash during a write can leave a `.tmp` file, which every command ignores.
- There is no edit or delete command. Corrections will be amendments (R3).
- `list` trusts only the id and outcome of a decision file; full validation of
  decisions belongs to a later increment.
- The hard-link path used outside Windows has not been run.

### Test results

Run on 2026-11-30, Windows 11, Python 3.10.11, inside a Git checkout:

```text
Ran 81 tests
OK (skipped=1)
```

80 passed, 0 failed, 1 skipped. The skipped test creates a symbolic link, which
Windows does not permit for this user; other tests cover the same path check with
file names that escape the directory.

Additional manual checks:

- Six deliberate defects in a scratch copy (file replacement allowed, path check
  removed, float parsing, three decimals allowed, loose id match, unknown fields
  ignored) each made the tests fail, as intended.
- Import, repeated import, `submit` and `list` worked in an ignored folder inside
  the OneDrive-synchronized project; the folder was then removed.

## Increment 1.1: employee validation

`submit` and `import` accept only employees listed in `data/employees.json` and
store the directory's spelling. The rules are in section 4.1 of `architecture.md`.

- `storage.load_employee_directory` builds the lookup; `cli.py` applies it before
  generating an id or saving. `ClaimStore` and the `Claim` schema do not check it,
  so existing files stay readable.
- The employee warning was removed because intake can no longer produce it. An
  unavailable `fx_rates.json` still only warns.
- A structurally invalid import is reported for its structural errors; the
  directory check follows once those are fixed.

### Limitations

- Claims saved earlier are not checked, flagged by `list` or migrated.
- Re-importing a claim saved earlier with a non-canonical spelling is refused as
  "different content", because the canonical name differs from the stored one.
- Matching handles case and whitespace only: no aliases, initials, reordered names
  or Unicode normalization of composed and decomposed accents.
- This checks that the employee exists, not that the person entering the claim is
  that employee. `employee_id` is not stored.
- Rejected claims are printed, not saved to a rejection file.

### Test results

Run on 2026-11-30 in the same environment: 90 tests, 89 passed, 0 failed,
1 skipped (the symbolic-link test described above).

## Increment 2: policy engine (R6)

No CLI command, MCP server, agent or model call was added. The engine is a Python
function that takes facts prepared elsewhere:

```python
records = load_records(Paths())
facts = parse_facts(data)                  # structured reading of the claim text
result = evaluate(claim, facts, records)   # an Evaluation
```

| Module | Responsibility |
| --- | --- |
| `records.py` | Read-only employees, past claims and FX rates; only needed fields. |
| `policy_index.py` | The seven articles and keyword search, for later tools. |
| `engine.py` | Fact validation, the ordered checks and amounts. |
| `models.py` | Adds `Facts` and `Evaluation`; the latter enforces invariants. |
| `money.py` | Adds decimal-string parsing, half-up rounding and conversion. |

The EX-200 citation strategy is in section 6 of `architecture.md`, and
interpretations (including new C18 to C23) are in section 9.

### Design decisions

- **Rules are written in Python.** `policy_index.py` is not used by the engine. A
  test checks that the main figures still appear in the articles.
- **Everything is lazy.** A conversion or lookup happens only inside a running
  check, so a prohibited claim reads no record or rate.
- **Fact validation runs first** and is not a policy check: quotes must occur
  verbatim in the description, vendor or category; amounts, nights and attendees
  must reconcile. A failure raises `FactsError`; it never produces a decision.
- **Within step 5**, the over-USD 1,000 equipment rejection is tested first (A3);
  otherwise every missing item is collected.
- **Calculation lines exist only if step 6 ran.** A step 7 escalation keeps them and
  `reimbursable_amount_usd`, with an approved amount of zero.

### Deviations from the architecture

1. `evaluate` has no `amendments` argument yet (increment 7), so the digest covers
   the claim only.
2. The EX-200 "reference-only" annotation was removed, as it ran later checks.
   Four sample claims therefore cite EX-200 where the earlier table did not.
3. The warning about other pending inbox claims (B5) is not implemented: the engine
   reads `past_claims.json` only.
4. Intake still reads employee names and currencies through `storage.py`, so its
   behaviour is unchanged. `records.py` reuses the same name lookup.

### Limitations

- **A wrong fact gives a consistently wrong decision.** A prohibited item classed as
  `other` would be paid at actual cost, with only a reviewer warning. Quote and sum
  checks cannot detect a misread kind or detail.
- The sample facts were prepared by hand, with the policy known. They test the
  engine, not extraction; no model has produced facts yet.
- Keyword tripwires, forced injection patterns, the save gate and reply validation
  belong to increment 3. `injection_attempt` is currently set only from
  `injection_quote`, and `tripwire_notes` are only quote-checked.
- A meal split into several items would get the limit more than once. Items with the
  same or no meal date only raise a warning.
- An item with an unknown amount and no category receipt rule is not also asked for
  a receipt until its amount is known.
- Pre-approval reuse cannot be tracked, and the receipt itself is never inspected.
- `reply_requirements` and `missing_items` include the facts' item descriptions,
  which are untrusted text for the later reply validator.

### Test results

Run on 2026-11-30, Windows 11, Python 3.10.11: 192 tests (90 earlier, 102 new),
191 passed, 0 failed, 1 skipped (the symbolic-link test described above). No API
call was made and no dependency was installed.

In a scratch copy, ten deliberate engine defects were planted one at a time
(check order, short circuit, deadline, receipt, split and monthly-cap boundaries,
final clamp, EX-200 citation, software rejection, pre-approval type). The engine
tests failed for every one.

## Increment 3: save gate (R6)

No CLI command, MCP server, agent or model call was added.

```python
gate = SaveGate(paths)
saved = gate.save(
    claim_id,            # host: the claim the session is bound to
    facts,               # host: facts used for the latest evaluation
    evaluation,          # host: that Evaluation
    proposal,            # untrusted: normally the model's save_decision input
    expected_revision=gate.current_revision(claim_id),  # host
)                        # raises GateError(code, messages); nothing is saved
```

The later `save_decision` tool must pass only `proposal` from the model. In real
use, `expected_revision` should be read when the review starts, not just before
saving.

| Module | Responsibility |
| --- | --- |
| `save_gate.py` | Reload claim and records, re-evaluate, run the checks, persist. |
| `validators.py` | Pure checks: agreement, invariants, tripwires, injection, reply. |
| `storage.py` | Adds `DecisionStore` and atomic replacement. |
| `models.py` | Adds `DecisionProposal` and `Deliverable`. |

### Decision rules

- The proposal has exactly the seven fields, `evaluation_id` and, for an
  escalation, `escalation_reason`. The amount is a decimal string.
- The claim id must match the bound claim. The claim digest must match the stored
  claim, the proposal must cite the recorded evaluation, and a fresh evaluation
  must have the same identifier. That identifier covers claim, facts and result.
- Decision, amount, target, reason, flags and references must equal the fresh
  result. Flags and references may be in any order but not repeated.
- Separate invariants limit an approval to the converted claim, give every other
  decision zero, and allow only rejection if the facts hold a prohibited item.
- Everything written to the outbox, except the reply, comes from the fresh result.

### Reply rules

Deterministic and exact: first name on the first line; `Finance Operations` as the
last line; no invisible characters; every missing item in the evaluation's
wording; own duplicate id and prohibited item names; the approved amount as a USD
figure; every figure with a currency, or with two decimals, is a known one.

Word matching only, standing in for meaning: payment, approval and accusation
wording; other people; internal terms; keywords for the reason, each reduction and
the next step. These cannot show that a reply is accurate, clear, polite or free
of a hard-stop violation. A person must still read it.

### Design decisions

- **The escalation reason must equal the engine's**, so no free text can enter it.
- **All reply problems are returned together.** Decision checks stop at the first
  failing group.
- **Reply messages do not repeat matched text**, such as another person's name.
- **Policy figures may be quoted** in a reply; they are read from the engine.
- **One engine input change:** facts may now quote the `pre_approval` field.
  Without it, hostile text found only there could never be quoted and flagged. No
  rule or amount changed.

### Deviations from the architecture

1. The orchestration is in `save_gate.py`, so `validators.py` stays pure.
2. Evidence preconditions, the execution ledger, `SAVE_LIMIT` and the read-article
   requirement are not implemented (increments 4 to 6).
3. The review record has no session id, model, cost or amendments yet.
4. Follow-up answer screening is not wired up; `check_hard_stops` is ready for it.
   It does not check amounts, which need `check_reply_money`.

### Limitations

- **Provenance is not proven.** Whoever supplies facts and a matching evaluation is
  trusted. The identifier detects change; anyone can compute it.
- **A wrong fact still gives a wrong decision.** A tripwire note can explain away a
  real prohibited item, leaving only a reviewer warning. Any claim quote satisfies
  `injection_quote`; its relevance is not checked. Both pattern lists are English
  and narrow.
- **Paraphrases pass the reply rules.** A probe of ten unlisted harmful sentences
  found all ten accepted. Two forms ("We are paying this now", "Approval granted")
  were then added. Still accepted: "Your money is coming", "Consider it settled;
  the cash lands in a few days", "Finance has already settled this with you", "Your
  claim is good to go", "We doubt your account is truthful", "These numbers look
  made up", a manager's name, and "five hundred dollars". Twelve harmless sentences
  were all accepted, but other legitimate wording may be refused.
- **A figure is checked, not its meaning.** The claimed amount could be presented
  as the recommendation in a reply that also states the right one.
- Names are matched from the employee directory and past claims only. A capitalised
  word equal to another employee's name part is refused even if it means something
  else.
- Missing items must be quoted verbatim, which can read stiffly. They contain item
  descriptions from the facts; one that breaks a reply rule blocks the save until
  the facts are reworded.
- A crash between the record and deliverable writes blocks later saves for that
  claim. There is no repair command: a person must inspect both files and remove the
  unmatched newest record.
- Changing reference data does not revisit decisions already saved. `list` still
  does not verify a decision against its record.
- Anyone who can edit local files can bypass the gate or alter records.

### Test results

Run on 2026-11-30, Windows 11, Python 3.10.11: 277 tests (192 earlier, 85 new),
276 passed, 0 failed, 1 skipped (the symbolic-link test). The redirected-folder
test uses a junction and did run. No API call was made and no dependency was
installed.

In a scratch copy, 22 deliberate defects in the gate, validators and decision
storage were planted one at a time; the new tests failed for every one. This was
run before the last two reply patterns were added. The replies and facts used in
tests were written by hand with the rules known; no model has produced either.

## Increment 4: MCP servers (R4)

No agent loop, review command, hook or model call was added.

| Module | Responsibility |
| --- | --- |
| `inbox_server.py` | External stdio server with one tool, `read_claim`; its launch settings. |
| `review_server.py` | In-process server with eight tools, built per review. |
| `review_context.py` | Claim and employee binding, execution ledger, limits. |
| `tool_errors.py` | The shared error envelope. |

```python
context = ReviewContext.start(paths, claim_id)      # captures the revision
review = build_review_server(context)               # mcp_servers["review"]
inbox = stdio_config(paths, claim_id)               # mcp_servers["inbox"]
context.record_inbox_result(text, is_error=False)   # later: from a hook
```

Verified against `claude-agent-sdk` 0.2.189 (`tool`, `create_sdk_mcp_server`,
`ToolAnnotations`) and `mcp` 2.3.0 (`MCPServer`, `ToolError`, `Client`,
`ClientSession`, `stdio_client`). No dependency was installed or changed.

Changes to earlier code, made so that the tools reuse it:

- `engine.py`: `cited_reference`, `same_vendor_same_day`, `find_duplicates` and
  `past_amounts_usd` are public functions that the engine itself calls. No rule
  or amount changed.
- `storage.py`: `DecisionStore.load_current` reads the current decision.
- `save_gate.py`: optional `host_warnings` are added to the reviewer warnings.

### Evidence and limits

| To call | The ledger must show, in this review |
| --- | --- |
| `evaluate_claim` | `read_claim` of the current digest; EX-200 and one of EX-201 to EX-206; employee record and related claims for the current claim content |
| `save_decision` | The same, again; every article in the evaluation's `policy_refs`; the latest recorded evaluation |

- This is **host-level evidence**: a handler succeeded, or the host accepted a
  `read_claim` result matching the disk. It does not show that the SDK
  conversation made or saw the call.
- **Nothing connects `record_inbox_result` to the SDK yet.** Until the hook
  exists, a live agent could not evaluate or save.
- Limits: 4 successful evaluations; 5 rejected saves; 1 successful save. A
  rejected save is any failed call that reaches the handler, except
  `SAVE_LIMIT`. The one-successful-save rule makes explicit what the fixed
  expected revision already implies.

### Choices and deviations

1. `review_warnings` are withheld from `evaluate_claim` and `get_saved_decision`.
   Section 5.7 says the whole Evaluation, but one warning reveals that another
   approval exists (B6).
2. A warning is saved for the reviewer when item kinds or amounts change between
   evaluations (section 7.1).
3. The ledger and evaluations are in memory, not in `sessions/<claim_id>.json`.
4. `find_related_claims` also returns `total_includes_this_claim` and `warnings`.
5. The inbox server receives the runtime directory, not the inbox path, so that a
   redirected inbox can be refused.
6. SDK schema rejections do not use the error envelope (section 5).
7. `evaluate_claim` runs the injection and tripwire checks, as section 7 asked.

### Not verifiable without a live agent

| Item | Open question |
| --- | --- |
| V1, V2 | Are the tools directly visible, and do the qualified names work in `allowed_tools`? |
| V6 | Does the Claude CLI launch the stdio server on Windows with these settings? |
| V7, V11 | Which hook fires for an error, what does the result look like, and does it fire before the next call? `record_inbox_result` takes plain text and an error flag so that a hook adapter can supply them. |
| Security | Does the blank `ANTHROPIC_API_KEY` override what the stdio server inherits? Only the configured value is tested. |
| Schemas | Do the CLI and API accept the nested `facts` schema (nullable type lists), and can a model fill it in reliably? |
| Behaviour | Can a model recover from the errors, given the SDK-worded schema rejections too? |

Local tests use a real MCP handshake: over stdio pipes to a subprocess for
`inbox`, and over an in-memory connection for `review`. One test also uses the
SDK's private control bridge, the route CLI messages take; it may break on an SDK
upgrade.

### Open risks

| Risk | State after this increment |
| --- | --- |
| Incorrect fact classification | **Open.** A misread kind or detail still gives a consistently wrong decision; a tripwire note can explain away a real prohibited item. New: a reviewer warning when classifications change within one review. It does not catch a first answer that is wrong. |
| Meal cap duplication | **Open, unchanged.** One meal split into several items gets the limit more than once. Only a reviewer warning, which the model does not see. |
| Injection detection | **Open.** Narrow English patterns; any claim quote satisfies `injection_quote`. Now also applied at evaluation. Claim text still reaches the model; vendor names, item descriptions and evaluation text in other tool results carry no untrusted notice. |
| Reply validation | **Open, unchanged.** Paraphrased hard-stop violations pass (increment 3). A person must read every reply. Follow-up screening is not wired up. |
| Interrupted persistence | **Open, unchanged.** A crash between the two writes blocks the claim: a new review cannot start (`DECISION_INCONSISTENT`) and there is no repair command. |

Other limitations:

- Limits belong to one `ReviewContext`. A new one starts with new budgets, so the
  later orchestrator must control how often it creates them. A cumulative cost
  limit does not exist yet.
- Failed evaluations and SDK schema rejections are not counted; only the future
  turn limit will bound them.
- Reference data changed during a review does not make earlier lookups stale. The
  save gate notices only if the evaluation result changes.
- Evidence shows that a lookup ran, not that the model understood it.
- The employee binding compares the name stored in the claim.
- A hard link placed in the inbox cannot be detected; the claim id must still match.
- Handlers do file work synchronously, so a locked file briefly blocks the event
  loop.
- Ledger protection is against the model and claim text, not against other code in
  the process or anyone who can edit local files.
- Amendments, `record_claim_update`, hooks, SDK options, sessions and the review
  command are not implemented.

### Test results

Run on 2026-11-30, Windows 11, Python 3.10.11: 356 tests (277 earlier, 79 new),
355 passed, 0 failed, 1 skipped (the symbolic-link test). The redirected-inbox
test uses a junction and did run. No API call was made.

In a scratch copy, 20 safeguards in the two servers and the review context were
disabled one at a time; the new tests failed for every one. Facts and replies were
written by hand with the rules known.

Run the server tests alone, without an API key:

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_inbox_server -v
.\.venv\Scripts\python.exe -m unittest tests.test_review_server tests.test_review_workflow -v
```

## Increment 5: SDK options, hooks, audit and run verification (R2, R5)

No agent loop, review command, saved session or live request was added. The CLI
was never started: `claude.exe` was only read, to look for variable names and how
it builds a stdio server's environment.

| Module | Responsibility |
| --- | --- |
| `config.py` | Adds required settings, the `.env` reader and refused variables. |
| `agent.py` | Builds and re-validates `ClaudeAgentOptions`. Starts nothing. |
| `hooks.py` | `PreToolUse` guard and attempt log, result hooks, evidence adapter. |
| `audit.py` | Sanitized `logs/audit/<claim_id>.jsonl`. |
| `sdk_evidence.py` | `init` check and cross-check of a finished run. |
| `prompts.py` | The short system prompt. |

```python
settings = load_settings(os.environ)            # ConfigError if unsafe
context = ReviewContext.start(paths, claim_id)
hooks = ReviewHooks(context)
options = build_options(settings, hooks)        # both servers, nine tools
monitor = RunMonitor(hooks, settings)
# Increment 6: stop if monitor.observe(message) returns anything; after the
# ResultMessage, the claim is reviewed only if monitor.verify().reviewed.
```

Changes to earlier code:

- `review_context.py` and `review_server.py`: ledger entries keep `output_digest`.
  `review_server.py` also exports `CLAIM_TOOL_NAMES`.
- `inbox_server.py`: the launch settings blank every refused variable besides the
  API key, and the server drops unneeded variables at startup. One existing test
  was updated to require the larger exact set, still all blank.
- `storage.py`: the link-safety helper is now `contained_directory`, shared with
  the audit log; adds `append_line`.

No evidence precondition, limit, gate rule or policy rule was relaxed. No
dependency was installed or changed.

Verified against `claude-agent-sdk` 0.2.189: `ClaudeAgentOptions`, `HookMatcher`,
the three tool hook input types, `PreToolUseHookSpecificOutput`, the message and
content block types, `ClaudeSDKClient` and `Transport`.

### Choices and deviations

1. The guard counts each denied `save_decision` toward the save limit. Otherwise
   moving a reply check into the hook would have allowed unlimited retries.
2. After any integrity problem, the guard denies every further call.
3. A failure event for a call the guard never saw or had denied is only logged: a
   CLI may report calls it refused itself.
4. `RunReport` distinguishes `verified` (the accounts agree) from `reviewed` (also
   saved).
5. A non-empty working directory stops startup.
6. The first live run listed under increment 5 was excluded by the request.

### Limitations

- **Everything about the CLI is unverified** (V1 to V3, V6, V7, V11, V13 to V18).
  The strict matching may fail a legitimate first live run; that fails closed.
- A transformed, truncated or differently shaped tool result, a rewritten input or
  an unexpected `init` value will make a run unverified.
- Verification happens after the tools ran. A failed run can leave a saved
  decision in the outbox, which `list` shows as reviewed. Only the audit log
  records the verdict, and no command reads it.
- If the audit log fails after a handler ran, its ledger entry remains. The run
  fails and later calls are denied, but the earlier action is not undone.
- `max_budget_usd` is enforced by the CLI from its own estimate and may be
  overshot by the turn in progress. The check afterwards detects, not prevents.
- No wall-clock timeout and no cumulative cost limit exist yet.
- The CLI inherits the whole parent environment apart from the refused variables.
  Unrelated secrets in it are visible to the CLI process. Managed (administrator)
  settings are not disabled by `setting_sources=[]`.
- The stdio server still receives what the CLI passes it before dropping it.
- The refused-variable list names known switches only.
- A model-chosen tool name that looks like an identifier is logged as sent.
- The audit log is not tamper-evident, rotated or locked across processes, and it
  holds claim ids.
- `disallowed_tools` names known built-ins; `tools=[]` is the real control.
- Two tests use private SDK code: the command-line builder and, from increment 4,
  the MCP bridge. An SDK upgrade may break them.
- The increment 4 open risks (fact classification, meal cap duplication,
  injection detection, reply validation, interrupted persistence) are **all
  unchanged**. The hard-stop check in the guard is the same word matching.

### Test results

Run on 2026-11-30, Windows 11, Python 3.10.11:
`python -m unittest discover -s tests -v` ran 462 tests (356 earlier, 106 new):
461 passed, 0 failed, 1 skipped (the symbolic-link test). Junction tests ran. No
API call was made and no real key was used.

| File | Kind |
| --- | --- |
| `test_agent_config.py` | Real settings and options; real SDK command-line builder (not started); real stdio server. |
| `test_hooks.py` | **Synthetic** hook events against the real context, tools and audit log. |
| `test_sdk_evidence.py` | **Synthetic** SDK messages and hook events (mocked CLI). |
| `test_sdk_protocol.py` | **Real SDK protocol code with a fake CLI**, including one whole review with the real stdio inbox server. |

None of these is a live test. In a scratch copy, 20 safeguards were disabled one
at a time and the matching test module failed for every one.

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_agent_config tests.test_hooks -v
.\.venv\Scripts\python.exe -m unittest tests.test_sdk_evidence tests.test_sdk_protocol -v
```

## Increment 6: agent loop, review command and verified publication (R2, R5)

**Offline only.** The bundled CLI was never started (its binary was only searched
for strings), no model was called, no real key was used and nothing was installed.
No test result here shows that a live review works.

| Module | Change |
| --- | --- |
| `agent.py` | `run_review`, `check_configuration`, outcomes, usage, cancellation. Two retry switches and a discarding `stderr` callback in the options. |
| `trace.py` (new) | Sanitized live tool trace. |
| `review_cli.py` (new) | `review CLAIM_ID [--check]`, exit codes, Ctrl+C. |
| `terminal.py` (new) | `safe_text`, moved from `cli.py`. |
| `cli.py` | The `review` command; the SDK is imported only when it is used. |
| `save_gate.py` | `check` (writes nothing) and `publish` (needs a `RunVerification`). `save` now requires a verification too. |
| `review_context.py` | Holds the pending decision; `publish` is bound to the session and works once; one run per context. |
| `review_server.py` | `save_decision` stages only; `get_saved_decision` refuses pending and unverified decisions. |
| `storage.py` | `list` needs a matching, stamped record; a failure after the commit keeps the record. |
| `sdk_evidence.py` | `RunReport.publishable` and `verification()`; exposes the result message and API error categories; aborted or deferred results fail. |
| `hooks.py`, `audit.py` | `halt`; events `halted`, `published`, `publish_failed`. |
| `config.py`, `.env.example` | Required `REVIEW_TIMEOUT_SECONDS`. |
| `prompts.py` | Fuller system prompt (preconditions, not a fixed order) and the one user prompt. |
| `requirements.txt` | Pins `anyio` 4.16.0, already installed with the SDK and now imported directly. |

The persistence design and its crash limits are in `architecture.md` section 4.3;
the loop and limits in section 4.5.

SDK interfaces used, read in the installed 0.2.189 source:
`ClaudeSDKClient` (`connect`, `query`, `receive_response`, `interrupt`,
`disconnect`, custom `transport`), `ClaudeAgentOptions.stderr`, `Transport`,
`ResultMessage` (`subtype`, `is_error`, `terminal_reason`, `api_error_status`,
`total_cost_usd`, `usage`, `num_turns`, durations, `deferred_tool_use`),
`AssistantMessage.error`, `ProcessError` and `ResultError`. Why an anyio cancel
scope: the SDK's shielded cleanup is documented as unprotected against
`asyncio.wait_for` and bare task cancellation.

### Changes to earlier behaviour and tests

- A successful `save_decision` returns `accepted`, not `saved`, and writes nothing.
- `ReviewContext.saved`/`mark_saved` are now `pending`/`published`/`stage`/
  `publish`; `RunReport.saved`/`reviewed` are now `proposed`/`publishable`.
- A decision file without a matching stamped record is no longer listed as
  reviewed (it was, if it only looked like a decision).
- A redirected outbox or sessions folder is now refused when the existing decision
  is looked up (`DECISION_UNREADABLE`, previously `WRITE_FAILED`).
- Existing tests were updated for these changes. The tool-level write-failure
  test became a publication-level one. No gate rule, limit, evidence precondition
  or policy rule was relaxed.

### Offline validation

PowerShell, from the project root. The key below is a placeholder that
authenticates nothing; `--check` cannot make a request.

```powershell
$env:ANTHROPIC_API_KEY = "placeholder-not-a-real-key"
$env:REVIEW_MODEL = "claude-placeholder-model"
$env:REVIEW_MAX_TURNS = "20"
$env:REVIEW_MAX_BUDGET_USD = "1.00"
$env:REVIEW_TIMEOUT_SECONDS = "300"
.\.venv\Scripts\python.exe -m expense_reviewer review CLM-3001 --check
Remove-Item Env:ANTHROPIC_API_KEY, Env:REVIEW_MODEL, Env:REVIEW_MAX_TURNS, Env:REVIEW_MAX_BUDGET_USD, Env:REVIEW_TIMEOUT_SECONDS

.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m unittest tests.test_agent_loop tests.test_publication tests.test_review_cli -v
```

**Never run `review` without `--check` with a placeholder key**: it starts the CLI
and attempts a request.

### First live review (proposed, not executed)

Prerequisites: a real API key and a chosen model in `.env`, and agreement to the
cost. Run it from a plain PowerShell window, not from a Claude Code terminal,
whose `CLAUDE_*` variables the CLI would inherit. Use a separate runtime folder:

```powershell
.\.venv\Scripts\python.exe -m expense_reviewer --runtime-dir "$env:TEMP\expense-live" import data\claims.json
.\.venv\Scripts\python.exe -m expense_reviewer --runtime-dir "$env:TEMP\expense-live" review CLM-3001 --check
.\.venv\Scripts\python.exe -m expense_reviewer --runtime-dir "$env:TEMP\expense-live" review CLM-3001
```

Suggested trial limits: 20 turns, USD 0.50, 300 seconds; these are guesses, not
measurements. The matching is strict, so a first run may well end unverified. It
still costs money. Read the codes and the audit log, change only an expectation
shown to be wrong, and never drop a check. CLI stderr is discarded, so a startup
failure shows only its error type and exit code.

### Limitations

- **Everything about the CLI and model is unverified** (V1 to V3, V6, V7, V11,
  V13 to V21), including whether retries are really off.
- The host does not count turns itself. The budget is the CLI's estimate and can
  be overshot by the request in progress. Failed, cancelled and timed-out runs
  may still be billed, possibly without reported usage.
- No cumulative cost limit and no lock per claim: two simultaneous reviews of one
  claim can both be billed; only one can publish.
- The time limit cannot interrupt a synchronous tool handler or a locked-file
  wait. Winding down and disconnecting add up to about 25 seconds.
- If cancellation lands while the SDK is still spawning the CLI, its `connect` may
  not close that process; the SDK's exit handler is then the only cleanup (read in
  the source, not reproduced).
- On Windows, Ctrl+C also reaches the CLI child processes. A second Ctrl+C forces
  an exit and may leave a process behind. Real console Ctrl+C was not tested;
  tests raise the signal in-process.
- Hard-crash recovery is manual (section 4.3). One test kills a real process
  between the writes; power loss was not tested.
- The verification stamp and records are protection against failed runs, not
  against someone who edits local files. `RunVerification` is trusted host code.
- Verification shows that three accounts agree, not that the model read or
  understood anything.
- The CLI still inherits unrelated environment variables.
- The tests use private SDK code (command builder, MCP bridge, transport class);
  an SDK upgrade may break them.
- Open backlog, **unchanged**: fact classification, meal cap duplication,
  injection detection and reply validation. Interrupted persistence is narrowed to
  the hard-crash case above. A person must still read every claim and reply.

### Test results

Run on 2026-11-30, Windows 11, Python 3.10.11:
`python -m unittest discover -s tests -v` ran 557 tests (462 earlier, 95
more): 556 passed, 0 failed, 1 skipped (the symbolic-link test).

| File | Kind |
| --- | --- |
| `test_agent_loop.py` | **Real loop and SDK protocol code with a scripted fake CLI**; one run uses the real stdio inbox server. |
| `test_review_cli.py` | The command with `--check`, or with the fake CLI. The tests make starting the real CLI fail. |
| `test_publication.py` | Staging, publication and interrupted writes, including a killed process. No SDK client. |
| Earlier SDK tests | Synthetic events, or the real protocol code with a fake CLI. |

None is a live test. In a scratch copy, 20 safeguards were disabled one at a time,
each against a focused subset: 19 were caught at once. The last cancellation check
before publication survived; a test was added for it, and the same mutation was
then caught.

## Live integration fix: `INIT_PLUGINS_PRESENT` (prompt #009.1)

### What happened

The first live attempt (run by the user) ended at `init`: no tool call, no
decision, and the SDK reported zero API time, tokens and cost. Authentication and
model availability are still unknown. The plugin entries were not recorded.

`RUN_STOPPED` and `RUN_DID_NOT_SUCCEED` follow from the rejected `init`. This is
the code path in `agent.run_review`, reproduced with the fake CLI: the loop stops
reading, records `RUN_STOPPED` and interrupts, and the CLI's closing result is not
a success. For the same reason the console headline reads "the SDK, the CLI or
the API reported a failure", although our check caused the stop. The headline is
unchanged. `INIT_PLUGINS_PRESENT` was the only `INIT_` code, so the other `init`
expectations matched in that run.

### Cause: strongly supported, not yet confirmed by a run

From a static read of the bundled CLI 2.1.332, which was not executed. It is
minified code, so this is our reading of it:

- `init.plugins` lists every enabled plugin as `{name, path, source, version?}`.
- The CLI registers plugins built into the binary, also for the `sdk-py` entry
  point. The loader adds them to the same list.
- A built-in is on if it reports itself available and
  `enabledPlugins["<name>@builtin"]`, else its own default, else `true`, says so.
- At least `cc-plugin-privacy` and `cc-plugin-agents-md` are gated by feature
  values that default to on.
- None of this needs user configuration. `--setting-sources=` (which the SDK does
  send for `setting_sources=[]`) leaves out user, project and local settings.
  `--settings` and managed policy are always read. `plugins=[]` only means that no
  `--plugin-dir` is added.

So the check expected something this CLI would not report with our options, and
the fake CLI's `plugins: []` was an assumption of ours. **Not ruled out:** a
plugin from managed settings, from the inherited environment (several
`CLAUDE_CODE_*PLUGIN*` names occur in the binary), or one synced or installed in
some other way. The comparison itself works as intended. The SDK's declared type
also describes a list of loaded plugins.

### Correction

`agent.CLI_SETTINGS` is passed as `ClaudeAgentOptions.settings`. It holds only
`enabledPlugins`, with `false` for 13 of the 15 names in the CLI's built-in list.
`cc-plugin-sec-default` and `cc-plugin-hipaa-default` are controlled by managed
policy and are not included. `validate_options` now requires exactly this string
(before: no settings at all).

- `check_init` is unchanged: anything but an empty list still fails. If the
  setting has no effect or a name is missing, nothing is published.
- The setting can only turn things off. It grants no tool, permission or hook,
  and affects only the CLI this application starts.
- Some of these plugins would have run code inside the CLI: the names and
  descriptions cover tool-call hooks, telemetry and loading `AGENTS.md` files.
  Turning them off is preferable to accepting them. `cc-plugin-privacy` is a
  protective hook (it refuses calls that send the account's email address); our
  agent has no shell or web tool.

### Diagnostics

When `plugins` is rejected, the console now prints `Init diagnostic:` lines: the
field's type, the number of entries (at most 20 listed), and for each either an id
of the form `letters-and-hyphens@builtin` or only its origin. Paths, versions,
other plugin names and other values are never shown. The lines are not written to
the audit log and have no part in the verdict.

### One test change for safety

`test_in_a_separate_process` redirected `.env` only in the test process. Its child
parsed the project's `.env`, although fake environment variables overrode every
value and `--check` cannot start a run. This did not matter before a real `.env`
existed. The child now points `ENV_FILE` at a missing file. During this fix, one
run of the focused tests happened before the change, so the file was parsed in
that child's memory once; nothing from it was printed, logged or sent.

### Manual check without cost (proposed, not executed)

A made-up key in the environment takes precedence over `.env`. The CLI reports
`init` before the API can accept or refuse a request, and a refused key cannot be
billed. The run does contact the API, with the system prompt, tool definitions and
claim id; no claim content is read unless a model answers. This is the one case
for overriding the advice above about placeholder keys, and it is the user's
decision. Use a new PowerShell window:

```powershell
$env:ANTHROPIC_API_KEY = "sk-ant-api03-FAKE-DIAGNOSTIC-NOT-A-KEY"
if ($env:ANTHROPIC_API_KEY -like "*FAKE-DIAGNOSTIC*") {
    .\.venv\Scripts\python.exe -m expense_reviewer --runtime-dir "$env:TEMP\expense-live" review CLM-3001
}
Remove-Item Env:ANTHROPIC_API_KEY
```

- No `INIT_` code, then `API error: authentication_failed` or HTTP 401: the fix
  works up to authentication. (The exact wording is not verified.)
- `INIT_PLUGINS_PRESENT`: keep the `Init diagnostic:` lines. Nothing else is
  needed to continue the investigation.
- Another `INIT_` code: a different expectation, possibly affected by the made-up
  key. Keep the codes.

A live review with the real key is still needed to learn anything beyond `init`.

### Test results

Run on 2026-11-30, Windows 11, Python 3.10.11:
`python -m unittest discover -s tests -v` ran 567 tests (557 earlier, 10 more):
566 passed, 0 failed, 1 skipped (the symbolic-link test).

New tests cover the passed settings and their validation, the disable list against
the bundled binary's own list (read, not run), rejection of unexpected `plugins`
values, the diagnostic and what it withholds, and a rejected `init` through the
command with the fake CLI. All plugin entries are **synthetic**. No test shows
that the real CLI honours the setting.

In a scratch copy without `.env`, 12 safeguards of this change and the exact tool
list were disabled one at a time against three test modules: 12 of 12 were
detected, and the unmutated copy passed. A first attempt timed out because the
new command test waited for the full time limit when the plugin check was gone;
the test now sets a 15-second limit.

No live model request or CLI execution was made while preparing this fix.

## Increment 7: persistent sessions and follow-ups (R3)

Implemented and tested **offline only**. No live review or chat was run, so a
genuine live resume has not been shown and R3 is not yet demonstrated. Design:
architecture sections 5.10 and 8.

### Integration evidence supplied by the user (not run in this increment)

The user reports a first real review of CLM-3001: approve, USD 198.00, EX-201, no
flags, no escalation, revision 1, session
`7f4ddb4a-1ae7-4d6e-a316-fae064b49002`, 11 turns, 10 tool calls, 20,331 ms,
estimated USD 0.0577. Both MCP servers worked, the model recovered from rejected
proposals and publication was verified. The user inspected the JSON and `list`.

### Can that review be resumed?

It saved no session record, but nothing essential is missing. Its files are still
in `%TEMP%\expense-live`. A **read-only** check during this increment (no client,
no request, a made-up key, no file changed, no record written) read its review
record and transcript:

- The record's session id, model (`claude-sonnet-5-5`), 11 turns and cost
  USD 0.0577195 agree with the report.
- The real CLI transcript is where the application derives it, and passes every
  transcript check, including "begins with this claim's review prompt".
- The adoption preconditions pass.

So `chat --adopt-review-session` can build the record from existing data. SDK and
CLI versions stay empty, and the transcript's digest at the time of the run is
unknown. **Whether the CLI can resume it is unverified.** `%TEMP%` may be cleaned
at any time. The folder cannot be moved: the CLI keys transcripts by directory.

### Modules

| Module | Change |
| --- | --- |
| `sessions.py` (new) | Session records, transcript checks, resume preconditions, adoption, commit |
| `chat_cli.py` (new) | `chat`, `/add` confirmation, turn output |
| `agent.py` | `resume` options, shared connection code, `run_follow_up`, two statuses |
| `review_context.py`, `hooks.py`, `review_server.py` | Turn mode; question turns cannot evaluate or save |
| `models.py`, `storage.py` | `Supplement` and its store; a loaded claim carries them |
| `engine.py`, `validators.py` | Supplements are quotable, screened claim text; digest covers them |
| `inbox_server.py`, `save_gate.py` | Labelled amendments; provenance and warning in the record |
| `prompts.py`, `audit.py`, `config.py`, `cli.py`, `review_cli.py` | Follow-up prompts, four audit events, paths, command, exit codes 11 and 12 |

No new dependency, tool or allow-list entry. `data/` is unchanged. Without
supplements the claim digest is unchanged, so earlier decisions still match.

### Using it

```powershell
python -m expense_reviewer chat CLM-3001 --check   # offline
python -m expense_reviewer chat CLM-3001           # live: costs money
```

```text
chat> Which policy was applied?                    live; changes nothing
chat> /add The two guests were ... to discuss ...  offline; shows the text, asks "yes"
chat> /reevaluate                                  live; may publish revision N+1
chat> /status                                      offline
chat> /exit
```

`/reevaluate` is accepted only if the claim holds information the current decision
was not made with. A failed one can be run again by hand. An argument without new
information changes nothing. The exit code is that of the last live turn.

### Choices and deviations from the architecture

- **Fork per turn** instead of resuming in place, so that failed turns never reach
  later history. The session id therefore changes with every successful turn;
  `origin_session_id` and the turn list keep the chain.
- **No `record_claim_update` tool.** `/add` is a host command, so the model cannot
  invent or reword information. Nothing is parsed from it, and unlike the earlier
  design it can never set `receipt` to attached.
- **No ledger persistence and no reconstruction fallback.**
- **No corrective retry** of a withheld answer.
- The follow-up system prompt differs from the review's.

### Limitations

- A supplement cannot resolve everything. A missing receipt stays missing; the
  claim's `pre_approval` field cannot be replaced; a second id in free text means
  none is assumed; a blank original description is still `needs_info`. There is no
  way to attach a receipt: that needs a new claim.
- Where a gap is about something the claimant says (attendees, purpose), an
  unverified statement can change the decision, as the original description could.
  Only the reviewer warning and the finance reviewer guard against a false one.
- Supplements cannot be edited or removed. After a failed reevaluation the claim
  has newer information than its decision; `chat` says so, `list` does not.
- Answers are screened for wording only. Amounts and reasons in them may be wrong;
  the saved decision printed below is the record. Harmless wording may be withheld.
- An answer may come from conversation memory without a new lookup.
- Failed forks and old transcripts stay on disk; nothing deletes them. A rollback
  does not undo an API request or its cost.
- No cumulative cost ceiling. Limits apply per turn, and the session's cost figure
  is a sum of SDK estimates that may count twice (V5).
- A new `review` replaces the claim's session; the earlier conversation is no
  longer reachable through the CLI.
- A crash between publication and the session write leaves `SESSION_STALE`;
  `--adopt-review-session` repairs it. Other session errors need a new review.
- Records and transcripts are not signed. These checks stop mistakes, failed
  turns and model behaviour, not someone who edits local files. Deleting a record
  and adopting would accept an edited review transcript.
- One chat per claim. `%TEMP%` and OneDrive are outside these guarantees.
- A review whose prompt text differs from today's cannot be resumed.

### Unverified live behaviour

Besides V4, V5, V9 and V12 (architecture section 12):

| # | Assumption | If false |
| --- | --- | --- |
| V23 | A forked transcript copies the history, beginning with the review prompt, and carries the new session id. | Every follow-up ends `RESUME_NOT_PROVEN`. |
| V24 | The CLI leaves the resumed transcript byte-identical. | `TRANSCRIPT_CHANGED`, and the session stays refused. **Back up `sessions/` before the first live chat.** |
| V25 | A resumed run streams no earlier tool calls or messages. | Turns fail verification. |
| V26 | The transcript is complete once the client has disconnected. | A review saves no session, or a turn is unproven. |
| V27 | Answers following the follow-up prompt usually pass the hard stops. | Answers are withheld; measure before changing any rule. |

The transcript format of a **plain** review is confirmed against one real file
(above). Everything about forks rests on the SDK's option documentation, one
message in the CLI binary and the fake CLI.

### Offline validation

No API request, no CLI process and no cost. `.env` was not opened.

```powershell
python -m unittest discover -s tests -t .
python -m unittest tests.test_sessions tests.test_follow_up tests.test_chat_cli tests.test_supplements
```

For the earlier review (run by the user; these load `.env`, build options and may
create empty directories, but start nothing). `REVIEW_MODEL` must be the model of
that run:

```powershell
$run = "$env:TEMP\expense-live"
python -m expense_reviewer --runtime-dir $run chat CLM-3001 --adopt-review-session --check
```

Expected: "can be adopted", then "The local preconditions of a resume are met".

### Live validation (proposed, not executed)

Costs money. Use a plain PowerShell window, not a Claude Code terminal.

1. Back up: `Copy-Item -Recurse "$run\sessions" "$run-sessions-backup"`. To
   restore, put it back at the same path.
2. `python -m expense_reviewer --runtime-dir $run chat CLM-3001 --adopt-review-session`
3. Ask: `For this conversation, the code word is BLUE-HERON. Why was the claim recommended for approval?`
   Then `/exit`.
4. In a new window, run the command **without** the adopt flag and ask:
   `Without calling any tool, what was the code word, and which claim is this?`
   R3 is shown only if both are right, no tool call precedes the answer, and
   `/status` lists the earlier session as the start of the chain.
5. Check that `outbox\CLM-3001.json` is unchanged and still revision 1.
6. Optionally `/add` one harmless true detail, `/reevaluate`, and check revision 2,
   its reviewer warning and `sessions\reviews\CLM-3001\r1.json`.

If a turn fails, nothing is retried. Keep the codes and the audit log; change only
an expectation shown to be wrong, and never drop a check.

### Test results

Run on 2026-11-30, Windows 11, Python 3.10.11:
`python -m unittest discover -s tests -t .` ran 680 tests (567 earlier, 113 more):
679 passed, 0 failed, 1 skipped (the symbolic-link test). The 113 new tests also
pass on their own. Two earlier tests changed: renamed CLI helpers, and `ANSWERED`
as a second status with exit code 0.

**All restored sessions are simulated.** The fake CLI writes synthetic
transcripts and "remembers" only by reading them. Real here: the SDK client,
protocol, hooks, command-line building and transcript reader, the files and, in
one test, three separate application processes. This is not evidence that a live
SDK resume works.

`tests/__init__.py` now fails any attempt by the test process to open the real
`.env`. It does not cover child processes; the new one imports the same guard.

Targeted mutations ran in a scratch copy of `expense_reviewer/`, `tests/` and
`data/` only (no `.env`, no `ANTHROPIC_`, `CLAUDE` or `REVIEW_` variables),
against the four new modules; the unmutated copy passed. 17 of 17 were detected:
transcript claim binding; changed head transcript; modified resumed transcript;
answer screening (once with the blank-answer check, once alone); reevaluation
without new information; moved session at publication; question-turn refusal in
the guard and in the handler; supplements in the claim digest; supplement
provenance; supplement file binding; the `yes` confirmation; session model;
adoption limits; resumed id in option validation; session advanced by a failed
turn. Planning them exposed two untested defences (the handler refusal, and
adoption over a changed transcript); both tests were added before the run.

No live model request or CLI execution was made, and `.env` was not opened.

## Increment 8: guardrails and final corrections

Targeted changes to the existing checks. No new module or dependency, no change
to `data/`, sessions or persistence. Each weakness was first reproduced offline.

| Risk | Reproduced | Correction |
| --- | --- | --- |
| Prohibited item misread | A gym membership, gift cards or groceries classed `other`, plus a tripwire note, evaluated to `approve` and passed the text checks. | New `PROHIBITED_UNCLASSIFIED` check at evaluation and at the save gate: listed phrases in the claim or a supplement need an item of that kind. Notes cannot dismiss them. A directly negated phrase is not a hit. |
| Meal limit applied twice | 75 + 75 for one solo meal approved 150. | Items of one meal share one limit (C24). Separate meals need a date or occasion that the claim text shows. A line left at zero asks the reply to explain the limit, not a per diem. |
| Injection | Any claim quote satisfied `injection_quote`; a note could dismiss any tripwire. | The quote must hold detected wording. Notes are refused for non-negated hits in a claim with injection wording. Three narrow patterns were added, "limit" and "cap" can be the thing ignored, and invisible format characters no longer split words. |
| Reply: payment | "Your reimbursement will arrive.", "Payment will follow." and similar passed. "Nothing has been paid yet." and "I cannot give a payment date." were refused. | Added promise patterns; exempted whole-sentence denials in a closed form. |
| Reply: accusations | "made up", "fake", "double-dipping", "tried to get around" passed. | Added patterns. |
| Reply: other people | A manager's name, "other employees" and "your teammate's" passed. | Manager names are loaded for screening only (no tool returns them); added wording. |

Policy order, amounts for single-item meals and the sample outcomes are
unchanged. The prohibited check never decides a claim: the model must correct the
facts, after which step 1 rejects as before, or the claim is not reviewed.

### The reported live `PAYMENT_CLAIM`

The withheld answer was not shown, so **its cause is not established**. It may
have been a real violation. Two false positives of the kind a chat answer could
contain are fixed (above). One is **known and left in place**: any sentence with
a money word and a time word is refused, such as "Claims must be submitted within
60 days to be eligible for reimbursement." ("transfer", as in an airport
transfer, also counts as a money word). Narrowing that rule would let real
payment timing through. The same rules still apply to replies and chat answers.

### Limitations

- All text checks are English word matching. They do **not** give complete
  protection against prompt injection, misclassification or harmful paraphrase.
  A person must read the claim and the reply.
- Prohibited phrases are few. "FitLife monthly plan" or "Gym for February" is not
  a strong hit. Uncommon negations ("no alcohol or gift cards", "gift cards were
  not claimed") are not understood and can leave a claim unreviewed.
- A prohibited item given a prohibited kind satisfies the check whatever its
  amount.
- Honest separate meals described only by weekday, or on one date without an
  occasion word, share a limit and may be under-recommended. There is a reviewer
  warning. A meal component classed as `other` still has no meal limit.
- Approver names are not screened, because some are job titles. Names unknown to
  the records still pass.
- Decisions already saved are not revisited.

### Tests

- Two earlier tests changed because behaviour changed on purpose: an unrelated
  `injection_quote` is now refused, and a misread gym membership now fails with
  `PROHIBITED_UNCLASSIFIED`.
- Run on 2026-11-30, Windows 11, Python 3.10.11, once after the final code
  change: `python -m unittest discover -s tests -t .` ran 697 tests (680 earlier,
  17 more): 696 passed, 0 failed, 1 skipped (the symbolic-link test).
- Five mutations in a scratch copy of `expense_reviewer/`, `tests/` and `data/`
  (no `.env`), against `test_validators` and `test_engine_rules`: prohibited
  check disabled; shared meal limit never used up; unwritten meal date accepted;
  any injection quote accepted; payment denial allowed to continue. All five were
  detected.
- All new facts and replies in tests were written by hand. No live model request
  was made and `.env` was not opened. How a live model responds to the stricter
  checks is **not verified**.

## Increment 8.1: false escalation claims

**Reported by the user from live validation (not run here):** all ten sample
claims gave the expected decisions, amounts, references, flags and targets, but
the replies for CLM-3005 and CLM-3009 said the claim had been passed on. The
application only recommends an escalation. No existing rule covered this.

- `prompts.py`: both system prompts now say that nothing is forwarded and nobody
  is contacted; the review prompt asks the reply to recommend a referral.
- `validators.py`: new hard stop `ESCALATION_CLAIM` in `check_hard_stops`, so it
  applies to the pre-save hook, the save gate and chat answers. It refuses listed
  wordings of a done or in-progress referral or contact. "I recommend referring
  your claim ..." and "should be referred" pass.
- Financial rules, required reply content and other checks are unchanged. No
  decision file was edited; replies already saved keep their wording.

### Limitations

- English word matching only. Paraphrases such as "Your claim has gone to
  compliance", "I've let the compliance team know" or "Escalated to compliance."
  can still pass.
- Future promises ("I will forward your claim") are not refused; the rule covers
  done and in-progress claims. The required wording "a finance controller will
  decide" is unchanged.
- It may refuse harmless text, such as "Once your claim has been referred to
  compliance, ..." or a true statement that someone else forwarded something.
- How a live model responds to the new prompt and check is **not verified**.

### Tests

- One new test method with refused and allowed sentences in
  `tests/test_validators.py`; it failed before the fix.
- Run on 2026-11-30, Windows 11, Python 3.10.11: nine relevant modules ran 336
  tests, all passed. `python -m unittest discover -s tests -t .`, run once, ran
  698 tests: 697 passed, 0 failed, 1 skipped.
- No mutation testing, live request or `.env` access.

## Increment 9A: Streamlit interface

### Install and launch (Windows PowerShell, from the project folder)

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run app.py
```

Open http://127.0.0.1:8501. On a first launch Streamlit may ask for an email
address; press Enter to skip it. If pip reports `CERTIFICATE_VERIFY_FAILED`, add
`--use-feature=truststore` after `pip`, which uses the Windows certificate store
and keeps verification on. `streamlit==1.65.0` is the one new pin; the earlier
pins did not change.

### Parts

- `app.py`: presentation only. `expense_reviewer/ui_service.py` (no Streamlit
  import): reading, intake, and live requests.
- Reused: `ClaimStore`, `DecisionStore`, `SupplementStore`; the CLI's intake
  functions (`_canonical_employee`, `_not_in_future`, `_save_submission`, private
  names imported as they are); `Claim` validation; `load_settings` and the
  conflicting-variable check; `ReviewContext`, `run_review`, `run_follow_up`
  (and with them the MCP servers, hooks, allow-list, `RunMonitor`, save gate,
  audit log and sessions); `ToolTrace`; `load_policy_index`.
- One backend change, in `agent.py`: `run_review` and `run_follow_up` take an
  optional `progress` callback that receives `agent_started`, `verifying` and
  `publishing`. By default it does nothing; the CLI does not pass it.
- `.streamlit/config.toml`: bind to 127.0.0.1, no usage statistics, no file
  watching (a reload could forget a running request), no error details, theme.

### Runtime directory and navigation

Data goes to the git-ignored `ui_runtime/`. `EXPENSE_UI_RUNTIME_DIR` chooses
another directory; `results/` and `data/` are refused. To see claims and sessions
made with the CLI's defaults, set it to the project folder before launching:
`$env:EXPENSE_UI_RUNTIME_DIR = "."`.

The sidebar has Dashboard, New Claim (also imports the samples on request),
Claims & Review (details, decision and the review button) and AI Chat.

### Live progress

The agent runs on a worker thread, with its own event loop (Proactor on Windows,
so that the SDK can start the CLI). The thread calls no Streamlit function, so a
click or a page change cannot interrupt it. Each sanitized `ToolTrace` line is
added to the request as the SDK message arrives, with the three phases from the
new callback and the elapsed time. A fragment redraws every second. A tool called
again after its last result failed is marked as another attempt; this is the
only sign of recovery the host can observe. Model text, claim text, amounts and
tool results are not in the events. The final state is one of: published,
answered, answer withheld, verification failed, publication failed, execution
failed. Costs are the SDK's estimates and are labelled as such.

### Safeguards for API use

- Only three widget callbacks start a request: Run AI Review, Reevaluate and a
  chat message. Drawing a page starts nothing.
- Review and reevaluation need a ticked confirmation, which one click uses up.
- One request at a time per server process, shared by all browser tabs.
- No retry. Budget, turn and time limits are the configured ones.
- Claims & Review and AI Chat load the settings (including `.env`) to show the
  limits and to check the session. The key is never displayed or asked for.
- Untrusted text is shown as plain text, never as Markdown.

### Manual validation (live; costs money; not run here)

1. Launch with a valid `.env`. On New Claim, import the samples. The Dashboard
   should show them as pending, with USD 0.00 recommended.
2. On Claims & Review, select a claim, check the budget, tick the box and run.
   Check that events and elapsed time advance before the run ends, that the final
   state and cost appear, and that the decision matches `results/<id>.json` in
   decision, amount, references, flags and target (wording may differ).
3. Change pages and refresh during a run: only one request must exist.
4. On AI Chat, ask a question. Stop the server (Ctrl+C), start it again and ask
   a question that depends on the first answer.
5. For a claim that needs information, add it, confirm, tick and reevaluate. The
   revision should increase only after publication.
6. Run `git status`: nothing under `results/` or `data/` may have changed.

### Limitations

- Not verified against the live API: the event timing and content of the real
  CLI, including its `inbox` MCP process when started from the UI.
- No authentication. Anyone who can use this computer's loopback address can use
  the app. Launch options can override the local-only configuration.
- One live request at a time. During it, AI Chat shows only its progress. Two
  servers, or a server and the CLI, are not coordinated; the backend still
  refuses conflicting revisions and session moves.
- No cancel button. A run ends by itself or at the time limit. Stopping the
  server during a run is untested; the worker thread is not a daemon, so exit is
  expected to wait for it.
- Traces and chat messages are kept in server memory and are not redisplayed
  after a restart. The SDK transcript still holds the conversation.
- Progress parsing depends on the line format of `ToolTrace`.
- The form offers only currencies with an exchange rate; the CLI and imports
  still accept others, with a warning. Category is free text.
- The amount widget produces a float. It is converted without rounding, and a
  test sets 10.555 and sees it refused; typing such a value in a browser was not
  checked.
- No session adoption in the UI; use the CLI's `chat --adopt-review-session`.
- AI Chat was not inspected visually.

### Tests

- 12 tests in `tests/test_ui.py` use Streamlit's `AppTest`. The environment is
  replaced, `.env` points to a missing file, and the existing fake CLI or a mock
  plays every run.
- Run on 2026-11-30, Windows 11, Python 3.10.11:
  `python -m unittest discover -s tests -t .`, run once after the final code
  change, ran 710 tests: 709 passed, 0 failed, 1 skipped. No mutation testing.
- Headless Edge against a local server, from scratch scripts that are not in the
  repository: Dashboard and New Claim rendered; with a slowed fake CLI, the event
  lines grew during the run with no interaction after the click. This found two
  display faults, now fixed (the result was hidden on another tab; a running
  panel showed a completion mark).
- No live model request was made and the real `.env` was not opened.
