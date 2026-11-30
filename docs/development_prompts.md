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
