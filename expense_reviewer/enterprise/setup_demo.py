"""Create local demo accounts for testing the portal.

    python -m expense_reviewer.enterprise.setup_demo --import-samples

One administrator, one finance reviewer and one account per employee in the
supplied directory. Each new account gets a random password, printed once and
stored only as a hash. Existing accounts are left alone unless
``--reset-passwords`` is given. For local testing only.
"""

import argparse
import os
import re
import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path

from .. import ui_service
from ..config import PROJECT_ROOT, ConfigError
from ..storage import StorageError, contained_directory, replace_file_atomically
from . import directory
from .auth import (
    AuthError,
    Role,
    generate_password,
    hash_password,
    hash_public_demo_password,
)
from .core import Portal
from .paths import RUNTIME_VARIABLE, PortalPaths, runtime_paths

ACTOR = "demo-setup"

# Public demo mode (``portal.py -- --demo``): fixed, published credentials for
# local assessment only. They are kept apart from the normal portal runtime, in a
# directory marked so that the portal opens it in demo mode only.
PUBLIC_DEMO_RUNTIME_DIR = PROJECT_ROOT / "portal_demo_runtime"
PUBLIC_DEMO_MARKER = "public-demo-mode"
PUBLIC_DEMO_EMPLOYEE = "Daniel Okafor"
# Every supplied employee's demo account has this password.
PUBLIC_DEMO_EMPLOYEE_PASSWORD = "employee"
# (username, password, display name, role)
PUBLIC_DEMO_ACCOUNTS = (
    ("admin", "admin", "Demo Administrator", Role.ADMIN),
    ("finance", "finance", "Demo Finance Reviewer", Role.FINANCE),
    ("employee", PUBLIC_DEMO_EMPLOYEE_PASSWORD, PUBLIC_DEMO_EMPLOYEE, Role.EMPLOYEE),
)


def is_public_demo_runtime(paths: PortalPaths) -> bool:
    return (paths.portal / PUBLIC_DEMO_MARKER).exists()


def initialize_public_demo(portal: Portal) -> None:
    """Create whichever public demo accounts are missing. Existing accounts are
    never changed, and a runtime that has other accounts is refused."""
    with portal.lock:
        if not is_public_demo_runtime(portal.paths):
            if portal.auth.accounts.load():
                raise ConfigError(
                    "demo mode needs its own runtime directory, and this one "
                    f"already has accounts. Unset {RUNTIME_VARIABLE} or point it "
                    "at an empty directory."
                )
            folder = contained_directory(portal.paths, portal.paths.portal)
            replace_file_atomically(
                folder / PUBLIC_DEMO_MARKER, "Public demo credentials. Local only.\n"
            )
        employee = directory.find_by_name(portal.paths, PUBLIC_DEMO_EMPLOYEE)
        if employee is None:
            raise ConfigError("the sample employee for demo mode is missing")
        wanted = [
            (u, secret, display, role,
             employee.employee_id if role is Role.EMPLOYEE else None)
            for u, secret, display, role in PUBLIC_DEMO_ACCOUNTS
        ]
        # The other supplied employees each get their own account. The one above
        # keeps its username, so it is skipped here by its employee number.
        wanted += [
            (username_for(e.name), PUBLIC_DEMO_EMPLOYEE_PASSWORD, e.name,
             Role.EMPLOYEE, e.employee_id)
            for e in directory.employees(portal.paths).values()
            if e.origin == directory.ORIGIN_SUPPLIED
        ]
        for username, secret, display, role, employee_id in wanted:
            accounts = portal.auth.accounts.load()
            if username in accounts or (
                employee_id
                and any(a.employee_id == employee_id for a in accounts.values())
            ):
                continue
            portal.auth.new_account(
                username, display, role, employee_id, secret,
                hasher=hash_public_demo_password,
            )
            portal.append(
                directory.ADMIN_STREAM,
                {"type": "account_created", "actor": ACTOR, "username": username},
            )


def username_for(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", ".", ascii_name.casefold()).strip(".")[:40]


def initialize(
    portal: Portal,
    *,
    reset: bool = False,
    password: Callable[[], str] = generate_password,
) -> list[tuple[str, Role, str]]:
    """Returns (username, role, new password) for each account made or reset."""
    wanted = [
        ("admin", "Demo Administrator", Role.ADMIN, None),
        ("finance", "Demo Finance Reviewer", Role.FINANCE, None),
        *(
            (username_for(e.name), e.name, Role.EMPLOYEE, e.employee_id)
            for e in directory.employees(portal.paths).values()
            if e.origin == directory.ORIGIN_SUPPLIED
        ),
    ]
    changed = []
    with portal.lock:
        for username, display, role, employee_id in wanted:
            accounts = portal.auth.accounts.load()
            if username not in accounts:
                if any(
                    employee_id and a.employee_id == employee_id
                    for a in accounts.values()
                ):
                    continue
                secret = password()
                portal.auth.new_account(username, display, role, employee_id, secret)
                event = "account_created"
            elif reset:
                secret = password()
                portal.auth.change_account(
                    username, password_hash=hash_password(secret)
                )
                event = "password_reset"
            else:
                continue
            portal.append(
                directory.ADMIN_STREAM,
                {"type": event, "actor": ACTOR, "username": username},
            )
            changed.append((username, role, secret))
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m expense_reviewer.enterprise.setup_demo",
        description="Create local demo accounts for the expense portal.",
    )
    parser.add_argument(
        "--runtime-dir",
        type=Path,
        help=f"portal runtime directory (default: {RUNTIME_VARIABLE} or portal_runtime/)",
    )
    parser.add_argument(
        "--reset-passwords", action="store_true",
        help="give every demo account a new password",
    )
    parser.add_argument(
        "--import-samples", action="store_true",
        help="copy the sample claims into the portal's inbox (no AI review)",
    )
    args = parser.parse_args(argv)
    try:
        if args.runtime_dir is None:
            paths = runtime_paths(os.environ)
        else:
            paths = runtime_paths({RUNTIME_VARIABLE: str(args.runtime_dir)})
        portal = Portal(paths)
        changed = initialize(portal, reset=args.reset_passwords)
        print(f"Portal runtime directory: {paths.runtime_dir}")
        if changed:
            print("\nNew passwords. They are shown only now; only hashes are stored.\n")
            for username, role, secret in changed:
                print(f"  {username:<20} {role.label:<18} {secret}")
        else:
            print("The demo accounts already exist. Use --reset-passwords for new ones.")
        if args.import_samples:
            report = ui_service.import_samples(paths)
            print(
                f"\nSample claims: imported {report.imported}, already present "
                f"{report.unchanged}, refused {len(report.errors)}."
            )
    except (ConfigError, StorageError, AuthError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
