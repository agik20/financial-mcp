"""SQLite database path resolution for the dataset registry.

Phase 9.3 (F4 / B1): the registry database is operator data, so its
default location must be a writable per-user application data directory —
never a path relative to the installed package (site-packages is not
writable and is not where operator data lives).

Resolution order (deterministic, no filesystem access at import time):

1. Explicit ``db_path`` constructor argument (wins over everything).
2. ``FINANCIAL_MCP_DB_PATH`` environment variable.  Relative paths are
   resolved against the current working directory.
3. Platform-specific per-user application data directory:
   - Windows: ``%LOCALAPPDATA%\\FinancialMCP\\datasets.sqlite3``
   - macOS:   ``~/Library/Application Support/financial-mcp/datasets.sqlite3``
   - POSIX:   ``$XDG_DATA_HOME/financial-mcp/datasets.sqlite3`` or
              ``~/.local/share/financial-mcp/datasets.sqlite3``

Legacy compatibility (B1.4–B1.6): a repository-root ``datasets.sqlite3``
created by earlier versions is *not* silently ignored.  When resolution
falls through to the platform directory (priority 3), the platform
database does not exist yet, and a legacy repository-root database does
exist, :class:`LegacyDatabaseFoundError` is raised instead of silently
creating a brand-new empty registry next to the operator's real data.
The operator migrates explicitly with ``scripts/migrate_legacy_db.py`` or
points ``FINANCIAL_MCP_DB_PATH`` at the legacy file.
"""

import os
import sys
from pathlib import Path

__all__ = [
    "ENV_VAR",
    "LegacyDatabaseFoundError",
    "check_legacy_database",
    "default_data_dir",
    "legacy_repo_root_db_path",
    "resolve_db_path",
    "sqlite_readonly_uri",
]

ENV_VAR = "FINANCIAL_MCP_DB_PATH"
DB_FILENAME = "datasets.sqlite3"


class LegacyDatabaseFoundError(RuntimeError):
    """A legacy repository-root registry exists but the resolved default
    platform database does not.

    Raised instead of silently creating an empty database (B1.5).  The
    message names both paths and the migration command.
    """

    def __init__(self, legacy_path: str, resolved_path: str) -> None:
        self.legacy_path = legacy_path
        self.resolved_path = resolved_path
        super().__init__(
            "legacy dataset registry found at "
            f"{legacy_path!r} but the configured default database "
            f"{resolved_path!r} does not exist. Refusing to silently create "
            "an empty registry. Either migrate the legacy database with "
            "`python scripts/migrate_legacy_db.py` or set "
            f"{ENV_VAR} to the legacy path to keep using it in place."
        )


def default_data_dir() -> Path:
    """Return the platform-specific per-user application data directory."""
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "FinancialMCP"
        return Path.home() / "AppData" / "Local" / "FinancialMCP"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "financial-mcp"
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "financial-mcp"
    return Path.home() / ".local" / "share" / "financial-mcp"


def legacy_repo_root_db_path() -> Path:
    """Return the repository-root ``datasets.sqlite3`` location (if any).

    For an installed wheel this path is inside site-packages and simply
    does not exist — the legacy check is then a no-op.
    """
    return Path(__file__).resolve().parent.parent.parent / DB_FILENAME


def _default_platform_db_path() -> Path:
    return default_data_dir() / DB_FILENAME


def resolve_db_path(explicit: str = "") -> str:
    """Resolve the registry database path per the Phase 9.3 order.

    ``explicit`` is the constructor argument; an empty string means "not
    supplied".  No directory is created here — creation is lazy on first
    write in :class:`~financial_mcp.datasets.repository.DatasetRepository`.
    """
    if explicit:
        return os.path.expanduser(explicit)
    env = os.environ.get(ENV_VAR, "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(_default_platform_db_path())


def sqlite_readonly_uri(path: str) -> str:
    """Build a SQLite read-only URI for a filesystem path safely.

    ``Path.as_uri`` encodes URI-significant characters and handles native
    Windows drive paths. ``absolute`` avoids requiring the target to exist.
    """
    return f"{Path(path).absolute().as_uri()}?mode=ro"


def resolve_or_raise(explicit: str = "") -> str:
    """Resolve the path and run the B1.5 legacy-database guard.

    Convenience entry point for :class:`DatasetRepository` so the
    constructor has one call site.  The guard fires only when the path
    came from the platform default (neither *explicit* nor the env var).
    """
    resolved = resolve_db_path(explicit)
    from_default = not explicit and not os.environ.get(ENV_VAR, "").strip()
    check_legacy_database(resolved, explicit=not from_default)
    return resolved


def check_legacy_database(resolved: str, explicit: bool) -> None:
    """Raise :class:`LegacyDatabaseFoundError` when a legacy DB would be
    silently bypassed by creating a fresh empty default database (B1.5).

    Fires only when *explicit* is False (neither constructor argument nor
    ``FINANCIAL_MCP_DB_PATH`` supplied a path), the resolved default does
    not exist, and a legacy repository-root database does exist.
    """
    if explicit:
        return
    resolved_p = Path(resolved)
    if resolved_p.exists():
        return
    # An installed wheel has no repository root.  The adjacent pyproject
    # marker distinguishes a source checkout from site-packages, where a
    # similarly named file must not be treated as the operator's legacy DB.
    source_root = Path(__file__).resolve().parent.parent.parent
    if not (source_root / "pyproject.toml").is_file():
        return
    legacy = legacy_repo_root_db_path()
    if legacy.exists():
        raise LegacyDatabaseFoundError(str(legacy), resolved)
