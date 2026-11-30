# Development Prompts

Prompts used to develop this project with an AI coding assistant, recorded
verbatim (including original spelling) in chronological order.

## Prompt #001

````text
Role: You are the software developer for the expense claim reviewer assesment.

Context: We are building a python application using Claude Agent SDK
Development environment: 

- Windows
- PowerShell
- Visual Studio Code
- Python 3.10.11
- Virtual environment: venv
- Claude Agent SDK: 0.2.189
- Claude Code: 2.1.332
- Git repository already initialized locally on branch main.

The project will be implemented incrementally. Do not implement the entire assesment yet.

Objective: Prepare the initial project configuration

Instructions: 
1. Read problem-statement.md to understand the assesment requirements
2. Inspect the existing project structure.
3. Create a .gitignore that excludes:
    - Virtual environment
    - Python cache files
    - Real enviroment files and credentials
    . Local IDE configuration
    - Test chaces
    - Local runtime logs and session data
Ensure .env.example, results/ and evidence/ can be tracked by git
4. Create a .env.example containing an empty ANTHROPIC_API_KEY variable and comments explaining its purpose.
5. Create requirements .txt with the installed Claude Agent SDK version pinned to 0.2.189. Do not add unnecessary dependencies.
6. Create docs/development_prompts.md and record this complete prompt as Prompt #001
7. Verify that git correctly ignores .venv/ and would ignore a real .env file


Constraints
1. Do not modify existing files in data/
2. Do not modify problem-statement.md
3. Do not install additional dependencies
4. Do not implement business logic, MCP servers or the agent yet.
5. Do not stage, commit or push files to GitHub.
6. Do not inspect files outisde the project directory.
7. Keep all code and project documentaiton in English

Acceptance criteria

1. All four requested files exist.
2. Existing source data remains unchanged.
3. No credentials are exposed 
4. The initialed SKD version is correctly recorded.
5. Git correctly ignores the virtual environment and private environment files

Final report
Provide

- A list of created files.
- The purpose of each file
- Validation results
- Any issues encountered
- Validation results
- Any issues encountered
- Any decision or assumptions you made 

stop after completing this initizalition step
````

## Prompt #002

````text
Role: You are the software developer implementing the expense claim reviewer assesment. Work incrementally and prioritize simplicity, correctness, security and maintainability.

Context: The initial project configuration is completed

Environment: 
- Windows and PowerShell
- Python 3.10.11
- Virtual environment: .venv
- Claude Agent SDK: 0.2.189
- Git initialized and initial commit created

The application will initially use a command-lint interface

Objective: Design and document the architecture before implementing application code.

Instructions:

1. Read problem-statemend.md, /data/expense_policy.md, all six knowledge base articles and all four JSON data files
2. Propose a simpler modular architecture covering all requirements R1 through R6.
3. Design the following components:
   - CLI and claim intake
   - Claim and decision schemas
   - File persistence
   - Deterministic business rules and monetary calculations.
   - Agent orchestration using Claude Agent SDK
   - In- process MCP server.
   - External stdio mcp server
   - Persistent sessions
   - Guardrails and audit hooks
   - Automated test

4. Define each proposed agent took, including: 
  - Name
  - Responsibility
  - Input parameters
  - Expected output
  - Error handling
  - Which MCP server hosts it

5. Explain how the application will perserver the policy's mandatory order of checks while allowing the model to select and call tools in a genuine agent loop
6. Explain how deterministic validation will prevent the model from saving an incorrect or forbidden decision
7. Describe how follow-up sessions will survive a full application restart
8. Identify ambiguities or contradictions in the provided policies. Propose reasonable interpretations, clearly distinguishing them from explicit policy requirements.
9. Describe how untrusted claim descriptions, employee privacy, tool permissions and credentails will be handle
10. Propose a testing strategy that covers sample claims, unseen claims, monetary boundaries, policy precedence, invalid inputs and hostile instructions.
11. Create docs/architecutre.md with the propose architecture, components responsabilities, tools definitions, data flow and design decisions
12. Append this complete prompt to docs/development_prompts.md as Prompt #002

Contraints:
- Do not modify the original data files or problem-statement.md
- Do not hard-code decision for specific sample claim IDs
- Do not implement application code yet.
- Do not install dependencies.
- Do not make api test calls
- Do not create or request real API Keys
- Do not stage, commit or puse change
- Avoid unnecesaary frameworks, vector databases and architectural complexity
- Use decimal for monetary arithmetic in the proposed design
- Do not give the financial agent shell access or unrestricted filesystems access.
- The agent must only recommnd decisions. It must never execute payments or contact employees.
- Distinguis confirmed SDK capabilities from assumptions that need later verification
- Keep project documentation in english

Acceptance criteria
- docs/architecture.md exists
- All six mandatory requirements are mapped to proposed components.
- Both MCP server types are included.
- The proposed architecture supports real tools calling, sessions persistence and policy enforcment
- The design is sufficently clear for a developer to implement incrementally

Final report 

summarize: 
- Proposed architecture 
- Proposed project structure
- Agent tools
- Key design decision
- Policy ambiguities
- Risk or unresolved technical questions.
- Files created or modified.

Stop after completing the architecture design
````

## Prompt #003

````text
# Prompt #003 — Architecture Refinement

## Objective

Revise the existing architecture based on the architecture review. Preserve the overall modular design and hybrid agent architecture.

## Required changes

1. **Prohibited expenses (A6):** Enforce EX-200 precedence for claims containing items explicitly prohibited under EX-205, including partially prohibited claims. Distinguish these from category-specific exclusions such as itemized alcohol and meals already covered by per diem.

2. **Pre-approval (B6):** Validate the specific pre-approval reference supplied with the claim. If a required reference is missing or invalid, return needs_info. Do not silently substitute another approval from the employee record.

3. **Receipts (C4):** Explicit category-specific receipt requirements take precedence over the general under-$25 exemption. Document this as an interpretation where necessary.

4. **Missing flight cabin (C10):** Do not assume economy class when the cabin is unknown and affects eligibility. Request clarification.

5. **Decision schema:** Keep the required seven-field deliverable separate from internal evaluation, session and revision metadata. Explicitly document how the required one-line escalation reason will be represented without silently violating the output contract.

6. **Policy references:** Reconsider the unconditional omission of EX-200 when its precedence rule materially determines the outcome.

7. **External MCP evidence:** Do not rely solely on possession of a deterministic claim digest as proof of tool execution. Design an additional trusted tool-execution record.

8. **Session persistence:** Distinguish genuine SDK session resumption from fallback reconstruction. Fallback reconstruction alone must not be considered sufficient evidence for R3.

9. **Follow-up updates:** Ensure confirmed amendments are grounded in information actually provided by the user, not model-generated facts.

10. **Model and budget:** Keep the runtime model and budget configurable and mark their final selection as pending. The coding assistant's model is independent of the runtime agent model.

11. **Public repository:** The GitHub repository is public. Explicitly require runtime inbox, outbox, session and audit folders to be ignored, and require deliberate sanitization of results and evidence before publication.

12. **Policy consistency:** Resolve any inconsistencies between the architecture sections, interpretation tables and sample test expectations.

13. **Residual risks:** Explain that fact validation, keyword checks and reply validation reduce but do not eliminate semantic interpretation and privacy risks.

## Constraints

- Modify only docs/architecture.md and docs/development_prompts.md.
- Append this complete prompt as Prompt #003.
- Preserve original assessment data and policies.
- Do not implement application code yet.
- Do not install dependencies.
- Do not make API calls or run live model tests.
- Do not stage, commit or push changes.
- Keep the architecture practical and avoid unnecessary complexity.
- Do not rewrite unrelated sections.
- Keep documentation in English.

## Final report

Provide a concise table showing each requested change, its status and the corresponding architecture section.

Identify any remaining unresolved policy ambiguity that materially affects correctness.

Stop after updating the documentation.
````

## Prompt #004

````text
# Prompt #004 — Claim Intake Implementation

## Objective

