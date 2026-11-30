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
