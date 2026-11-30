"""Local accounts, password hashing, sessions and role-based permissions.

Services do not accept a user object from their caller. They take a session
token and ask ``AuthService.require`` for the user behind it, which reads the
account again every time: deactivation, a role change or a password reset takes
effect on the next protected action.

Passwords are stored only as salted scrypt hashes. Sessions exist only in the
memory of the server process.
"""

import hashlib
import hmac
import json
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum

from ..models import format_timestamp
from ..storage import (
    CorruptFile,
    MissingFile,
    StorageError,
    contained_directory,
    read_json,
    replace_file_atomically,
)
from . import directory, eventlog
from .paths import PortalPaths

AUTH_STREAM = ("auth",)
MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 128
USERNAME_PATTERN = re.compile(r"[a-z][a-z0-9._-]{2,39}")
IDLE_TIMEOUT = timedelta(minutes=30)
SESSION_LIFETIME = timedelta(hours=8)
MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=5)

# scrypt cost: about 16 MB and a few tens of milliseconds per check.
_N, _R, _P = 2**14, 8, 1
LOGIN_FAILED = "Invalid username or password, or the account cannot sign in."


class Role(Enum):
    EMPLOYEE = "employee"
    FINANCE = "finance_reviewer"
    ADMIN = "administrator"

    @property
    def label(self) -> str:
        return {"employee": "Employee", "finance_reviewer": "Finance Reviewer",
                "administrator": "Administrator"}[self.value]


class Permission(Enum):
    CLAIM_SUBMIT_OWN = "Submit own expense claims"
    CLAIM_VIEW_OWN = "View own claims and published decisions"
    CLAIM_UPDATE_OWN = "Add comments and information to own claims"
    CHAT_EMPLOYEE = "Use the employee AI chat"
    CLAIM_VIEW_ALL = "View all claims, AI recommendations and internal records"
    AI_REVIEW = "Run AI reviews and reevaluations"
    CHAT_FINANCE = "Use the finance AI chat"
    DECISION_RECORD = "Record human decisions"
    DECISION_PUBLISH = "Publish decisions to employees"
    EMPLOYEE_MANAGE = "Manage employee records"
    ACCOUNT_MANAGE = "Manage accounts, roles and credentials"
    PREAPPROVAL_MANAGE = "Manage pre-approval records"
    AUDIT_VIEW = "View audit activity and AI cost monitoring"


# Fixed and explicit. An administrator has no finance permission.
ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.EMPLOYEE: frozenset(
        (
            Permission.CLAIM_SUBMIT_OWN,
            Permission.CLAIM_VIEW_OWN,
            Permission.CLAIM_UPDATE_OWN,
            Permission.CHAT_EMPLOYEE,
        )
    ),
    Role.FINANCE: frozenset(
        (
            Permission.CLAIM_VIEW_ALL,
            Permission.AI_REVIEW,
            Permission.CHAT_FINANCE,
            Permission.DECISION_RECORD,
            Permission.DECISION_PUBLISH,
        )
    ),
    Role.ADMIN: frozenset(
        (
            Permission.EMPLOYEE_MANAGE,
            Permission.ACCOUNT_MANAGE,
            Permission.PREAPPROVAL_MANAGE,
            Permission.AUDIT_VIEW,
        )
    ),
}


class AuthError(Exception):
    """The message is safe to show."""


class AuthenticationError(AuthError):
    """Nobody is signed in, or the sign-in failed."""


class AuthorizationError(AuthError):
    """The signed-in user may not do this."""


# --- Passwords ----------------------------------------------------------------


def password_problem(password: object) -> str | None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        return f"a password needs at least {MIN_PASSWORD_LENGTH} characters"
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"a password has at most {MAX_PASSWORD_LENGTH} characters"
    return None


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32
    )


def hash_password(password: str) -> str:
    problem = password_problem(password)
    if problem is not None:
        raise AuthError(problem)
    return _salted_hash(password)


def hash_public_demo_password(password: str) -> str:
    """The same hash without the length rule, which the published local demo
    passwords do not meet. Only demo mode's account setup may use this."""
    return _salted_hash(password)