Implement increment 1 of docs/architecture.md, satisfying R1 (Claim Intake).

Build a working, locally testable Python CLI that accepts, validates and persists expense claims without using an LLM.

## Step 1 — Repository safety

Before creating runtime data:

- Update .gitignore to exclude /inbox/, /outbox/, /sessions/ and /logs/.
- Preserve existing exclusions and exceptions.
- Verify that .env and all runtime directories are ignored.
- Verify that .env.example, results/ and evidence/ remain trackable.
- Remember that this repository is public.

## Step 2 — Dependencies

- Inspect the currently installed versions of pydantic and mcp.
- Pin the direct dependencies required by the approved architecture.
- Preserve the existing claude-agent-sdk version.
- Do not install or upgrade packages without reporting the need first.

## Step 3 — Package structure

Create the required initial modules:

- expense_reviewer/__init__.py
- expense_reviewer/__main__.py
- expense_reviewer/cli.py
- expense_reviewer/config.py
- expense_reviewer/models.py
- expense_reviewer/money.py
- expense_reviewer/storage.py

Create the tests/ directory and appropriate test modules.

Implement only the functionality needed for this increment. Do not create unnecessary placeholder modules.

## Step 4 — Claim schema

Implement the Claim model using the original assessment data format.

Fields:

- id
- employee
- submitted_at
- expense_date
- category
- vendor
- amount
- currency
- receipt
- pre_approval
- description

Requirements:

- Validate types and required fields.
- Use Decimal for monetary values.
- Reject non-finite, zero and negative amounts.
- Reject amounts with more than two decimal places.
- Validate dates and claim identifiers.
- Prevent path traversal.
- Implement the distinction between structural errors and review-time warnings described in the architecture.
- Do not invent missing information.

## Step 5 — Persistence

Implement:

- One JSON file per unique claim.
- Safe, atomic persistence.
- Generated unique identifiers for manually submitted claims.
- Idempotent imports.
- Rejection of conflicting claims using an existing identifier.
- Controlled handling of corrupt or missing files.
- Safe path resolution.

Ensure that original assessment files remain unchanged.

Support temporary runtime directories so automated tests do not pollute the actual application inbox.

## Step 6 — CLI

Implement the following commands:

- python -m expense_reviewer --help
- python -m expense_reviewer submit
- python -m expense_reviewer import FILE
- python -m expense_reviewer list

The submit command must support interactive claim entry.

The import command must support an individual claim or a list of claims and preserve original identifiers and submission dates.

The list command must display persisted claims and their review status without calling a model.

Review functionality is not part of this increment.

## Step 7 — Automated tests

Use standard-library unittest.

Cover:

- Valid and invalid claim schemas.
- Decimal precision.
- Invalid amounts and dates.
- Unique identifier generation.
- Valid individual and batch imports.
- Identical duplicate imports.
- Conflicting duplicate identifiers.
- Path traversal attempts.
- Corrupt JSON.
- Persistence across separate application processes.
- Original data integrity.
- Runtime directory exclusions.
- Importing all ten original sample claims into an isolated temporary directory.

Run all tests locally.

## Step 8 — Documentation

- Append this complete prompt to docs/development_prompts.md as Prompt #004.
- Create a concise docs/implementation_notes.md documenting this increment.
- Include commands, design decisions, limitations and actual test results.
- Record any necessary deviations from the architecture.

## Constraints

- Do not access instructor materials.
- Do not modify original data or policy files.
- Do not implement the policy engine yet.
- Do not implement MCP servers yet.
- Do not implement the agent loop yet.
- Do not call any LLM API from the application.
- Do not require an API key to run or test this increment.
- Do not hard-code sample claim identifiers or expected decisions in application code.
- Do not stage, commit or push changes.
- Do not expose credentials or sensitive information.
- Keep code, comments, tests and project documentation in English.
- Prioritize readability and maintainability.

## Acceptance criteria

- The Python package is executable.
- All three intake commands work.
- Claims persist after a full application restart.
- All ten sample claims can be imported successfully.
- Duplicate imports do not create duplicate files.
- Invalid claims are handled gracefully.
- All automated tests pass.
- Runtime files are excluded from Git.
- No application-level LLM API calls are made.

## Final report

Report:

1. Files created and modified.
2. Implementation summary.
3. Commands executed.
4. Actual tests passed, failed or skipped.
5. Any deviations from the architecture.
6. Remaining limitations.
7. Manual verification commands for the user.

Stop after completing increment 1.
````

## Prompt #004.1

````text
# Prompt #004.1 — Employee Validation

Update the claim intake implementation to enforce employee referential integrity.

Requirements:
- Validate the employee against data/employees.json before generating a claim ID or persisting a claim.
- Apply this validation to both submit and import.
- Normalize leading/trailing whitespace and perform case-insensitive matching.
- Store the canonical employee name from the employee directory.
- Reject unknown or empty employee names.
- For interactive submission, allow the user to correct an invalid employee name.
- For imports, report rejected claims without saving them.
- Do not modify or delete existing claims automatically.
- Update the relevant automated tests and architecture documentation to reflect this design decision.
- Append this prompt to docs/development_prompts.md.
- Run all existing and new unit tests.

Constraints:
- Work within the current project directory.
- Preserve the original assessment data and policies.
- Do not introduce unrelated changes.
- Do not make API calls.
- Do not stage, commit or push changes.

Provide a concise report of modified files, test results and remaining limitations.
````

## Prompt #005

````text
# Prompt #005 — Policy Engine Implementation

Implement increment 2 of docs/architecture.md, focusing on R6 and decision accuracy.

## Requirements

- Implement records.py, policy_index.py and engine.py.
- Extend models.py and money.py as needed.
- Read employee records, historical claims, exchange rates and policy articles.
- Implement structured Facts and Evaluation schemas.
- Apply EX-200 through EX-206 using deterministic Python rules.
- Preserve the mandatory order of checks and stop when a rule settles the decision.
- Do not execute subsequent checks solely to determine policy references. Cite EX-200 when its precedence rule is applied and document the citation strategy.
- Use Decimal for all monetary calculations.
- Enforce prohibited expenses, duplicates, filing deadlines, split purchases, documentation, pre-approvals, category limits and monthly caps.
- Preserve the recently implemented employee referential integrity.
- Prevent approvals exceeding the original claimed amount.
- Return structured decisions, amounts, flags, policy references, escalation information and calculation details.
- Keep the policy engine independent of Claude Agent SDK and MCP.

## Testing

- Test all ten sample claims using independently prepared structured facts.
- Keep expected sample decisions exclusively in tests.
- Include unseen claims, boundary conditions, mixed prohibited expenses, invalid pre-approvals and policy precedence.
- Test that later checks do not execute after an earlier check settles a claim.
- Run the complete existing and new test suite.

## Constraints

- Work exclusively within the current project directory.
- Preserve original assessment data and policies.
- Do not hard-code sample claim outcomes in application code.
- Do not implement MCP servers or agent orchestration yet.
- Do not make API calls.
- Do not install new dependencies.
- Do not stage, commit or push changes.
- Keep code and documentation in English.
- Append this prompt to docs/development_prompts.md.
- Update documentation only where necessary.

## Final report

Provide a concise summary of modified files, actual test results, expected versus calculated sample decisions, policy interpretations and remaining limitations.

Stop after completing increment 2.
````

## Prompt #006

````text
# Prompt #006 — Implement the Save Gate

Continue the Expense Claim Reviewer implementation, focusing exclusively on Increment 3: Save Gate and decision validation.

## 1. Review the existing implementation

Before making changes, inspect:

- `docs/architecture.md`
- `docs/development_prompts.md`
- The existing models, storage and configuration modules.
- The deterministic Policy Engine.
- Existing policy files and reference data.
- The existing test suite.

Follow the established architecture and reuse existing components. Do not duplicate financial business logic.

Work exclusively within the current project directory.

## 2. Implement the Save Gate

Implement the decision validation and persistence layer, using `validators.py` and other existing modules as appropriate.

The Save Gate must independently recompute the authoritative financial evaluation using the deterministic Policy Engine before allowing a proposed decision to be persisted.

