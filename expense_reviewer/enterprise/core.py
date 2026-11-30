"""The shared state of one portal: its paths, authentication and write lock."""

import threading
from collections.abc import Callable
from datetime import datetime, timezone

from . import directory, eventlog
from .auth import AuthService
from .paths import PortalPaths


class ServiceError(Exception):
    """A request that was refused for a business reason. Safe to show."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Portal:
    def __init__(
        self, paths: PortalPaths, clock: Callable[[], datetime] = _utc_now
    ) -> None:
        self.paths = paths
        self.clock = clock
        # Serializes "check, then write" steps within this server process.
        self.lock = threading.RLock()
        directory.sync_effective_file(paths)
        self.auth = AuthService(paths, clock)

    def append(self, stream: tuple[str, ...], event: dict) -> dict:
        return eventlog.append(self.paths, stream, event, self.clock)

    def events(self, *stream: str) -> list[dict]:
        return eventlog.read(self.paths, stream)


_PORTALS: dict[PortalPaths, Portal] = {}
_PORTALS_LOCK = threading.Lock()


def get_portal(paths: PortalPaths) -> Portal:
    """One portal per runtime directory in this process, so sessions persist
    across Streamlit's reruns."""
    with _PORTALS_LOCK:
        if paths not in _PORTALS:
            _PORTALS[paths] = Portal(paths)
        return _PORTALS[paths]