def _salted_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _N, _R, _P)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt" or len(password) > MAX_PASSWORD_LENGTH:
            return False
        computed = _scrypt(password, bytes.fromhex(salt), int(n), int(r), int(p))
        return hmac.compare_digest(computed, bytes.fromhex(digest))
    except (ValueError, TypeError, AttributeError, UnicodeError, MemoryError):
        return False


def generate_password() -> str:
    return secrets.token_urlsafe(12)


_DUMMY_HASH = hash_password(generate_password())


# --- Accounts -----------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    username: str
    display_name: str
    role: str
    active: bool
    employee_id: str | None
    password_hash: str
    # Raised by every change of access, which ends the account's sessions.
    credential_version: int
    created_at: str


class AccountStore:
    """All accounts in one git-ignored file, replaced atomically."""

    def __init__(self, paths: PortalPaths) -> None:
        self._paths = paths

    def _path(self):
        return contained_directory(self._paths, self._paths.portal) / "accounts.json"

    def load(self) -> dict[str, Account]:
        try:
            content = read_json(self._path())
        except MissingFile:
            return {}
        try:
            accounts = {a["username"]: Account(**a) for a in content["accounts"]}
            if len(accounts) != len(content["accounts"]):
                raise ValueError
            for account in accounts.values():
                Role(account.role)
                if type(account.active) is not bool:
                    raise ValueError
        except (KeyError, TypeError, ValueError):
            raise CorruptFile("the account file is not valid") from None
        return accounts

    def save(self, accounts: dict[str, Account]) -> None:
        content = {"accounts": [asdict(a) for _, a in sorted(accounts.items())]}
        try:
            replace_file_atomically(
                self._path(), json.dumps(content, ensure_ascii=False, indent=2) + "\n"
            )
        except OSError as error:
            raise StorageError(f"accounts cannot be saved ({error.strerror})") from None


# --- Users and sessions -------------------------------------------------------


@dataclass(frozen=True)
class User:
    """The signed-in user as the account and directory stand now."""

    username: str
    display_name: str
    role: Role
    employee_id: str | None
    # The directory spelling, which claim ownership is compared with.
    employee_name: str | None

    @property
    def permissions(self) -> frozenset[Permission]:
        return ROLE_PERMISSIONS[self.role]

    def can(self, permission: Permission) -> bool:
        return permission in self.permissions