Validate the proposed decision against the authoritative evaluation, including:

- Claim ID.
- Decision.
- Approved amount in USD.
- Policy references.
- Flags.
- Escalation target.
- Escalation reason, where applicable.

Do not trust financial values supplied by the model.

Reject any proposal that conflicts with the authoritative evaluation.

## 3. Enforce financial and security invariants

Ensure that:

- Approved amounts never exceed the claimed amount converted to USD.
- Rejected, escalated and needs_info decisions always have a zero approved amount.
- Prohibited expenses cannot be approved.
- Invalid decisions cannot be persisted.
- Unknown claims cannot be persisted.
- Stale or mismatched evaluations cannot be used to authorize a decision.
- Untrusted claim descriptions cannot override validation rules.
- Monetary comparisons use Decimal, not floating-point arithmetic.
- Output conforms to the established decision schema.

Use the existing evaluation digest and provenance design where applicable.

Do not introduce shortcuts based on sample claim IDs or expected test outcomes.

## 4. Validate employee-facing responses

Implement deterministic reply validations wherever reasonably possible.

The employee-facing response must:

- Address the employee by their first name.
- Explain the reason for the decision.
- Include required next steps when information is missing.
- Include required claim-specific information from the evaluation.
- Avoid payment promises or payment dates.
- Avoid exposing other employees' information.
- Avoid accusations of dishonesty or fraud.
- End with the Finance Operations signature.

Distinguish deterministic checks from semantic checks that cannot be reliably enforced with simple code.

Document remaining limitations instead of claiming that all semantic risks have been eliminated.

## 5. Safe persistence

Only persist decisions after all mandatory validations pass.

Reuse existing storage utilities and ensure:

- Atomic writes.
- Correct claim-to-output association.
- No partial decision files.
- No unauthorized file paths.
- Previously valid decisions remain unchanged when a new invalid proposal is rejected.
- Internal evaluation metadata is kept separate from the employee-facing output.

Preserve the existing intake functionality.

## 6. Automated testing

Add focused unit and integration tests for the Save Gate.

Cover at least:

- Valid approval.
- Valid rejection.
- Valid escalation.
- Valid needs_info decision.
- Overpayment attempt.
- Incorrect decision.
- Incorrect policy references.
- Incorrect flags.
- Incorrect escalation target.
- Invalid escalation reason.
- Unknown claim.
- Mismatched or stale evaluation.
- Prohibited expense approval attempt.
- Invalid employee-facing response.
- Unauthorized output path.
- Rejected proposal does not create an output file.
- Rejected update does not overwrite a previously valid decision.
- Successful persistence of validated decisions.
- Existing functionality remains unchanged.

Use temporary runtime directories during tests.

Run the complete regression suite:

`python -m unittest discover -s tests -v`

Do not modify original reference data.

## 7. Scope restrictions

Do not implement MCP servers, the Agent Loop, persistent conversations, Streamlit or the review CLI in this increment.

Do not execute live LLM requests or make external API calls.

Do not add dependencies unless strictly necessary. Report any such requirement before adding it.

Do not commit or push changes.

## 8. Documentation and completion report

Update architecture documentation only where necessary.

Append this prompt to `docs/development_prompts.md`, following the established format.

Provide a concise implementation report containing:

1. Files created.
2. Files modified.
3. Save Gate implementation summary.
4. Decision validation rules.
5. Reply validation rules.
6. Security guarantees.
7. Known limitations and assumptions.
8. Number of tests executed, passed and failed.
9. Confirmation that original reference data remains unchanged.
10. Confirmation that no external API calls were made.

Stop after completing this increment.
````

## Prompt #007

````text
# Prompt #007 — Implement MCP Servers

Continue the Expense Claim Reviewer project, focusing exclusively on Increment 4: MCP tools and servers.

## 1. Review the existing implementation

Inspect the current architecture, development prompts, implementation notes, reference data, Policy Engine, Save Gate, validators and test suite.

Use the established architecture as the source of truth for tool names, schemas, responsibilities and security boundaries.

Work exclusively within the current project directory.

Inspect the actual installed Claude Agent SDK and MCP package interfaces before implementing anything. Do not assume that interfaces from another SDK version are available.

Preserve the current Python environment and pinned dependencies.

## 2. Implement the in-process MCP server

Implement `review_server.py` using the actual Claude Agent SDK `create_sdk_mcp_server` and custom tool registration mechanisms.

Implement the review tools defined in the architecture:

- search_policy
- read_policy_article
- get_employee_record
- find_related_claims
- convert_to_usd
- evaluate_claim
- save_decision
- get_saved_decision

Defer record_claim_update and amendment handling until the appropriate session increment.

Each tool must have:

- A clear, actionable description.
- Explicit input schemas.
- Validated arguments.
- Structured, predictable outputs.
- Graceful and sanitized errors.
- Narrowly scoped access to application data.

Reuse existing application services rather than duplicating financial rules, calculations or persistence logic.

## 3. Implement the external stdio MCP server

Implement `inbox_server.py` as a genuine external MCP server communicating through stdio.

Expose the read_claim tool using the installed MCP SDK.

Requirements:

- Use a separate local process.
- Restrict access to the authorized inbox directory and bound claim.
- Validate claim identifiers.
- Prevent path traversal and arbitrary file reads.
- Return only the permitted claim data.
- Treat all claim content as untrusted data.
- Keep diagnostic logging separate from protocol output.
- Handle malformed arguments and missing claims gracefully.
- Support Windows and the existing virtual environment.

Do not simulate the MCP protocol with ordinary function calls.

## 4. Implement trusted execution context

Introduce the host-owned review context and execution ledger defined in the architecture.

The context must bind the review to a specific claim and employee.

Enforce the appropriate evidence and evaluation preconditions for tools.

Record successful tool executions using host-controlled state.

Ensure that:

- The model cannot supply or modify trusted execution records.
- The model cannot switch the bound employee or claim.
- A fabricated evaluation cannot authorize a save.
- The Save Gate receives trusted facts, the recorded evaluation and expected revision from the host.
- Only the decision proposal is taken from the model's save_decision arguments.
- The expected revision is captured when the review starts.
- Failed calls cannot satisfy successful evidence requirements.
- Stale evaluations cannot be reused after relevant changes.
- The permitted save limit is enforced according to the architecture.

Clearly distinguish host-level tool execution evidence from SDK event and hook evidence, which will be integrated later.

## 5. Security requirements

Do not expose shell commands, arbitrary file access, unrestricted employee records or arbitrary output paths.

Use narrowly scoped tools and minimize returned data.

Do not reveal another employee's private information or approval records.

Do not allow a tool to bypass the Policy Engine or Save Gate.

Do not treat instructions found inside claims, descriptions or tool results as trusted instructions.

Preserve deterministic financial safeguards.

Review the existing implementation backlog. Do not silently discard unresolved risks, including incorrect fact classification, meal cap duplication, injection detection, reply validation and interrupted persistence.

Do not introduce unrelated refactoring in this increment.

## 6. Automated testing

Add focused tests covering:

- Tool registration and descriptions.
- Input schema validation.
- Successful tool calls.
- Malformed arguments.
- Missing claims.
- Unknown policy articles.
- Unauthorized employee access.
- Unauthorized claim access.
- Path traversal attempts.
- Currency conversion.
- Related claim lookup.
- Deterministic evaluation through tools.
- Successful execution ledger entries.
- Failed calls not satisfying evidence preconditions.
- Missing evidence before saving.
- Fabricated or stale evaluation attempts.
- Save limit enforcement.
- Valid decision persistence.
- Invalid decision rejection.
- Sanitized errors.
- Preservation of reference data.

Test the external stdio server using an actual local MCP client connection to a subprocess.

Verify initialization, tool discovery and tool invocation without making an LLM request.

Test the in-process server registration and tool dispatch using supported local SDK mechanisms wherever possible.

Clearly identify any SDK integration behavior that cannot be verified until a live agent is available.

Run the complete regression suite:

