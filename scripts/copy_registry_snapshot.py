#!/usr/bin/env python3
"""Create a consistent SQLite registry backup or restore copy.

The destination must not exist. The source is opened read-only, copied with
SQLite's online backup API, checked for integrity and schema version, then
published atomically without replacing another file.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from financial_mcp.datasets.db_path import sqlite_readonly_uri
from financial_mcp.datasets.repository import SCHEMA_VERSION


def copy_registry(source: Path, target: Path) -> int:
    if not source.is_file():
        raise FileNotFoundError(f"source registry does not exist: {source}")
    if target.exists():
        raise FileExistsError(f"destination already exists: {target}")

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".snapshot-tmp", dir=target.parent,
    )
    os.close(fd)
    temporary = Path(temporary_name)
    source_db = sqlite3.connect(sqlite_readonly_uri(str(source)), uri=True)
    try:
        destination_db = sqlite3.connect(str(temporary))
        try:
            source_db.backup(destination_db)
        finally:
            destination_db.close()

        check_db = sqlite3.connect(sqlite_readonly_uri(str(temporary)), uri=True)
        try:
            source_integrity = source_db.execute("PRAGMA integrity_check").fetchone()
            integrity = check_db.execute("PRAGMA integrity_check").fetchone()
            if source_integrity is None or source_integrity[0] != "ok":
                raise ValueError(
                    f"source registry integrity_check failed: {source_integrity}"
                )
            if integrity is None or integrity[0] != "ok":
                raise ValueError(f"snapshot integrity_check failed: {integrity}")
            source_version_row = source_db.execute(
                "SELECT value FROM _meta WHERE key='schema_version'"
            ).fetchone()
            version_row = check_db.execute(
                "SELECT value FROM _meta WHERE key='schema_version'"
            ).fetchone()
            if (
                source_version_row is None
                or int(source_version_row[0]) != SCHEMA_VERSION
                or version_row is None
                or int(version_row[0]) != SCHEMA_VERSION
            ):
                raise ValueError(
                    "snapshot schema version is missing or does not match "
                    f"supported version {SCHEMA_VERSION}"
                )
            source_count = source_db.execute(
                "SELECT count(*) FROM datasets"
            ).fetchone()[0]
            target_count = check_db.execute(
                "SELECT count(*) FROM datasets"
            ).fetchone()[0]
            if source_count != target_count:
                raise ValueError("snapshot dataset count does not match source")
        finally:
            check_db.close()

        # Same-directory hard link is create-if-absent and atomic. It avoids
        # replacing a target created after the initial existence check.
        os.link(temporary, target)
        temporary.unlink()
        return int(source_count)
    finally:
        source_db.close()
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    try:
        count = copy_registry(args.source, args.target)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Registry copy failed: {exc}\n")
    print(f"Copied and verified {count} dataset rows to {args.target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
