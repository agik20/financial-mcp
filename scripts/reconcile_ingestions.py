#!/usr/bin/env python3
"""Inspect or explicitly reconcile stuck dataset ingestions.

Inspection is read-only. Recovery is never chained automatically after
inspection. Apply uses the same host-local alias transition lock as ingestion
and re-reads Elasticsearch alias state while holding that lock.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from elasticsearch.exceptions import NotFoundError  # noqa: E402

from financial_mcp.datasets.db_path import (  # noqa: E402
    LegacyDatabaseFoundError,
    resolve_or_raise,
)
from financial_mcp.datasets.manager import DatasetManager, DatasetNotFound  # noqa: E402
from financial_mcp.datasets.models import DatasetStatus  # noqa: E402
from financial_mcp.es_client import DATASET_ID_RE, create_es_client, dataset_alias  # noqa: E402
from financial_mcp.ingest import _alias_transition_lock  # noqa: E402
from financial_mcp.datasets.repository import (  # noqa: E402
    SCHEMA_VERSION,
    CorruptDatasetRowError,
)


class RegistryInspectionError(RuntimeError):
    """Raised when a registry cannot be inspected without writing to it."""


def _require_rollback_journal_header(registry_path: Path) -> None:
    try:
        with registry_path.open("rb") as registry_file:
            header = registry_file.read(100)
    except OSError as exc:
        raise RegistryInspectionError(
            f"could not read SQLite header at {registry_path}: {exc}. "
            "Check the registry file read permissions."
        ) from exc

    if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        raise RegistryInspectionError(
            f"registry is not a valid SQLite database file: {registry_path}. "
            "Inspection did not open or modify it."
        )

    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        page_size = 65536
    if (
        page_size < 512
        or page_size > 65536
        or page_size & (page_size - 1)
    ):
        raise RegistryInspectionError(
            f"registry has an unsupported SQLite page size at {registry_path}. "
            "Inspection did not open or modify it."
        )

    journal_versions = header[18:20]
    if journal_versions == b"\x02\x02":
        raise RegistryInspectionError(
            f"registry uses SQLite WAL journal mode: {registry_path}. "
            "Inspection refuses to open it because SQLite may create or "
            "change -wal/-shm sidecars. Stop writers and use an approved "
            "maintenance procedure before retrying."
        )
    if journal_versions != b"\x01\x01":
        raise RegistryInspectionError(
            f"registry has unsupported SQLite read/write format versions "
            f"{journal_versions[0]}/{journal_versions[1]} at {registry_path}. "
            "Inspection did not open or modify it."
        )


def _open_inspection_manager() -> DatasetManager:
    try:
        db_path = resolve_or_raise()
    except LegacyDatabaseFoundError as exc:
        raise RegistryInspectionError(str(exc)) from exc

    registry_path = Path(db_path)
    if not registry_path.is_file():
        raise RegistryInspectionError(
            f"registry database does not exist: {registry_path}. "
            "Inspection is read-only and will not create it. Initialize the "
            "registry with the application or set FINANCIAL_MCP_DB_PATH to "
            "an existing database."
        )

    _require_rollback_journal_header(registry_path)

    try:
        manager = DatasetManager(db_path=db_path, read_only=True)
    except (OSError, sqlite3.Error) as exc:
        raise RegistryInspectionError(
            f"could not open registry read-only at {registry_path}: {exc}. "
            "Check the database and parent-directory read permissions; no "
            "writable fallback was attempted."
        ) from exc

    try:
        row = manager.repo.conn.execute(
            "SELECT value FROM _meta WHERE key='schema_version'"
        ).fetchone()
        if row is None:
            raise RegistryInspectionError(
                f"registry schema metadata is missing at {registry_path}; "
                "inspection cannot safely continue. Back up the database and "
                "use a supported migration before retrying."
            )
        try:
            schema_version = int(row[0])
        except (TypeError, ValueError) as exc:
            raise RegistryInspectionError(
                f"registry schema version is invalid at {registry_path}; "
                "inspection cannot safely continue. Back up the database and "
                "use a supported migration before retrying."
            ) from exc

        if schema_version < SCHEMA_VERSION:
            raise RegistryInspectionError(
                f"registry schema version {schema_version} requires migration "
                f"to version {SCHEMA_VERSION}. Inspection is read-only and did "
                "not migrate it; back up the registry, then open it through "
                "the application's supported writable schema-upgrade path "
                "before retrying."
            )
        if schema_version > SCHEMA_VERSION:
            raise RegistryInspectionError(
                f"registry schema version {schema_version} is newer than this "
                f"application supports (version {SCHEMA_VERSION}); use a "
                "compatible application version. No changes were made."
            )
    except Exception:
        manager.repo.close()
        raise

    return manager


class AliasState(str, Enum):
    RESOLVED = "RESOLVED"
    ABSENT = "ABSENT"
    UNAVAILABLE = "UNAVAILABLE"
    ERROR = "ERROR"


@dataclass(frozen=True)
class AliasResolution:
    state: AliasState
    target: Optional[str] = None
    reason: Optional[str] = None


def inspect_alias(client, alias: str) -> AliasResolution:
    """Read alias state without mutating Elasticsearch."""
    if client is None:
        return AliasResolution(AliasState.UNAVAILABLE, reason="client unavailable")
    try:
        response = client.indices.get_alias(name=alias, request_timeout=5)
    except NotFoundError:
        return AliasResolution(AliasState.ABSENT)
    except Exception as exc:
        name = type(exc).__name__.lower()
        state = (
            AliasState.UNAVAILABLE
            if any(token in name for token in ("connection", "timeout", "transport"))
            else AliasState.ERROR
        )
        return AliasResolution(state, reason=type(exc).__name__)

    body = getattr(response, "body", response)
    if not isinstance(body, dict):
        return AliasResolution(AliasState.ERROR, reason="invalid alias response")
    if not body:
        return AliasResolution(AliasState.ABSENT)
    if len(body) != 1:
        return AliasResolution(AliasState.ERROR, reason="alias has multiple targets")
    target, detail = next(iter(body.items()))
    aliases = detail.get("aliases", detail) if isinstance(detail, dict) else {}
    if alias not in aliases:
        return AliasResolution(AliasState.ERROR, reason="alias response mismatch")
    return AliasResolution(AliasState.RESOLVED, target=str(target))


def _close_client(client) -> None:
    if client is not None:
        client.close()


def _inspect(manager: DatasetManager, client, requested_id: Optional[str]) -> int:
    alias_states: dict[str, dict] = {}

    def resolver(alias: str) -> Optional[str]:
        result = inspect_alias(client, alias)
        alias_states[alias] = asdict(result)
        alias_states[alias]["state"] = result.state.value
        return result.target if result.state == AliasState.RESOLVED else None

    outcomes = manager.reconcile_stuck_ingestions(
        resolver, apply=False, dataset_id=requested_id,
    )
    print(json.dumps({"mode": "inspect", "results": outcomes, "aliases": alias_states}, indent=2))
    return 0


def _apply(manager: DatasetManager, client, dataset_id: str) -> int:
    alias = dataset_alias(dataset_id)
    with _alias_transition_lock(alias):
        initial = inspect_alias(client, alias)
        if initial.state != AliasState.RESOLVED:
            print(json.dumps({
                "error": "alias_state_not_resolved",
                "dataset_id": dataset_id,
                "alias_state": initial.state.value,
                "reason": initial.reason,
                "mutation": "refused",
            }))
            return 1

        def recheck(current_alias: str) -> Optional[str]:
            current = inspect_alias(client, current_alias)
            if current != initial:
                return None
            return current.target

        outcomes = manager.reconcile_stuck_ingestions(
            recheck, apply=True, dataset_id=dataset_id,
        )
        print(json.dumps({"mode": "apply", "results": outcomes}, indent=2))
    return 0


def _force_fail(
    manager: DatasetManager,
    client,
    dataset_id: str,
    reason: str,
    confirmation: str,
    acknowledge_absent: bool,
) -> int:
    if confirmation != dataset_id:
        print("Refusing force-fail: confirmation must exactly match dataset ID.")
        return 1
    if not reason.strip():
        print("Refusing force-fail: a non-empty reason is required.")
        return 1

    alias = dataset_alias(dataset_id)
    with _alias_transition_lock(alias):
        try:
            dataset = manager.get_dataset(dataset_id)
        except DatasetNotFound:
            print("Refusing force-fail: dataset not found.")
            return 1
        except CorruptDatasetRowError:
            print("Refusing force-fail: dataset metadata is corrupt.")
            return 1
        if dataset.status != DatasetStatus.INGESTING:
            print(f"Refusing force-fail: dataset status is {dataset.status!r}.")
            return 1
        history = manager.latest_ingestion(dataset_id)
        staging = history.staging_index if history is not None else ""
        previous = history.previous_index if history is not None else dataset.active_index

        initial = inspect_alias(client, alias)
        if initial.state in (AliasState.UNAVAILABLE, AliasState.ERROR):
            print(json.dumps({
                "error": "alias_state_uncertain",
                "alias_state": initial.state.value,
                "reason": initial.reason,
                "mutation": "refused",
            }))
            return 1
        if initial.state == AliasState.ABSENT and not acknowledge_absent:
            print("Refusing force-fail: absent alias requires --acknowledge-absent.")
            return 1
        if initial.state == AliasState.RESOLVED:
            if initial.target == staging:
                print("Refusing force-fail: alias points to the recorded staging index.")
                return 1
            if initial.target not in {previous, dataset.active_index}:
                print("Refusing force-fail: alias points to an unrelated index.")
                return 1

        current = inspect_alias(client, alias)
        if current != initial:
            print("Refusing force-fail: alias state changed during inspection.")
            return 1

        changed, message = manager.force_fail_stuck_ingestion(
            dataset_id, reason.strip(),
        )
        print(json.dumps({
            "changed": changed,
            "dataset_id": dataset_id,
            "alias_state": initial.state.value,
            "message": message,
            "distributed_transaction": False,
        }, indent=2))
        return 0 if changed else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--apply", action="store_true", help="apply safe automatic recovery")
    modes.add_argument("--force-fail", action="store_true", help="supervised force-fail")
    parser.add_argument("--dataset-id", help="scope operation to one dataset")
    parser.add_argument("--reason", default="", help="required force-fail reason")
    parser.add_argument("--confirm-dataset-id", default="", help="type the exact dataset ID")
    parser.add_argument("--acknowledge-absent", action="store_true")
    args = parser.parse_args(argv)

    if (args.apply or args.force_fail) and not args.dataset_id:
        parser.error("--dataset-id is required with --apply or --force-fail")
    if args.dataset_id and not DATASET_ID_RE.fullmatch(args.dataset_id):
        parser.error(
            "--dataset-id must match ds_<3-40 lowercase alphanumerics/underscores>"
        )

    mutation_requested = args.apply or args.force_fail
    manager = None
    client = None
    try:
        manager = (
            DatasetManager()
            if mutation_requested
            else _open_inspection_manager()
        )
        client = create_es_client()
        if args.force_fail:
            return _force_fail(
                manager, client, args.dataset_id, args.reason,
                args.confirm_dataset_id, args.acknowledge_absent,
            )
        if args.apply:
            return _apply(manager, client, args.dataset_id)
        return _inspect(manager, client, args.dataset_id)
    except RegistryInspectionError as exc:
        print(f"Registry inspection failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as exc:
        if mutation_requested:
            raise
        print(f"Read-only registry inspection failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if manager is not None:
            manager.repo.close()
        _close_client(client)


if __name__ == "__main__":
    raise SystemExit(main())