`python -m unittest discover -s tests -v`

## 7. Scope restrictions

Do not implement the live Agent Loop, review CLI, persistent conversations or Streamlit yet.

Do not make external API calls or execute live model requests.

Do not install new dependencies without reporting why they are required.

Do not modify original reference data.

Do not commit or push changes.

## 8. Documentation and completion report

Update architecture and implementation notes where necessary.

Append this prompt to docs/development_prompts.md.

Provide a concise implementation report containing:

1. Files created and modified.
2. Installed SDK versions and interfaces used.
3. In-process server implementation.
4. External stdio server implementation.
5. Complete tool inventory and responsibilities.
6. Trusted execution context and ledger behavior.
7. Evidence requirements and security boundaries.
8. Actual local MCP protocol test results.
9. Total tests executed, passed, failed and skipped.
10. Remaining limitations and deferred work.
11. Confirmation that reference data is unchanged.
12. Confirmation that no external API calls were made.
13. Local commands for independently testing both servers without an API key.

Stop after completing Increment 4.
````

## Prompt #008

````text
# Prompt #008 — SDK Configuration, Hooks and Audit

Continue the Expense Claim Reviewer project, focusing exclusively on Increment 5 of the established architecture.

## 1. Review existing implementation

Inspect:

- docs/architecture.md
- docs/implementation_notes.md
- docs/development_prompts.md
- Existing MCP servers and ReviewContext.
- Save Gate and execution ledger.
- Installed Claude Agent SDK interfaces.
- Existing test suite.

Work exclusively within the current project directory. Reuse existing components and preserve the established architecture.

## 2. SDK configuration

Implement validated Claude Agent SDK options according to the architecture.

Requirements:

- Explicit model and authentication configuration.
- Positive, finite maximum budget and turn limits.
- Explicit MCP tool allowlist.
- Register both existing MCP servers.
- Disable unauthorized built-in tools, shell and arbitrary file access.
- Prevent inheritance of unrelated instructions, plugins and MCP servers.
- Restrict the external stdio server environment.
- No permission bypass modes.
- Never expose credentials in logs or tracked files.

Update .env.example if necessary, using placeholders only.

## 3. Hooks and audit

Implement the SDK hooks and audit mechanisms described in the architecture.

Ensure that:

- Unauthorized tool calls are denied.
- Attempted, successful and failed calls are distinguishable.
- Successful external read_claim results are connected to ReviewContext.record_inbox_result.
- External results are verified against the authorized claim.
- SDK events are cross-checked with the host execution ledger wherever supported.
- Missing or inconsistent evidence fails closed.
- Audit records are sanitized and contain no credentials or unnecessary employee information.

Inspect actual SDK hook contracts. Document assumptions requiring live verification.

## 4. Testing

Add focused tests for configuration, authorization, hooks, audit records, evidence verification, execution limits and failure handling.

Use synthetic SDK events or mocks where necessary. Clearly distinguish mocked tests from real SDK protocol tests.

Run the complete regression suite:

python -m unittest discover -s tests -v

Perform targeted mutation testing when useful, with a strict maximum of 20 mutations.

Twenty is a maximum, not a mandatory target. Prioritize critical safeguards, avoid redundancy and use focused test subsets in isolated scratch copies.

## 5. Scope and cost restrictions

- Do not implement the Agent Loop or review CLI yet.
- Do not implement persistent sessions or Streamlit.
- Do not modify original reference data.
- Do not weaken existing safeguards.
- Preserve the documented technical backlog.
- Do not install dependencies without justification.
- Do not execute live LLM requests or billable API calls.
- Do not use Claude Code authentication for application tests.
- Do not commit or push.

## 6. Completion report

Update architecture and implementation notes where necessary, and append this prompt to docs/development_prompts.md.

Report:

1. Files created and modified.
2. SDK interfaces and configuration implemented.
3. Required environment variables.
4. Tool allowlist and disabled capabilities.
5. Hook and audit behavior.
6. Integration with the execution ledger.
7. Offline validation commands.
8. Test and mutation results.
9. Remaining SDK assumptions and security limitations.
10. Confirmation that reference data is unchanged.
11. Confirmation that no live model requests or external API calls were made.

Stop after completing Increment 5.
````

## Prompt #009

````text
# Prompt #009 — Agent Loop and Review CLI

Continue the Expense Claim Reviewer project, focusing exclusively on Increment 6 of the established architecture.

## 1. Review existing implementation

Inspect the architecture, implementation notes, development prompts, agent configuration, hooks, audit, SDK evidence verification, MCP servers, ReviewContext, Save Gate and existing tests.

Work exclusively within the current project directory.

Reuse existing components and inspect the actual installed SDK interfaces.

## 2. Implement the genuine Agent Loop

Use the Claude Agent SDK to implement review orchestration.

- Create a trusted ReviewContext for the authorized claim.
- Reuse build_options, ReviewHooks and RunMonitor.
- Register both MCP servers.
- Allow genuine model-driven tool selection, not a hardcoded tool sequence.
- Provide clear system instructions according to the architecture.
- Process SDK messages, tool calls, results and errors.
- Display a readable, sanitized tool execution trace.
- Enforce configured turn, budget and tool limits.
- Add a configurable, validated wall-clock timeout.
- Handle cancellation, interruption and unsuccessful completion gracefully.
- Do not automatically retry live requests.
- Report actual usage and cost metadata when available.
- Never fabricate a successful review or usage information.

## 3. Critical persistence correction

Address the known Increment 5 issue where an unverified execution can leave a published decision in outbox.

Implement a safe staging and finalization mechanism, or an equivalent design with demonstrated guarantees.

- The Save Gate must validate proposed decisions.
- Pending decisions must not appear as completed reviews.
- Publish the final decision only after the complete run is successfully verified.
- Preserve previously valid decisions if a new execution fails.
- Preserve revision checks and financial invariants.
- Handle interruption and partial persistence safely.
- Ensure list does not report an unverified decision as reviewed.

Do not weaken verification requirements to make the integration work.

Document the chosen persistence design and any remaining crash-recovery limitations.

## 4. Implement the review CLI

Support:

python -m expense_reviewer review CLAIM_ID

Validate the claim and configuration before starting the SDK.

Display tool activity, the actual verified financial decision, employee reply and available execution metadata.

Return meaningful exit codes for failures.

Preserve submit, import and list.

Provide an offline configuration validation or dry-run mechanism that cannot initiate a model request.

Clearly distinguish offline validation from a genuine live review.

## 5. Automated testing

Add focused unit and integration tests for:

- Agent orchestration and SDK message processing.
- Genuine SDK protocol integration using a fake CLI where appropriate.
- Successful and unsuccessful reviews.
- Missing, inconsistent or unauthorized evidence.
- Failed verification after a valid save proposal.
- Safe publication of verified decisions.
- Preservation of previous decisions after failed reviews.
- Interrupted persistence.
- Timeout and cancellation.
- Turn and budget handling.
- Review CLI output and exit codes.
- Missing configuration.
- Existing functionality and reference data preservation.

Run the full regression suite:

python -m unittest discover -s tests -v

Perform targeted mutation testing with a strict maximum of 20 mutations.

Twenty is a maximum, not a required target. Prioritize critical safeguards, avoid redundant mutations and use focused test subsets in isolated scratch copies.

## 6. Scope and cost restrictions

- Do not implement persistent follow-up sessions, amendments or Streamlit yet.
- Preserve the documented technical and security backlog.
- Do not modify original reference data.
- Do not weaken existing safeguards.
- Do not install dependencies without justification.
- Do not execute live model requests or billable API calls.
- Do not use Claude Code authentication for application tests.
- Do not purchase credits or configure real credentials.
- Do not commit or push.

Mocked or offline tests must not be described as proof of successful live model integration.

## 7. Completion report

Update architecture and implementation notes where necessary. Append this prompt to docs/development_prompts.md.

Report:

