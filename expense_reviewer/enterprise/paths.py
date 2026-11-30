"""Where the portal keeps its data. It never writes into ``data/``.

The portal has its own runtime directory, so that the assessment tools, which
have no login, do not show portal claims unless somebody points them at it.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..config import PROJECT_ROOT, ConfigError, Paths
from ..ui_service import PROTECTED_DIRECTORIES

RUNTIME_VARIABLE = "EXPENSE_PORTAL_RUNTIME_DIR"
DEFAULT_RUNTIME_DIR = PROJECT_ROOT / "portal_runtime"


@dataclass(frozen=True)
class PortalPaths(Paths):
    """``Paths`` whose employee directory includes administrative changes.

    ``employees_file`` is generated from the supplied file plus the portal's
    administration events, so intake, the policy engine, the agent's tools and
    the save gate all see the same records through their usual code.
    """

    @property
    def portal(self) -> Path:
        return self.runtime_dir / "portal"

    @property
    def accounts_file(self) -> Path:
        return self.portal / "accounts.json"

    @property
    def events(self) -> Path:
        """Append-only event records, one file per event."""
        return self.portal / "events"

    @property
    def reference(self) -> Path:
        return self.portal / "reference"

    @property
    def employees_file(self) -> Path:
        return self.reference / "employees.json"

    @property
    def base_employees_file(self) -> Path:
        """The supplied assessment data. Read only."""
        return self.data_dir / "employees.json"


def runtime_paths(environ: Mapping[str, str]) -> PortalPaths:
    chosen = environ.get(RUNTIME_VARIABLE)
    directory = (Path(chosen) if chosen else DEFAULT_RUNTIME_DIR).resolve()
    for protected in PROTECTED_DIRECTORIES:
        if directory.is_relative_to(protected.resolve()):
            raise ConfigError(f"{RUNTIME_VARIABLE} must not be inside {protected.name}/")
    return PortalPaths(runtime_dir=directory)
