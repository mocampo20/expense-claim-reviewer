"""Run the real command line in its own process, against a **simulated** CLI.

    python -m tests.session_process <missing .env> <command line arguments...>

The application's process, its files and its restart are real. The Claude CLI is
the fake one, so this does **not** show that a live SDK session is resumed. The
fake "remembers" only what it reads from the synthetic transcript on disk of the
session the application asks it to continue.
"""

import json
import os
import pathlib
import re
import sys
import types

# Importing ``tests`` also stops this process opening the real .env file.
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from expense_reviewer import config, review_cli, sessions
from expense_reviewer.cli import main
from expense_reviewer.config import Paths
from expense_reviewer.review_context import ReviewContext, TurnMode
from tests.fake_cli import ScriptedCli, good_run, read_transcript
from tests.followup_helpers import SAVED
from tests.gate_helpers import SAMPLE_REPLIES, TRIPWIRE_NOTES
from tests.sample_facts import SAMPLE_FACTS

CLAIM = "CLM-3001"
CODE_WORD = re.compile(r"code word is ([A-Z-]+)")


def no_real_cli(*_args, **_kwargs):
    raise AssertionError("a test tried to start the real CLI")


async def recall(driver):
    """Answer with a detail found only in the resumed session's history."""
    await driver.init()
    await driver.ok(SAVED, driver.claim)
    history = read_transcript(driver.context.paths, driver.cli.persist["parent"])
    words = CODE_WORD.findall(json.dumps(history))
    detail = f"You gave the code word {words[0]}." if words else "No code word yet."
    driver.result(result=detail, num_turns=2)


def run(argv):
    env_file, *arguments = argv
    config.ENV_FILE = pathlib.Path(env_file)
    SubprocessCLITransport.connect = no_real_cli
    paths = Paths(runtime_dir=pathlib.Path(arguments[1]))
    case = types.SimpleNamespace(
        facts={**SAMPLE_FACTS[CLAIM], "tripwire_notes": TRIPWIRE_NOTES[CLAIM]},
        reply=SAMPLE_REPLIES[CLAIM],
    )
    contexts = []
    start = ReviewContext.start.__func__

    def remember(cls, *args, **kwargs):
        contexts.append(start(cls, *args, **kwargs))
        return contexts[-1]

    ReviewContext.start = classmethod(remember)

    def transport():
        context = contexts[-1]
        if context.mode is TurnMode.REVIEW:
            return ScriptedCli(context, case, good_run, persist={"parent": None})
        head = sessions.load_record(paths, CLAIM).session_id
        return ScriptedCli(context, case, recall, persist={"parent": head})

    review_cli.transport_factory = transport
    code = main(arguments)
    print(f"PROCESS {os.getpid()}")
    return code


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
