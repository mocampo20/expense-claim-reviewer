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