@dataclass
class _Session:
    username: str
    credential_version: int
    created: datetime
    last_seen: datetime


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AuthService:
    def __init__(
        self, paths: PortalPaths, clock: Callable[[], datetime] = _utc_now
    ) -> None:
        self.paths = paths
        self.accounts = AccountStore(paths)
        self._clock = clock
        self._lock = threading.RLock()
        self._sessions: dict[str, _Session] = {}
        self._failures: dict[str, tuple[int, datetime]] = {}

    def audit(self, event: str, username: str, **details: str) -> None:
        eventlog.append(
            self.paths,
            AUTH_STREAM,
            {"type": event, "actor": username, **details},
            self._clock,
        )

    def _user(self, account: Account) -> User | None:
        """None if this account may not be used now."""
        if not account.active:
            return None
        role = Role(account.role)
        employee = None
        if account.employee_id is not None:
            employee = directory.find(self.paths, account.employee_id)
            if employee is None or not employee.active:
                return None
        if role is Role.EMPLOYEE and employee is None:
            return None
        return User(
            account.username,
            account.display_name,
            role,
            account.employee_id,
            None if employee is None else employee.name,
        )

    def login(self, username: str, password: str) -> str:
        """Return a new session token, or raise AuthenticationError."""
        name = (username or "").strip().lower()
        with self._lock:
            now = self._clock()
            account = self.accounts.load().get(name)
            # An unknown name is not logged: it could be a mistyped password.
            logged = name if account else "[unknown]"
            count, last = self._failures.get(name, (0, now))
            if count >= MAX_FAILED_LOGINS and now - last < LOCKOUT:
                self.audit("login_blocked", logged)
                raise AuthenticationError(
                    "Too many failed attempts. Wait a few minutes and try again."
                )
            # A hash is checked even for an unknown name, to take the same time.
            matches = verify_password(
                password or "", account.password_hash if account else _DUMMY_HASH
            )
            if not (matches and account and self._user(account)):
                if count >= MAX_FAILED_LOGINS:
                    count = 0
                self._failures[name] = (count + 1, now)
                self.audit("login_failed", logged)
                raise AuthenticationError(LOGIN_FAILED)
            self._failures.pop(name, None)
            token = secrets.token_urlsafe(32)
            self.audit("login_succeeded", name)
            self._sessions[token] = _Session(
                name, account.credential_version, now, now
            )
            return token

    def logout(self, token: str | None) -> None:
        with self._lock:
            session = self._sessions.pop(token, None)
        if session is not None:
            self.audit("logout", session.username)

    def user(self, token: str | None) -> User:
        """The user of a live session, checked against the account as it is now."""
        with self._lock:
            session = self._sessions.get(token) if token else None
            if session is None:
                raise AuthenticationError("Please sign in.")
            now = self._clock()
            reason = None
            user = None
            if (
                now - session.last_seen > IDLE_TIMEOUT
                or now - session.created > SESSION_LIFETIME
            ):
                reason = "session_expired"
            else:
                account = self.accounts.load().get(session.username)
                if (
                    account is None
                    or account.credential_version != session.credential_version
                    or (user := self._user(account)) is None
                ):
                    reason = "session_revoked"
            if reason is not None:
                del self._sessions[token]
                self.audit(reason, session.username)
                raise AuthenticationError(
                    "Your session ended. Sign in again, or contact an administrator."
                )
            session.last_seen = now
            return user

    def require(self, token: str | None, permission: Permission) -> User:
        """The gate of every protected service call."""
        user = self.user(token)
        if not user.can(permission):
            self.audit("access_denied", user.username, permission=permission.name)
            raise AuthorizationError("You are not allowed to do this.")
        return user

    # --- Account changes (callers authorize; see admin_service) -------------

    def new_account(
        self,
        username: str,
        display_name: str,
        role: Role,
        employee_id: str | None,
        password: str,
        *,
        hasher: Callable[[str], str] = hash_password,
    ) -> Account:
        with self._lock:
            accounts = self.accounts.load()
            if not USERNAME_PATTERN.fullmatch(username):
                raise AuthError(
                    "a username has 3 to 40 lower-case letters, digits, dots, "
                    "hyphens or underscores, and starts with a letter"
                )
            if username in accounts:
                raise AuthError("this username is already used")
            if role is Role.EMPLOYEE and employee_id is None:
                raise AuthError("an employee account needs an employee record")
            if employee_id is not None and any(
                a.employee_id == employee_id for a in accounts.values()
            ):
                raise AuthError("this employee already has an account")
            account = Account(
                username=username,
                display_name=display_name.strip() or username,
                role=role.value,
                active=True,
                employee_id=employee_id,
                password_hash=hasher(password),
                credential_version=1,
                created_at=format_timestamp(self._clock()),
            )
            self.accounts.save({**accounts, username: account})
            return account

    def change_account(self, username: str, **changes: object) -> Account:
        """Change access. Every session of the account ends."""
        with self._lock:
            accounts = self.accounts.load()
            account = accounts.get(username)
            if account is None:
                raise AuthError("there is no such account")
            changed = replace(
                account,
                credential_version=account.credential_version + 1,
                **changes,
            )
            self._require_an_administrator({**accounts, username: changed})
            self.accounts.save({**accounts, username: changed})
            self._failures.pop(username, None)
            return changed

    def _require_an_administrator(self, accounts: dict[str, Account]) -> None:
        if not any(
            a.role == Role.ADMIN.value and self._user(a) is not None
            for a in accounts.values()
        ):
            raise AuthError("the last active administrator cannot lose access")

    def check_keeps_an_administrator(self, without_employee_id: str) -> None:
        """Refuse before deactivating an employee that is the only administrator."""
        accounts = self.accounts.load()
        if any(a.role == Role.ADMIN.value for a in accounts.values()):
            self._require_an_administrator(
                {
                    name: a
                    for name, a in accounts.items()
                    if a.employee_id != without_employee_id
                }
            )
