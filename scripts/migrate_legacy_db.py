#!/usr/bin/env python3
"""Safely copy a legacy dataset registry into the platform data directory.

Discovery is read-only. Migration copies through SQLite's backup API into a
temporary sibling file, verifies the copied database, and only then publishes
it at the target path. The source is never modified and existing targets are
never overwritten.
"""

import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from financial_mcp.datasets.db_path import (  # noqa: E402
    legacy_repo_root_db_path,
    resolve_db_path,
    sqlite_readonly_uri,
)
from financial_mcp.datasets.repository import SCHEMA_VERSION  # noqa: E402


def _readonly_uri(path: Path) -> str:
    """Return a SQLite read-only URI with filesystem characters encoded."""
    return sqlite_readonly_uri(str(path))


def discover(
    legacy_override: Optional[str] = None,
    target_override: Optional[str] = None,
) -> Tuple[Path, Path]:
    legacy = Path(legacy_override) if legacy_override else legacy_repo_root_db_path()
    target = Path(target_override) if target_override else Path(resolve_db_path())
    return legacy, target


def needs_migration(legacy: Path, target: Path) -> bool:
    return legacy.exists() and not target.exists()


def _schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM _meta WHERE key='schema_version'"
    ).fetchone()
    if row is None:
        raise ValueError("database has no schema_version in _meta")
    try:
        return int(row[0])
    except (TypeError, ValueError) as exc:
        raise ValueError("database schema_version is not an integer") from exc


def _table_rows(conn: sqlite3.Connection, table: str) -> Tuple[Tuple[object, ...], ...]:
    return tuple(tuple(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid'))


def _verify_copy(source: Path, temporary: Path) -> int:
    """Verify SQLite integrity, supported schema version, and registry rows."""
    source_conn = sqlite3.connect(_readonly_uri(source), uri=True)
    copy_conn = sqlite3.connect(_readonly_uri(temporary), uri=True)
    try:
        for label, conn in (("source", source_conn), ("copy", copy_conn)):
            result = conn.execute("PRAGMA integrity_check").fetchone()
            if result is None or result[0] != "ok":
                raise ValueError(f"{label} database integrity_check failed: {result}")

        source_version = _schema_version(source_conn)
        copy_version = _schema_version(copy_conn)
        if source_version != copy_version:
            raise ValueError(
                f"schema version mismatch: source={source_version}, copy={copy_version}"
            )
        if not 1 <= source_version <= SCHEMA_VERSION:
            raise ValueError(
                f"unsupported schema version {source_version}; "
                f"this code supports through {SCHEMA_VERSION}"
            )

        for table in ("_meta", "datasets", "ingestion_history"):
            source_rows = _table_rows(source_conn, table)
            copy_rows = _table_rows(copy_conn, table)
            if source_rows != copy_rows:
                raise ValueError(f"data verification failed for table {table}")
        return len(_table_rows(copy_conn, "datasets"))
    finally:
        source_conn.close()
        copy_conn.close()


def migrate(legacy: Path, target: Path, force: bool = False) -> int:
    """Copy and verify a registry, refusing all existing targets.

    ``force`` remains accepted for compatibility with callers but has no
    destructive meaning; an existing target is always refused.
    """
    del force
    if not legacy.is_file():
        print(f"No legacy database at {legacy} — nothing to migrate.")
        return 0
    if target.exists():
        print(f"Target already exists at {target}. Refusing to overwrite it.")
        return 1

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".migrate-tmp", dir=str(target.parent)
    )
    os.close(fd)
    temporary = Path(temp_name)
    try:
        source_conn = sqlite3.connect(_readonly_uri(legacy), uri=True)
        destination = sqlite3.connect(str(temporary))
        try:
            source_conn.backup(destination)
        finally:
            destination.close()
            source_conn.close()

        dataset_count = _verify_copy(legacy, temporary)
        # Publish atomically without clobbering a target created concurrently.
        # A same-directory hard link is an atomic create-if-absent operation;
        # the verified file is fully visible before the temporary name is
        # removed. Existing targets therefore remain untouched even in a race.
        os.link(temporary, target)
        temporary.unlink()
        print(
            f"Migrated {dataset_count} dataset rows from {legacy} to {target}; "
            "source left untouched."
        )
        return 0
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Migration failed: {exc}")
        return 1
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--discover", action="store_true", help="show legacy and target paths")
    parser.add_argument("--migrate", action="store_true", help="copy and verify the legacy database")
    parser.add_argument("--legacy", default=None, help="override legacy database path")
    parser.add_argument("--target", default=None, help="override target database path")
    # Kept solely so old invocations fail safely instead of becoming an
    # argparse surprise. It never permits replacement.
    parser.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    legacy, target = discover(args.legacy, args.target)
    if args.migrate:
        return migrate(legacy, target)

    print(f"legacy: {legacy} ({'exists' if legacy.exists() else 'absent'})")
    print(f"target: {target} ({'exists' if target.exists() else 'absent'})")
    if needs_migration(legacy, target):
        print("Migration required; run with --migrate.")
        return 2
    print("No migration needed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