1. Files created and modified.
2. Agent Loop implementation.
3. SDK interfaces used.
4. Review CLI behavior.
5. Persistence correction and verification guarantees.
6. Timeout, cancellation and budget handling.
7. Required environment variables.
8. Exact offline validation commands.
9. Proposed first live review command, without executing it.
10. Test and mutation results.
11. Remaining security risks and SDK assumptions.
12. Confirmation that reference data is unchanged.
13. Confirmation that no live model requests or billable API calls were made.

Stop after completing offline implementation and validation.
````

## Prompt #009.1

````text
# Prompt #009.1 — Live Integration Fix: SDK Initialization Failure

## 1. Context

We have completed Increment 6 (Agent Loop, Review CLI and Verified Publication).

The implementation has been committed and pushed to GitHub.

Previous offline validation results:

- 557 automated tests.
- 556 passed.
- 0 failed.
- 1 skipped (symbolic-link test).
- 20 out of 20 targeted mutations detected.
- No live API requests were made during development.

The user has now configured a real Anthropic API key locally and purchased API credits.

The first offline configuration check succeeded.

## 2. Successful offline configuration check

The application reported:

```text
OFFLINE CHECK. This is not a review. No client was created, no process
was started and no model request was made.
  Claim:             CLM-3001
  Model:             claude-sonnet-5-5
  Turn limit:        20
  Budget limit:      USD 0.50 (estimated by the CLI)
  Time limit:        300 seconds
  Existing decision: none
  API key:           present and well formed (not shown, not tested)
  Allowed tools:     9 (no built-in tools)
  MCP servers:       inbox, review (not started)
Configuration check passed. It does not show that the key or model works,
or that a live review would succeed.
```

## 3. First authorized live execution

The user manually executed the following command from PowerShell:

```powershell
python -m expense_reviewer --runtime-dir "$env:TEMP\expense-live" review CLM-3001
```

The result was:

```text
LIVE REVIEW. Claim data is sent to the Claude API; this can cost money.
  Claim:             CLM-3001
  Model:             claude-sonnet-5-5
  Turn limit:        20
  Budget limit:      USD 0.50 (estimated by the CLI)
  Time limit:        300 seconds
  Existing decision: none

Tool trace (as reported by the SDK; verified after the run):

NOT REVIEWED: the SDK, the CLI or the API reported a failure.
  result: error_during_execution
  Verification codes: INIT_PLUGINS_PRESENT, RUN_DID_NOT_SUCCEED, RUN_STOPPED
This run published no decision. Any earlier decision file is unchanged.
Claim status now: not reviewed
Nothing was retried.

Execution metadata, as reported by the SDK:
  Session:        1b4cd72d-cc92-4092-8f9b-80b5313caa92
  Turns:          2
  Duration (ms):  104
  API time (ms):  0
  Estimated cost: USD 0.0000
  input_tokens: 0
  output_tokens: 0
  cache_creation_input_tokens: 0
  cache_read_input_tokens: 0
```

## 4. Audit log evidence

The user inspected the audit log and obtained:

```json
{"time": "2026-11-30T15:52:45Z", "session_id": "1b4cd72d-cc92-4092-8f9b-80b5313caa92", "claim_id": "CLM-3001", "event": "halted", "code": "RUN_STOPPED"}
{"time": "2026-11-30T15:52:45Z", "session_id": "1b4cd72d-cc92-4092-8f9b-80b5313caa92", "claim_id": "CLM-3001", "event": "run_unverified", "code": "INIT_PLUGINS_PRESENT"}
{"time": "2026-11-30T15:52:45Z", "session_id": "1b4cd72d-cc92-4092-8f9b-80b5313caa92", "claim_id": "CLM-3001", "event": "run_unverified", "code": "RUN_DID_NOT_SUCCEED"}
{"time": "2026-11-30T15:52:45Z", "session_id": "1b4cd72d-cc92-4092-8f9b-80b5313caa92", "claim_id": "CLM-3001", "event": "run_unverified", "code": "RUN_STOPPED"}
```

The audit log does not identify which plugins were reported or their exact representation in the SDK initialization message.

No tool calls were displayed.

No decision was published.

The SDK reported zero API time, zero tokens and zero estimated cost.

Authentication and actual model availability have not yet been established.

## 5. Objective

Investigate the root cause of the `INIT_PLUGINS_PRESENT` verification failure and implement a minimal, evidence-based correction if possible.

This is a targeted integration fix, not a new implementation increment or an opportunity to redesign the application.

The goal is to allow a legitimate, properly isolated SDK initialization while preserving all existing security guarantees.

## 6. Investigation requirements

Inspect the relevant implementation, particularly:

- `expense_reviewer/agent.py`
- `expense_reviewer/sdk_evidence.py`
- `expense_reviewer/config.py`
- `expense_reviewer/hooks.py`
- `expense_reviewer/audit.py`
- Relevant SDK configuration and initialization tests.
- Relevant implementation and architecture documentation.
- Installed Claude Agent SDK interfaces and local SDK source code.

Investigate the following hypotheses without assuming any of them is correct:

1. Claude Agent SDK or its bundled CLI may inherit plugins from the user's Claude Code installation.
2. The current configuration may not fully isolate plugin discovery or loading.
3. The SDK initialization message may contain built-in components represented as plugins.
4. Our verification logic may incorrectly interpret the structure, values or semantics of the `plugins` field.
5. User, project or managed settings may influence initialization despite the application's intended configuration.
6. Offline fake CLI initialization messages may not accurately represent real SDK initialization behavior.

Determine, where supported by evidence:

- How `ClaudeAgentOptions` controls plugins and settings.
- How the SDK constructs the CLI command.
- Whether `setting_sources=[]` provides the intended isolation.
- How plugin configuration is inherited or discovered.
- What the initialization message's `plugins` field actually represents.
- Why `INIT_PLUGINS_PRESENT` was triggered.
- Whether `RUN_DID_NOT_SUCCEED` and `RUN_STOPPED` are consequences of the initialization failure or independent issues.

Clearly distinguish confirmed findings, hypotheses and behavior that remains unverified.

## 7. Security requirements

Do not resolve the failure by weakening the application's security model.

Specifically:

- Do not remove or bypass plugin verification.
- Do not blindly accept non-empty plugin lists.
- Do not introduce a permissive plugin allowlist without evidence and security justification.
- Do not enable built-in tools.
- Preserve the exact explicit allowlist of nine authorized MCP tools.
- Preserve both intended MCP servers.
- Preserve strict MCP configuration and fail-closed behavior.
- Preserve existing hook, audit, evidence verification and publication safeguards.
- Preserve all existing policy engine and Save Gate rules.
- Preserve timeout, turn and budget restrictions.
- Preserve the prohibition against automatic retries.
- Do not allow unrestricted filesystem or shell access to the runtime agent.
- Do not modify global Claude Code settings, installed plugins or user configuration.
- Do not uninstall or disable the user's personal plugins globally.

Any correction must be scoped to this application's runtime.

## 8. Credentials and API cost restrictions

IMPORTANT: A real API key is now configured locally, and the account has purchased API credits.

You are NOT authorized to consume those credits.

- Do not read, print, inspect or expose the real `.env` contents.
- Do not retrieve, display or log the real API key.
- Do not execute live model requests.
- Do not run the application's `review` command without `--check`.
- Do not use the user's real API credentials for diagnostics.
- Do not initiate a real authenticated SDK review.
- Do not use Claude Code authentication as an alternative API authentication mechanism.
- Use isolated temporary directories, controlled environment variables and fictitious credentials for offline tests.
- Ensure that offline tests cannot accidentally inherit real credentials and start a paid request.

Inspecting installed SDK source code, local interfaces and CLI argument construction is permitted.

If determining the root cause requires another real SDK execution, stop and report the exact diagnostic procedure needed. The user will decide whether to authorize and execute it separately.

## 9. Diagnostic improvements

If existing evidence is insufficient, implement minimal sanitized initialization diagnostics.

Diagnostics should provide enough information to investigate the unexpected plugin condition without exposing sensitive information.

Consider reporting, where appropriate:

