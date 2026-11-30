"""The tests. Importing this package stops them reading the real ``.env`` file.

The audit hook covers every ``open`` in this process. It does not reach child
processes: one that can load settings must import this package too, or point
``config.ENV_FILE`` elsewhere.
"""

import os
import sys
from pathlib import Path

_REAL_ENV_FILE = os.path.normcase(str(Path(__file__).resolve().parent.parent / ".env"))


def _refuse_the_real_env_file(event, arguments):
    if event != "open" or not isinstance(arguments[0], (str, bytes, os.PathLike)):
        return
    path = os.fsdecode(arguments[0])
    if os.path.basename(path).lower() == ".env":
        if os.path.normcase(os.path.abspath(path)) == _REAL_ENV_FILE:
            raise AssertionError("a test tried to open the real .env file")


sys.addaudithook(_refuse_the_real_env_file)
