"""Centralised configuration constants for the financial-mcp package.

All Elasticsearch connection settings, index names, and data file paths
are defined here so that other modules import a single source of truth.
A `.env` file at the project root (the directory containing the
``financial_mcp/`` package) is loaded at import time via python-dotenv;
shell environment variables take precedence over `.env` values.
"""

import os
import time
from typing import Optional

from dotenv import load_dotenv

# Derive the project root from this file's location so that .env
# discovery is deterministic and independent of the process cwd.
# financial_mcp/config.py → financial_mcp/ → project root
_PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
_ENV_FILE = os.path.join(_PROJECT_ROOT, ".env")

# Load the project .env if it exists.  Existing shell environment
# variables take precedence (override=False).  A missing file is
# not an error.
load_dotenv(dotenv_path=_ENV_FILE, override=False)

# --- Elasticsearch -----------------------------------------------------------
ES_HOST: str = os.getenv("ES_HOST", "http://localhost:9200")
ES_API_KEY: Optional[str] = os.getenv("ES_API_KEY")
ES_INTEGRATION_OPT_IN: str = os.getenv("FINANCIAL_MCP_ES_INTEGRATION", "")

# The application queries the stable alias below -- never a physical index.
ES_INDEX: str = "financial-transactions-active"

# Versioned physical indexes are named with the prefix below.
ES_INDEX_PREFIX: str = "financial-transactions"

# Legacy concrete index that predates the alias. It may hold data the owner
# wants to keep; ingestion never deletes it automatically.
LEGACY_ES_INDEX: str = "financial-transactions"


def _sanitize_name(name: str) -> str:
    """Lowercase, strip unsafe characters, enforce ES naming rules."""
    import re
    s = name.strip().lower().replace(" ", "-")
    s = re.sub(r"[^a-z0-9\-_]", "", s)
    s = s.lstrip("._-")
    if not s:
        raise ValueError(f"index/alias name {name!r} is not ES-safe")
    return s[:255]


def dataset_alias_name(dataset_id: str) -> str:
    """Dataset-specific active alias, e.g. ``financial-ds_a001-active``."""
    return _sanitize_name(f"financial-{dataset_id}-active")


def dataset_index_prefix(dataset_id: str) -> str:
    """Dataset-specific physical index prefix, e.g. ``financial-ds_a001``."""
    return _sanitize_name(f"financial-{dataset_id}")


def generate_physical_index_name(
    existing: Optional[set] = None,
    *,
    prefix: str = ES_INDEX_PREFIX,
) -> str:
    """Return a deterministic, collision-resistant physical index name.

    The name is ``{prefix}-{YYYYMMDD-HHMMSS}-{seq}``.  The timestamp suffix
    means two ingestion runs started in the same second still get distinct
    names, and a set of already-known names (e.g. live indices or aliases) can
    be checked before creation so a stale name is never reused.

    Args:
        existing: Optional set of index names already in the cluster.  If the
            generated name collides with one of them, the sequence is bumped
            until it is unique.
        prefix: Index-name prefix; defaults to the global ``ES_INDEX_PREFIX``.
            Per-dataset naming passes ``dataset_index_prefix(dataset_id)``.

    Returns:
        A physical index name that does not collide with *existing*.
    """
    base = f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}"
    existing = existing or set()
    candidate = base
    seq = 0
    while candidate in existing:
        seq += 1
        candidate = f"{base}-{seq:02d}"
    return candidate

# --- Data files ---------------------------------------------------------------
# NOTE: the filenames intentionally contain a *double* space
#       ("Finance  -") -- do NOT "fix" this.
_PACKAGE_DIR: str = os.path.dirname(__file__)

_DATA_DIR: str = os.path.normpath(os.path.join(_PACKAGE_DIR, "..", "data"))

DATA_FILE_PATH: str = os.path.join(
    _DATA_DIR, "Daily Household Transactions.csv.json",
)
DATA_CSV_PATH: str = os.path.join(
    _DATA_DIR, "Daily Household Transactions.csv",
)