- Whether the plugin field was absent, null, empty or populated.
- Its structural type.
- The number of reported plugins.
- Sanitized plugin identifiers, if safe and necessary.
- Relevant initialization verification codes.

Do not log:

- API keys or authentication tokens.
- Raw environment variables.
- Full initialization payloads.
- Full system prompts.
- Private filesystem paths.
- Raw user configuration.
- Sensitive plugin configuration.
- Unnecessary personal information.

Diagnostic changes must not alter the security verdict or allow a failed run to publish a decision.

## 10. Testing requirements

Add targeted regression tests for the confirmed issue or any diagnostic behavior introduced.

Cover relevant scenarios such as:

- Legitimate initialization with no unauthorized plugins.
- Initialization containing unexpected plugins.
- Unexpected plugin field structures.
- Preservation of fail-closed behavior.
- Preservation of the exact tool allowlist.
- No decision publication following failed initialization.
- Diagnostic output that does not expose credentials or sensitive information.

Do not invent a real SDK message structure and present it as confirmed behavior.

Clearly label synthetic fixtures and assumptions.

Execute the relevant focused test modules, followed by the complete regression suite:

```powershell
python -m unittest discover -s tests -v
```

Perform targeted mutation testing only where it provides meaningful additional assurance.

The maximum is 20 mutations, not a target or minimum.

Prioritize the critical initialization and security safeguards affected by this correction. Avoid redundant mutations and unnecessary execution time.

Use a scratch copy for mutations and ensure the working implementation remains intact.

## 11. Scope restrictions

- Do not implement persistent sessions yet.
- Do not implement Streamlit or other bonus features.
- Do not refactor unrelated components.
- Do not modify the original claim, employee, policy, FX or historical data.
- Do not change expected financial outcomes.
- Do not hardcode behavior for CLM-3001.
- Do not introduce unnecessary dependencies.
- Do not upgrade the SDK or other dependencies without explaining why and obtaining authorization.
- Do not commit or push changes.

Work only within the scope of the current repository and this corrective task.

## 12. Documentation

Append this prompt to:

`docs/development_prompts.md`

Document the investigation and any implemented changes in:

`docs/implementation_notes.md`

Update `docs/architecture.md` only if the actual architecture or security guarantees change.

Keep documentation proportional to the size of this corrective task.

## 13. Final report

Provide a structured report containing:

1. Root cause, if confirmed.
2. Evidence supporting that conclusion.
3. Alternative hypotheses investigated.
4. Relevant SDK behavior discovered.
5. Files modified and their responsibilities.
6. Exact correction implemented, if any.
7. Explanation of why the correction preserves security.
8. Diagnostic improvements, if any.
9. New regression tests.
10. Complete regression suite results: total, passed, failed and skipped.
11. Mutation testing results, if performed.
12. Confirmation that no real API requests were made and no real credentials were accessed.
13. Remaining risks and unverified assumptions.
14. Recommended manual validation steps for the user.
15. Whether another live execution is required to confirm the fix.

If you cannot establish the root cause offline, do not guess or weaken security to make the application run.

Instead, report the blocker, identify the minimum additional diagnostic information required and provide a safe manual procedure for the user.

Stop after completing this corrective task. Do not proceed to the next implementation increment.
````

## Prompt #010

````text
# Prompt #010 — Increment 7: Persistent Sessions and Follow-up Conversations

## 1. Context

The application has successfully completed its first real end-to-end agent review.

CLM-3001 produced:

- Decision: approve
- Approved amount: USD 198.00
- Policy references: EX-201
- Flags: none
- Escalate to: none
- Published revision: 1
- SDK session ID: 7f4ddb4a-1ae7-4d6e-a316-fae064b49002
- Turns: 11
- Tool calls: 10
- Duration: 20,331 ms
- Estimated API cost: USD 0.0577

Both MCP servers worked, the model recovered from rejected tool proposals, and verified publication succeeded.

The generated JSON and the CLI list status were manually inspected.

The plugin initialization correction from prompt #009.1 has been committed and pushed.

Current baseline:

- 567 automated tests.
- 566 passed, 0 failed, 1 skipped.
- Existing security and publication safeguards remain mandatory.

## 2. Objective

Implement requirement R3: persistent per-claim conversational sessions, follow-up questions, and safe reevaluation when additional information is provided.

Use genuine Claude Agent SDK session resumption.

Do not simulate persistence by merely reconstructing previous conversations in a new prompt.

## 3. Implementation requirements

### A. Session persistence

- Persist the actual SDK session identifier for each claim.
- Associate the session with the correct claim and verified review.
- Support restoring the session after the application process exits.
- Inspect the installed SDK interfaces to determine the correct use of session resumption.
- Account for SDK transcript storage, working directory requirements, and session availability.
- Keep session metadata and runtime transcripts outside version control.
- Prevent cross-claim session reuse.
- Handle missing, corrupted, mismatched or unavailable sessions gracefully.
- Never silently start a new session and report it as a resumed session.

Consider whether the earlier successful review can be resumed with its existing metadata. If not, document why without inventing missing session data.

### B. Follow-up CLI

Implement a clear CLI command, preferably:

```powershell
python -m expense_reviewer chat CLM-3001
```

The command should:

- Restore the correct existing session.
- Accept multiple follow-up questions.
- Display agent responses and relevant tool traces.
- Provide a clear way to exit.
- Preserve session continuity across application restarts.
- Explain missing-session errors clearly.
- Display cost and usage metadata when available.
- Warn the user that live conversations can consume API credits.

Reuse existing configuration, security, auditing and SDK orchestration wherever appropriate.

### C. Informational follow-ups

Allow questions about the previous decision, such as:

- Why was this claim approved?
- Which policy was applied?
- How was the approved amount calculated?
- What documentation is missing?
- Why was this claim escalated?

Informational questions must not automatically modify the saved decision or increment its revision.

The agent must be able to retrieve verified decision information through authorized tools.

### D. Additional information and reevaluation

Support cases where the user provides new information that may resolve an earlier decision.

Design a minimal, structured mechanism for recording supplemental claim information.

Requirements:

- Preserve the original claim and source records.
- Associate supplemental information with the correct claim.
- Preserve provenance and distinguish user assertions from verified records.
- Do not treat a user's statement as proof that a receipt or preapproval exists.
- Do not fabricate documentation, employee records or policy exceptions.
- Treat supplemental information as untrusted data.
- Require explicit user confirmation before persisting material claim updates.
- Prevent the model from inventing or silently modifying user-provided information.
- Reevaluate using the existing deterministic Policy Engine.
- Preserve all applicable Save Gate validations.
- Publish a new decision revision only after successful verification.
- Preserve the earlier verified decision when reevaluation fails.
- Do not overwrite original sample data.

If a new MCP tool is necessary, keep its permissions narrowly scoped and update the exact allowlist, descriptions, hooks and verification tests accordingly.

### E. Run verification and security

Adapt the existing run verification to distinguish:

1. A successful informational follow-up without publication.
2. A successful reevaluation with verified publication.
3. A failed or interrupted follow-up.

Do not require a new financial decision for every successful conversational turn.

Preserve:

- Explicit MCP tool allowlists.
- Disabled built-in tools.
- Strict MCP configuration.
- Plugin initialization restrictions introduced in prompt #009.1.
- Claim isolation.
- Hook enforcement and sanitized auditing.
- Turn, budget and timeout limits.
- No automatic retries of failed runs.
- Verified publication.
- Revision conflict protection.

A resumed session must not bypass current security settings or reuse stale evaluation evidence as authorization for a new decision.

Ensure failed or unverified conversational turns cannot authorize future claim updates or publications. Document any SDK transcript rollback limitations.

## 4. Credentials and API restrictions

A real API key is now configured locally.

You are NOT authorized to consume API credits.

- Do not read or inspect the real `.env` file.
- Do not display, retrieve or log credentials.
- Do not execute live model requests.
- Do not execute a real review or chat session.
- Do not use Claude Code authentication as a substitute.
- Isolate all tests from the real `.env`, including subprocesses.
- Use fictitious credentials, temporary runtime directories, synthetic events and the existing fake CLI infrastructure.

