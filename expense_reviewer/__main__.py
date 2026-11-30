"""Entry point for ``python -m expense_reviewer``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
