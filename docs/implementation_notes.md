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