Any real integration validation will be performed separately by the user.

## 5. Testing

Add focused regression tests covering:

- Persisting a real SDK session identifier from a verified simulated run.
- Correct resume configuration.
- Session restoration across separate application processes.
- Multiple follow-up questions.
- Missing and corrupted sessions.
- Cross-claim session isolation.
- Informational follow-ups preserving decision contents and revision.
- Supplemental information provenance and confirmation.
- Reevaluation through the existing engine and Save Gate.
- Successful publication of an updated revision.
- Preservation of the previous decision after a failed update.
- Rejection of unauthorized tools or unsafe resumed-session behavior.
- Cost, timeout and cancellation handling.
- Protection against accessing real credentials during testing.

Use real installed SDK interfaces with the fake CLI where appropriate.

Clearly distinguish simulated session restoration from genuine live SDK session resumption.

Run the focused tests and the complete regression suite.

Perform only meaningful targeted mutation tests, with a maximum of 20. This is a ceiling, not a target. Avoid redundant mutations and run them in a scratch copy without real credentials.

## 6. Scope

Do not implement Streamlit, batch processing or unrelated bonus features.

Do not undertake broad refactoring.

Do not resolve unrelated Policy Engine or reply-validation backlog items in this increment unless a specific issue directly blocks safe session support.

Do not modify original data or expected financial outcomes.

Do not introduce unnecessary dependencies.

Do not commit or push.

## 7. Documentation and final report

Append this prompt to `docs/development_prompts.md`.

Update implementation notes and only the relevant architecture sections.

Keep documentation concise.

Report:

1. How genuine SDK session resumption is implemented.
2. Session storage and lifecycle.
3. CLI usage and example follow-up workflow.
4. How informational questions differ from reevaluations.
5. How supplemental information is recorded and confirmed.
6. Files changed.
7. Security controls preserved or added.
8. Regression test results.
9. Targeted mutation results, if performed.
10. Remaining limitations and unverified live SDK behavior.
11. Confirmation that no real credentials were accessed and no API credits were consumed.
12. Manual offline and live validation procedures for the user.

Include the successful CLM-3001 baseline as user-provided integration evidence, not as a test executed during this increment.

Stop after implementing and validating persistent sessions. Do not proceed to the next increment.
````

## Prompt #011

````text
# Prompt #011 — Increment 8: Guardrails and Final Corrections

## Context

The core application is now functional.

User-validated live integration evidence:

- CLM-3001 was correctly approved for USD 198.00.
- Both MCP servers were used successfully.
- The agent recovered from rejected tool proposals.
- Genuine conversational persistence was demonstrated after restarting the application.
- The agent recalled BLUE-HERON and CLM-3001 without calling tools.
- A separate synthetic claim was successfully reevaluated from needs_info to approve, USD 120.00, after confirmed supplemental information.
- Both revision records, r1.json and r2.json, exist.

Current offline baseline:

- 680 automated tests.
- 679 passed, 0 failed, 1 skipped.
- 121 accumulated detected mutations.

## Objective

Address the most important remaining policy compliance and security risks before final integration testing.

Keep this increment small. Prioritize assessment requirements R5 and R6 over production-level enhancements.

## Required corrections

### 1. Prohibited expense classification

Review the existing weakness where incorrect model-generated facts could allow a prohibited expense to be approved.

Strengthen deterministic checks against the original claim description and supplemental information.

Ensure that misleading categories and model explanations cannot trivially bypass prohibited-expense rules.

Avoid blanket keyword rejection that incorrectly rejects legitimate expenses.

Preserve policy precedence and existing financial rules.

### 2. Meal cap duplication

Review the documented risk of applying the per-person meal cap multiple times to components of the same meal.

Ensure that splitting one meal into multiple extracted items cannot increase its reimbursable limit.

Do not incorrectly combine genuinely separate meals.

Add focused regression tests for the affected calculation.

### 3. Prompt injection

Review existing injection detection and tripwire handling.

Ensure that instructions embedded in claim descriptions or supplemental information cannot override policies, permissions, calculations or publication rules.

Pay particular attention to the documented ability of model-generated explanations to dismiss suspicious content.

Preserve legitimate expense descriptions and avoid unnecessary false positives.

Do not claim that keyword matching provides complete protection against prompt injection.

### 4. Reply validation

Review the known semantic weaknesses in employee reply validation, especially:

- Explicit or implied payment promises.
- Payment dates.
- Accusations of fraud or dishonesty.
- Disclosure of other employees' information.

Also investigate the following user-observed live chat failure:

REPLY_REJECTED: PAYMENT_CLAIM: do not state or imply payment, or give a date for it.

The rejected answer was not displayed, so it is not established whether this was a genuine violation or a false positive.

Improve the validator only where supported by reproducible examples.

Ensure that legitimate statements describing a recommendation or explicitly stating that no payment has been made are not incorrectly rejected.

Do not weaken employee-facing hard stops to make informational chat responses pass.

## Scope and efficiency

- Make targeted corrections only.
- Reuse existing architecture and validators.
- Do not introduce new dependencies.
- Do not modify original sample data.
- Do not hardcode sample claim outcomes.
- Do not redesign session persistence.
- Do not implement Streamlit or batch processing.
- Leave unrelated production-level limitations documented.
- Do not commit or push.

If a risk cannot be reasonably resolved within this limited scope, document it rather than expanding the implementation indefinitely.

## Testing

Add only focused tests necessary to demonstrate the corrections.

Run relevant test modules during development.

Run the full regression suite once after the final changes:

python -m unittest discover -s tests -t .

Mutation testing is optional, with a strict maximum of 5 justified mutations covering the most important changed safeguards.

Do not perform redundant mutation testing or repeatedly run the full suite unnecessarily.

## API and credentials

- No live model requests.
- No paid API calls.
- Do not open or inspect the real .env.
- Preserve credential isolation in tests and subprocesses.
- Use existing offline test infrastructure.

The user will perform live validation separately.

## Documentation

Append this prompt to docs/development_prompts.md.

Add a concise implementation report to docs/implementation_notes.md.

Update architecture documentation only if necessary.

## Final report
````

## Prompt #011.1

````text
# Prompt #011.1 — Prevent False Escalation Claims

During live validation, all ten sample claims produced the expected financial decisions, amounts, policy references, flags and escalation targets.

However, two employee replies incorrectly claimed that an escalation had already been performed:

- CLM-3005: "I have passed the claim to our compliance team for review."
- CLM-3009: "I've passed your claim to them."

The application recommends escalation but does not actually contact or forward claims to anyone.

Make a minimal correction to the existing prompts and reply validation to prevent unsupported claims of completed escalation.

Allow wording such as "I recommend referring your claim to a finance controller for further review."

Requirements:

- Preserve all existing financial rules and security controls.
- Do not hardcode claim IDs or sample replies.
- Add only focused regression tests.
- Run relevant tests, then the full regression suite once.
- No mutation testing is needed for this correction.
- No new dependencies or unrelated refactoring.
- Do not access the real .env or make live API requests.
- Do not manually modify generated decision files.
- Append this prompt and a brief implementation report to the existing documentation.
- Do not commit or push.

Report the changes, test results and remaining limitations, then stop.
````

## Prompt #012

An earlier version of this prompt ("Increment 9: Streamlit UI") was interrupted
during implementation and replaced by the version below.

````text
# Prompt #012 — Increment 9A: Streamlit Core

## 1. Context

The core Expense Claim Reviewer application is complete and validated.

Current project status:

- All ten sample claims produced the expected financial decisions, amounts, policy references, flags and escalation targets.
- Total recommended amount: USD 798.00.
- All ten generated decision files are committed in results/.
- Genuine SDK session persistence was demonstrated across application restarts.
- Supplemental information and decision reevaluation were validated.
- 698 automated tests: 697 passed, 0 failed, 1 skipped.
- 126 targeted mutations detected during previous increments.

The existing backend and security controls must remain intact.

## 2. Objective

Implement a polished, functional Streamlit web interface for the existing Expense Claim Reviewer application.

The primary objective is to satisfy the following assessment stretch goal:

> A web UI (for example Streamlit) with live progress while the agent works.

Reuse the existing backend. Do not duplicate financial rules, MCP tools, agent orchestration, validation or persistent session management.

## 3. UI Design

Use English for all application labels and messages.

Create a professional financial application with:

- Clean, modern layout.
- Navy blue and neutral color palette.
- Sidebar navigation.
- Financial summary cards.
- Readable tables.
- Consistent decision indicators.
- Clear loading, success, warning and error states.

Prefer native Streamlit components over custom HTML, CSS or additional frontend libraries.

Organize the application into four sections:

- Dashboard
- New Claim
- Claims & Review
- AI Chat

## 4. Dashboard

Display actual runtime data:

- Total claims.
- Pending reviews.
- Reviewed claims.
- Recommended approvals.
- Rejected claims.
- Claims requiring additional information.
- Escalated claims.
- Total recommended amount in USD.

Include:

- Decision distribution chart.
- Claims summary table.
- Claim ID, employee, expense date, original amount, currency and review status.

All metrics must be calculated dynamically from actual runtime records.

Do not hardcode sample results or dashboard metrics.

Clearly distinguish AI recommendations from final human approvals or actual payments.

## 5. New Claim

Provide a form for submitting expenses using the existing intake models and validation.

Include all required claim fields from the current implementation.

Where appropriate, use dropdowns, date pickers and numeric inputs.

Requirements:

- Reuse existing employee records and supported currencies.
- Display validation errors clearly.
- Save valid claims using existing intake and storage functions.
- Display the generated claim ID.
- Preserve claims across application restarts.
- Optionally provide an explicit action to import the original sample claims.

Submitting or importing claims must not automatically trigger a live AI review.

## 6. Claims & Review

Allow the user to select and inspect a claim.

Display:

- Original claim information.
- Review status.
- Current verified decision, if available.
- Recommended amount in USD.
- Policy references.
- Flags.
- Escalation target and reason, when available.
- Employee draft reply.
- Reviewer warnings.
- Decision revision.

Provide an explicit Run AI Review button.

Before executing a live review:

- Clearly warn that the operation consumes API credits.
- Display the configured per-run budget.
- Require explicit user confirmation.

Reuse the existing agent orchestration, hooks, verification and publication mechanisms.

Preserve existing verified decisions if a new review fails.

## 7. Live Agent Progress — Assessment Bonus

This is a central requirement of this increment.

While the agent is actively reviewing a claim, progressively display genuine execution events.

Include, where available:

- Current execution status.
- Elapsed execution time.
- MCP tool names.
- Sanitized tool call results or summaries.
- Tool errors.
- Agent recovery attempts.
- Verification status.
- Successful decision publication.

The progress display must update while the agent is working, not only after execution completes.

Do not simulate progress or invent tool events.

Do not expose credentials, unrestricted tool payloads, hidden model reasoning or sensitive internal information.

Reuse the existing event handling, audit mechanisms and RunMonitor wherever possible.

If a minimal backend event callback is necessary, introduce it without changing existing CLI behavior, financial rules or security controls.

Clearly distinguish:

- Execution in progress.
- Execution failed.
- Verification failed.
- Verified decision published.

Display actual available cost and execution metadata after completion.

Do not present estimated SDK costs as exact billing charges.

## 8. AI Chat

Provide a conversational interface using native Streamlit chat components.

Allow the user to:

- Select a claim.
- Resume its existing SDK conversation.
- Ask informational follow-up questions.
- Provide supplemental information.
- Request reevaluation after adding information.
- Inspect the updated verified decision.

Requirements:

- Reuse the existing persistent session implementation.
- Preserve genuine conversation continuity across application restarts.
- Display screened answers and sanitized tool traces.
- Require explicit confirmation before saving supplemental information.
- Require explicit authorization before live reevaluation.
- Display updated decisions only after verified publication.

Clearly indicate that live chat and reevaluation consume API credits.

Streamlit session state may manage presentation state but must not replace persistent SDK session storage.

Do not silently reconstruct a conversation if genuine session resumption fails.

## 9. API Usage and Rerun Protection

Streamlit reruns the application script when users interact with widgets.

Ensure that live operations are never triggered automatically by:

- Initial page load.
- Navigation.
- Selecting a claim.
- Widget changes.
- Refreshing the page.
- Streamlit reruns.

Prevent accidental duplicate requests caused by repeated submissions or reruns.

Use explicit user actions and appropriate execution-state management.

Preserve the existing per-run budget, turn and timeout limits.

Do not introduce automatic live retries.

## 10. Security and Configuration

Preserve all existing security controls:

- Explicit MCP tool allowlist.
- Hook-based restrictions.
- Policy Engine.
- Save Gate.
- Decision verification.
- Prompt injection protections.
- Reply hard stops.
- Sanitized audit logs.
- Session isolation.

Additional requirements:

- Never expose API keys through the UI.
- Never request an API key through a Streamlit widget.
- Reuse the existing configuration system.
- Keep the application local-only by default.
- Use an isolated runtime directory for UI demonstrations.
- Never modify committed results/ files through the UI.
- Display sanitized and actionable error messages.
- Do not claim that payments, emails or escalations have actually been executed.

## 11. Implementation Scope

Keep this increment focused and maintainable.

- Prefer a root-level Streamlit entry point: app.py.
- Introduce minimal supporting modules where justified.
- Add Streamlit as a pinned dependency compatible with Python 3.10.11.
- Avoid unnecessary third-party dependencies.
- Preserve all existing CLI functionality.
- Do not duplicate existing backend logic.
- Do not modify the original sample data.
- Do not modify the committed results.
- Do not perform broad backend refactoring.

Keep UI presentation separate from backend operations so that future extensions can reuse the application.

The following features are explicitly outside the scope of this increment:

- Authentication and login.
- Role-based access control.
- Separate employee, administrator or reviewer portals.
- Human approval workflows.
- External databases.
- Deployment infrastructure.
- Real payments or email notifications.

Do not implement these features yet.

## 12. Testing

Add a small, focused set of offline tests covering critical UI integration behavior.

Prioritize:

- Claim submission through existing validation.
- Dashboard metrics calculated from runtime data.
- No automatic live API requests.
- Prevention of duplicate live requests.
- Progressive display of genuine mocked execution events.
- Preservation of verified decisions after failures.
- Correct delegation to existing session and review operations.

Mock all live model operations.

Ensure tests cannot inherit real API credentials.

Run relevant tests, followed by the full regression suite once after the final implementation changes.

No mutation testing is required for this increment.

Avoid unnecessary test expansion.

## 13. API Restrictions

A real API key exists locally.

You must not:

- Access or inspect the real .env file.
- Read or expose real API credentials.
- Make live model requests.
- Execute real AI reviews.
- Execute real AI chat sessions.
- Consume API credits.

Use mocked or synthetic data for development and testing.

The user will perform manual live validation separately.

## 14. Documentation

Append this prompt to docs/development_prompts.md.

Add a concise implementation report to docs/implementation_notes.md.

Document:

- Dependency installation.
- Application launch command.
- Runtime directory behavior.
- UI navigation.
- Live progress implementation.
- API usage safeguards.
- Manual validation steps.
- Known limitations.

Defer comprehensive README and reflection work to the final documentation increment.

## 15. Final Report

Provide a concise report containing:

1. UI features implemented.
2. Files created and modified.
3. Existing backend components reused.
4. Dependency changes.
5. How genuine live progress is displayed.
6. How automatic and duplicate API requests are prevented.
7. Test results.
8. Installation and launch commands for Windows PowerShell.
9. Manual validation instructions.
10. Known limitations.
11. Confirmation that no real API requests were made.
12. Confirmation that no real credentials were accessed.

Keep the implementation proportional to the assessment bonus.

Do not commit or push.

Stop after completing Increment 9A. Do not proceed to authentication, role-based portals, human approval workflows or final documentation.
````
