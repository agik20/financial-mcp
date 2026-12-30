"""SQLite-backed metadata repository for datasets and ingestion history.

The repository is deliberately thin: it owns only the SQLite schema and
raw CRUD.  All business rules (lifecycle transitions, mapping validation,
capability computation) live in :mod:`financial_mcp.datasets.manager` and
:mod:`financial_mcp.datasets.lifecycle` so the repository can be swapped
for PostgreSQL later without touching business logic.
"""

import json
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError

from financial_mcp.datasets.db_path import resolve_or_raise, sqlite_readonly_uri
from financial_mcp.datasets.models import (
    CapabilityProfile,
    Dataset,
    IngestionRecord,
    IngestionStartSnapshot,
    validate_locale,
)


class CorruptDatasetRowError(Exception):
    """Base class for persisted dataset-row metadata corruption."""

    def __init__(
        self,
        dataset_id: str,
        reason: str,
        message: str,
        metadata_field: str = "dataset",
    ) -> None:
        self.dataset_id = dataset_id
        self.reason = reason
        self.metadata_field = metadata_field
        super().__init__(message)


class CorruptCapabilityProfileError(CorruptDatasetRowError, RuntimeError):
    """A persisted ``capability_profile`` row is unreadable or invalid.

    Phase 6.2.5 (Defect B): corruption must fail closed — never be
    silently converted into a missing profile or UNKNOWN coverage.
    The original ``json.JSONDecodeError`` / ``pydantic.ValidationError``
    is preserved as ``__cause__``.
    """

    def __init__(self, dataset_id: str, reason: str) -> None:
        super().__init__(
            dataset_id,
            reason,
            f"persisted capability profile for dataset {dataset_id!r} is "
            f"invalid: {reason}",
            metadata_field="capability_profile",
        )


class CorruptLocaleError(CorruptDatasetRowError, ValueError):
    """A persisted ``locale`` value is not a supported locale tag.

    Phase 8.2 Stage 2.2: fails closed like
    :class:`CorruptCapabilityProfileError` — the invalid value is never
    coerced to ``None`` and never silently falls back to legacy parsing.
    The original ``pydantic.ValidationError`` is preserved as
    ``__cause__``.
    """

    def __init__(self, dataset_id: str, reason: str) -> None:
        super().__init__(
            dataset_id,
            reason,
            f"persisted locale for dataset {dataset_id!r} is invalid: {reason}",
            metadata_field="locale",
        )


class CorruptDatasetFieldError(CorruptDatasetRowError, ValueError):
    """A persisted dataset field cannot be decoded or validated."""

    def __init__(self, dataset_id: str, metadata_field: str, reason: str) -> None:
        super().__init__(
            dataset_id,
            reason,
            f"persisted {metadata_field} for dataset {dataset_id!r} is "
            f"invalid: {reason}",
            metadata_field=metadata_field,
        )


SCHEMA_VERSION = 6

#: Migration steps from version N-1 to N, keyed by the version being
#: *reached*.  Each entry is a list of raw SQL statements executed in
#: order inside the same transaction that bumps the version stamp.
_SCHEMA_MIGRATIONS: Dict[int, List[str]] = {
    2: [
        # F-049: persist allow_subunit so a DB round-trip no longer
        # silently resets it to False.
        "ALTER TABLE datasets ADD COLUMN allow_subunit INTEGER NOT NULL DEFAULT 0",
    ],
    3: [
        # F4 fix: persist source-column type hints so live recompute paths
        # (no CSV re-profiling) can honour the decimal gate.
        "ALTER TABLE datasets ADD COLUMN value_type_hints TEXT NOT NULL DEFAULT '{}'",
    ],
    4: [
        "ALTER TABLE ingestion_history ADD COLUMN capability_status TEXT NOT NULL DEFAULT 'not_required'",
        "ALTER TABLE ingestion_history ADD COLUMN capability_error TEXT",
        """UPDATE ingestion_history SET capability_status='pending'
             WHERE status IN ('in_progress', 'completed')
               AND EXISTS (
                   SELECT 1 FROM datasets
                    WHERE datasets.dataset_id=ingestion_history.dataset_id
                      AND datasets.status='ingesting'
                      AND (
                          lower(COALESCE(ingestion_history.source_filename, ''))
                              LIKE '%.csv'
                          OR lower(COALESCE(datasets.source_filename, ''))
                              LIKE '%.csv'
                      )
               )""",
    ],
    5: [
               "ALTER TABLE ingestion_history ADD COLUMN previous_alias TEXT",
               "ALTER TABLE ingestion_history ADD COLUMN previous_document_count INTEGER NOT NULL DEFAULT 0",
               "ALTER TABLE ingestion_history ADD COLUMN previous_status TEXT NOT NULL DEFAULT ''",
    ],
    6: [
        # Phase 8.2: persist the monetary parsing locale (NULL = legacy).
        "ALTER TABLE datasets ADD COLUMN locale TEXT",
    ],
}

#: Phase 9.3 (F4): the registry default is resolved at *call* time by
#: :func:`financial_mcp.datasets.db_path.resolve_or_raise` — never a
#: package-relative constant resolved at import time.  Kept as a
#: function so import has no filesystem side effects (B1).
def default_db_path() -> str:
    """Return the resolved default registry database path (call-time)."""
    return resolve_or_raise()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS _meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS datasets (
    dataset_id        TEXT PRIMARY KEY,
    dataset_name      TEXT NOT NULL,
    description       TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'created',
    source_filename   TEXT,
    file_path         TEXT,
    currency          TEXT NOT NULL DEFAULT '',
    column_mapping    TEXT NOT NULL DEFAULT '{}',
    value_type_hints  TEXT NOT NULL DEFAULT '{}',
    capability_profile TEXT NOT NULL DEFAULT 'null',
    active_index      TEXT,
    active_alias      TEXT,
    document_count    INTEGER NOT NULL DEFAULT 0,
    allow_subunit     INTEGER NOT NULL DEFAULT 0,
    locale            TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    last_ingested_at  TEXT
);
CREATE TABLE IF NOT EXISTS ingestion_history (
    ingestion_id      TEXT PRIMARY KEY,
    dataset_id        TEXT NOT NULL REFERENCES datasets(dataset_id),
    source_filename   TEXT NOT NULL DEFAULT '',
    file_hash         TEXT NOT NULL DEFAULT '',
    staging_index     TEXT NOT NULL DEFAULT '',
    previous_index    TEXT,
    previous_alias    TEXT,
    previous_document_count INTEGER NOT NULL DEFAULT 0,
    previous_status   TEXT NOT NULL DEFAULT '',
    document_count    INTEGER NOT NULL DEFAULT 0,
    status            TEXT NOT NULL DEFAULT 'in_progress',
    error_message     TEXT,
    capability_status TEXT NOT NULL DEFAULT 'not_required',
    capability_error  TEXT,
    created_at        TEXT NOT NULL,
    completed_at      TEXT
);
"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _decode_json_object(
    row: sqlite3.Row,
    field: str,
    dataset_id: str,
    *,
    missing_is_empty: bool = False,
) -> Dict[str, Any]:
    if field not in row.keys():
        if missing_is_empty:
            return {}
        raise CorruptDatasetFieldError(dataset_id, field, "field is missing")

    # Older registry rows use NULL, empty text, or JSON null for no metadata.
    raw = row[field]
    if raw is None or raw == "":
        return {}
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        raise CorruptDatasetFieldError(
            dataset_id, field, f"malformed JSON ({exc})",
        ) from exc

    if value is None:
        return {}
    if not isinstance(value, dict):
        cause = ValueError("expected a JSON object")
        raise CorruptDatasetFieldError(
            dataset_id, field, str(cause),
        ) from cause
    return value


def _decode_allow_subunit(raw: Any, dataset_id: str) -> bool:
    try:
        value = int(raw or 0)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CorruptDatasetFieldError(
            dataset_id, "allow_subunit", "expected an integer 0 or 1",
        ) from exc
    if isinstance(raw, float) and raw != value:
        raise CorruptDatasetFieldError(
            dataset_id, "allow_subunit", "expected an integer 0 or 1",
        )
    if value not in (0, 1):
        raise CorruptDatasetFieldError(
            dataset_id, "allow_subunit", "expected an integer 0 or 1",
        )
    return bool(value)


def _row_to_dataset(row: sqlite3.Row) -> Dataset:
    dataset_id = row["dataset_id"]
    profile_raw = row["capability_profile"]
    profile: Optional[Any] = None
    if profile_raw not in (None, "null", ""):
        try:
            profile = json.loads(profile_raw)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
            raise CorruptCapabilityProfileError(
                dataset_id, f"malformed JSON ({exc})"
            ) from exc
        if profile is not None:
            try:
                profile = CapabilityProfile.model_validate(profile)
            except ValidationError as exc:
                raise CorruptCapabilityProfileError(
                    dataset_id, f"validation failed ({exc})"
                ) from exc
    allow_subunit_raw = row["allow_subunit"] if "allow_subunit" in row.keys() else 0
    locale_raw = row["locale"] if "locale" in row.keys() else None
    column_mapping = _decode_json_object(
        row, "column_mapping", dataset_id,
    )
    value_type_hints = _decode_json_object(
        row, "value_type_hints", dataset_id, missing_is_empty=True,
    )
    try:
        return Dataset(
            dataset_id=dataset_id,
            dataset_name=row["dataset_name"],
            description=row["description"],
            status=row["status"],
            source_filename=row["source_filename"],
            file_path=row["file_path"],
            currency=row["currency"],
            allow_subunit=_decode_allow_subunit(allow_subunit_raw, dataset_id),
            locale=locale_raw,
            column_mapping=column_mapping,
            value_type_hints=value_type_hints,
            capability_profile=profile,
            active_index=row["active_index"],
            active_alias=row["active_alias"],
            document_count=row["document_count"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_ingested_at=row["last_ingested_at"],
        )
    except ValidationError as exc:
        errors = exc.errors()
        if errors and all(error.get("loc", ())[0:1] == ("locale",) for error in errors):
            raise CorruptLocaleError(dataset_id, f"validation failed ({exc})") from exc
        location = errors[0].get("loc", ()) if errors else ()
        field = str(location[0]) if location else "dataset"
        raise CorruptDatasetFieldError(
            dataset_id, field, f"validation failed ({exc})",
        ) from exc


def _row_to_ingestion(row: sqlite3.Row) -> IngestionRecord:
    return IngestionRecord(
        ingestion_id=row["ingestion_id"],
        dataset_id=row["dataset_id"],
        source_filename=row["source_filename"],
        file_hash=row["file_hash"],
        staging_index=row["staging_index"],
        previous_index=row["previous_index"],
        previous_alias=(
            row["previous_alias"]
            if "previous_alias" in row.keys()
            else None
        ),
        previous_document_count=(
            row["previous_document_count"]
            if "previous_document_count" in row.keys()
            else 0
        ),
        previous_status=(
            row["previous_status"]
            if "previous_status" in row.keys()
            else ""
        ),
        document_count=row["document_count"],
        status=row["status"],
        error_message=row["error_message"],
        capability_status=(
            row["capability_status"]
            if "capability_status" in row.keys()
            else "not_required"
        ),
        capability_error=(
            row["capability_error"]
            if "capability_error" in row.keys()
            else None
        ),
        created_at=row["created_at"],
        completed_at=row["completed_at"],
    )


class DatasetRepository:
    """Thin SQLite wrapper.  One connection per instance; not thread-safe.

    Callers that need to use the repository from multiple threads should
    use ``check_same_thread=False`` and serialise access externally.
    """

    def __init__(self, db_path: str = "", read_only: bool = False) -> None:
        # Phase 9.3 (F4): ``""`` means "resolve" (constructor arg >
        # FINANCIAL_MCP_DB_PATH > platform data dir), at call time.
        self.read_only = read_only
        self.db_path = resolve_or_raise(db_path)
        self._conn: Optional[sqlite3.Connection] = None
        if not read_only:
            # Lazy creation: only a writable repository creates the
            # parent data directory / database file.
            parent = os.path.dirname(self.db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._connect()
        if not read_only:
            self._ensure_schema()

    # -- connection ---------------------------------------------------------

    def _connect(self) -> None:
        # Keep lock waits explicit and consistent in writable and read-only
        # connections. SQLite still owns its normal rollback journal policy.
        connect_options = {"timeout": 5.0}
        if self.read_only:
            # B1.7: mode=ro (never immutable=1) — a live database may be
            # shared with a concurrent writer process.
            uri = sqlite_readonly_uri(self.db_path)
            self._conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            self._conn = sqlite3.connect(self.db_path, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")

    def _ensure_schema(self) -> None:
        conn = self._conn
        assert conn is not None
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO _meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        row = conn.execute("SELECT value FROM _meta WHERE key='schema_version'").fetchone()
        version = int(row[0]) if row else 0
        # Forward-only migration: apply every pending step in order, then
        # bump the stamp.  A DB at any older version is upgraded in place;
        # a DB at a *newer* version than this code is still refused.
        while version < SCHEMA_VERSION:
            version += 1
            for stmt in _SCHEMA_MIGRATIONS[version]:
                if stmt.startswith("ALTER TABLE "):
                    table_name = stmt.split()[2]
                    column_name = stmt.split("ADD COLUMN ", 1)[1].split()[0]
                    columns = {
                        row["name"]
                        for row in conn.execute(
                            f"PRAGMA table_info({table_name})"
                        ).fetchall()
                    }
                    if column_name in columns:
                        continue
                conn.execute(stmt)
            conn.execute(
                "UPDATE _meta SET value=? WHERE key='schema_version'",
                (str(version),),
            )
        if version != SCHEMA_VERSION:
            raise RuntimeError(
                f"Dataset DB schema version {version} != expected {SCHEMA_VERSION}; "
                "this database is newer than the code — refusing to open"
            )
        conn.execute(
            """CREATE TRIGGER IF NOT EXISTS prevent_mapping_update_during_ingestion
               BEFORE UPDATE OF column_mapping ON datasets
               WHEN OLD.status='ingesting'
                    AND NEW.column_mapping != OLD.column_mapping
               BEGIN
                   SELECT RAISE(ABORT,
                       'column_mapping cannot change during ingestion');
               END"""
        )
        conn.commit()

    @property
    def conn(self) -> sqlite3.Connection:
        assert self._conn is not None
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # -- datasets -----------------------------------------------------------

    def create_dataset(
        self,
        dataset_name: str,
        description: str = "",
        source_filename: Optional[str] = None,
        file_path: Optional[str] = None,
        currency: str = "IDR",
        column_mapping: Optional[Dict[str, Any]] = None,
        capability_profile: Optional[str] = None,
        allow_subunit: bool = False,
        value_type_hints: Optional[Dict[str, str]] = None,
        locale: Optional[str] = None,
    ) -> Dataset:
        locale = validate_locale(locale)
        dataset_id = f"ds_{secrets.token_hex(4)}"
        now = _utcnow()
        self.conn.execute(
            """INSERT INTO datasets
               (dataset_id, dataset_name, description, status, source_filename,
                file_path, currency, allow_subunit, locale, column_mapping,
                value_type_hints, capability_profile,
                active_index, active_alias, document_count, created_at, updated_at, last_ingested_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                dataset_id,
                dataset_name,
                description,
                "created",
                source_filename,
                file_path,
                currency,
                int(allow_subunit),
                locale,
                json.dumps(column_mapping or {}),
                json.dumps(value_type_hints or {}),
                capability_profile or "null",
                None,
                None,
                0,
                now,
                now,
                None,
            ),
        )
        self.conn.commit()
        return self.get_dataset(dataset_id)  # type: ignore[return-value]

    def get_dataset(self, dataset_id: str) -> Optional[Dataset]:
        row = self.conn.execute(
            "SELECT * FROM datasets WHERE dataset_id = ?", (dataset_id,)
        ).fetchone()
        return _row_to_dataset(row) if row else None

    def list_datasets(self, include_deleted: bool = False) -> List[Dataset]:
        query = "SELECT * FROM datasets"
        if not include_deleted:
            query += " WHERE status != 'deleted'"
        rows = self.conn.execute(query).fetchall()
        return [_row_to_dataset(r) for r in rows]

    def list_datasets_with_errors(
        self, include_deleted: bool = False
    ) -> Tuple[List[Dataset], List[CorruptDatasetRowError]]:
        """Like :meth:`list_datasets`, but isolates corrupt metadata rows.

        Invalid persisted locales and capability profiles are returned as
        typed row errors instead of poisoning healthy rows. Other failures
        still propagate.
        """
        query = "SELECT * FROM datasets"
        if not include_deleted:
            query += " WHERE status != 'deleted'"
        return self._load_dataset_rows(include_deleted)

    def _load_dataset_rows(
        self, include_deleted: bool = False
    ) -> Tuple[List[Dataset], List[CorruptDatasetRowError]]:
        """Return healthy rows and isolated metadata corruption errors."""
        query = "SELECT * FROM datasets"
        if not include_deleted:
            query += " WHERE status != 'deleted'"
        rows = self.conn.execute(query).fetchall()
        datasets: List[Dataset] = []
        errors: List[CorruptDatasetRowError] = []
        for row in rows:
            try:
                datasets.append(_row_to_dataset(row))
            except CorruptDatasetRowError as exc:
                errors.append(exc)
        return datasets, errors

    def list_dataset_identities(
        self, include_deleted: bool = False
    ) -> List[Dict[str, Optional[str]]]:
        """Raw identity projection of every dataset row — no ``Dataset``.

        Phase 9.2 (§5.1): operator scripts correlate this listing with
        :meth:`list_datasets_with_errors` by ``dataset_id`` so a corrupt
        row can be classified from its stored identity columns without
        ever constructing a ``Dataset`` (and without re-reading the row).

        Identical ``include_deleted`` semantics to
        :meth:`list_datasets`.  Deterministic ordering by
        ``dataset_id`` (byte order).  Values are the raw persisted
        strings — never validated, never coerced.
        """
        query = (
            "SELECT dataset_id, dataset_name, source_filename, status, locale "
            "FROM datasets"
        )
        if not include_deleted:
            query += " WHERE status != 'deleted'"
        query += " ORDER BY dataset_id"
        rows = self.conn.execute(query).fetchall()
        return [
            {
                "dataset_id": row["dataset_id"],
                "dataset_name": row["dataset_name"],
                "source_filename": row["source_filename"],
                "status": row["status"],
                "locale": row["locale"],
            }
            for row in rows
        ]

    def update_dataset(self, dataset_id: str, **changes: Any) -> Dataset:
        """Apply an explicit mutable-metadata patch, never a stale row image."""
        if not isinstance(dataset_id, str):
            raise TypeError(
                "update_dataset requires a dataset_id and explicit metadata "
                "fields; Dataset snapshots cannot be saved"
            )
        # Phase 8.2: ``locale=None`` means "unchanged" — drop it before
        # validation so an explicit None never clears a persisted value
        # (clearing an explicit locale is out of scope for this phase).
        if "locale" in changes and changes["locale"] is None:
            changes = {k: v for k, v in changes.items() if k != "locale"}
        allowed_fields = {
            "dataset_name",
            "description",
            "source_filename",
            "file_path",
            "currency",
            "allow_subunit",
            "locale",
            "column_mapping",
            "value_type_hints",
            "capability_profile",
        }
        invalid_fields = set(changes) - allowed_fields
        if invalid_fields:
            raise ValueError(
                "dataset metadata patch cannot update lifecycle or "
                f"Elasticsearch state fields: {sorted(invalid_fields)}"
            )
        if not changes:
            dataset = self.get_dataset(dataset_id)
            if dataset is None:
                raise LookupError(f"dataset {dataset_id!r} not found")
            return dataset

        configuration_fields = {
            "source_filename",
            "file_path",
            "currency",
            "allow_subunit",
            "locale",
            "column_mapping",
            "value_type_hints",
            "capability_profile",
        }
        assignments: List[str] = []
        params: List[Any] = []
        for field, value in changes.items():
            if field == "locale":
                # Repository-level validation: protects direct repository
                # callers that bypass DatasetManager.  Empty strings are
                # rejected (not silently coerced to None).
                value = validate_locale(value)
            if field in ("column_mapping", "value_type_hints"):
                value = json.dumps(value)
            elif field == "capability_profile":
                value = (
                    json.dumps(value.model_dump())
                    if value is not None
                    else "null"
                )
            elif field == "allow_subunit":
                value = int(value)
            assignments.append(f"{field}=?")
            params.append(value)
        assignments.append("updated_at=?")
        params.append(_utcnow())
        params.append(dataset_id)

        with self.conn:
            locked = self.conn.execute(
                "UPDATE datasets SET updated_at=updated_at WHERE dataset_id=?",
                (dataset_id,),
            )
            if locked.rowcount == 0:
                raise LookupError(f"dataset {dataset_id!r} not found")
            row = self.conn.execute(
                "SELECT status FROM datasets WHERE dataset_id=?",
                (dataset_id,),
            ).fetchone()
            status = row["status"]
            if status in ("deleting", "deleted"):
                raise ValueError(
                    f"cannot update dataset metadata in status {status!r}"
                )
            if status == "ingesting" and configuration_fields.intersection(changes):
                raise ValueError(
                    "dataset configuration cannot change while ingestion is "
                    "unresolved"
                )
            self.conn.execute(
                f"UPDATE datasets SET {', '.join(assignments)} "
                "WHERE dataset_id=?",
                tuple(params),
            )
        dataset = self.get_dataset(dataset_id)
        if dataset is None:
            raise LookupError(f"dataset {dataset_id!r} not found")
        return dataset

    def conditional_activate(
        self,
        dataset_id: str,
        from_status: str,
        active_index: str,
        active_alias: str,
        document_count: int,
        last_ingested_at: str,
    ) -> bool:
        """Atomic INGESTING → ACTIVE transition guarded by *from_status*.

        Executes ``UPDATE ... WHERE dataset_id=? AND status=?`` so two
        concurrent recovery processes cannot both write the transition:
        the second sees zero rows affected (stale read → no-op).

        Returns True when the row was updated, False when the status had
        already changed.
        """
        cur = self.conn.execute(
            """UPDATE datasets
                 SET status='active',
                     active_index=?,
                     active_alias=?,
                     document_count=?,
                     last_ingested_at=?,
                     updated_at=?
               WHERE dataset_id=? AND status=?""",
            (
                active_index,
                active_alias,
                document_count,
                last_ingested_at,
                _utcnow(),
                dataset_id,
                from_status,
            ),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def activate_after_capability_completion(
        self,
        dataset_id: str,
        ingestion_id: str,
        active_index: str,
        active_alias: str,
        document_count: int,
        last_ingested_at: str,
    ) -> bool:
        """Activate only when this ingestion durably completed recomputation."""
        cur = self.conn.execute(
            """UPDATE datasets
                 SET status='active',
                     active_index=?,
                     active_alias=?,
                     document_count=?,
                     last_ingested_at=?,
                     updated_at=?
               WHERE dataset_id=? AND status='ingesting'
                 AND EXISTS (
                     SELECT 1 FROM ingestion_history
                      WHERE ingestion_id=? AND dataset_id=?
                        AND status='completed'
                        AND capability_status='completed'
                 )""",
            (
                active_index, active_alias, document_count, last_ingested_at,
                _utcnow(), dataset_id, ingestion_id, dataset_id,
            ),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def conditional_set_ingestion_metadata(
        self,
        dataset_id: str,
        active_index: str,
        active_alias: str,
        document_count: int,
        last_ingested_at: str,
    ) -> bool:
        """Persist verified index metadata but retain INGESTING and its
        mapping guard until capability recomputation is complete."""
        cur = self.conn.execute(
            """UPDATE datasets
                 SET active_index=?, active_alias=?, document_count=?,
                     last_ingested_at=?, updated_at=?
               WHERE dataset_id=? AND status='ingesting'""",
            (
                active_index, active_alias, document_count,
                last_ingested_at, _utcnow(), dataset_id,
            ),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def conditional_set_completed_ingestion_metadata(
        self,
        dataset_id: str,
        ingestion_id: str,
        active_index: str,
        active_alias: str,
        document_count: int,
        last_ingested_at: str,
    ) -> bool:
        """Persist alias-verified metadata for the latest incomplete CSV attempt.

        The dataset must still be INGESTING, and the matching completed
        ingestion with pending/failed capability state must still be the
        latest attempt. Repeated calls write the same verified state.
        """
        with self.conn:
            cur = self.conn.execute(
                """UPDATE datasets
                     SET active_index=?, active_alias=?, document_count=?,
                         last_ingested_at=?,
                         updated_at=CASE
                             WHEN active_index IS NOT ?
                               OR active_alias IS NOT ?
                               OR document_count IS NOT ?
                               OR last_ingested_at IS NOT ?
                             THEN ? ELSE updated_at END
                   WHERE dataset_id=? AND status='ingesting'
                     AND EXISTS (
                         SELECT 1 FROM ingestion_history AS current_ingestion
                          WHERE current_ingestion.ingestion_id=?
                            AND current_ingestion.dataset_id=?
                            AND current_ingestion.status='completed'
                            AND current_ingestion.capability_status
                                IN ('pending', 'failed')
                            AND current_ingestion.staging_index=?
                            AND current_ingestion.ingestion_id=(
                                SELECT newest.ingestion_id
                                  FROM ingestion_history AS newest
                                 WHERE newest.dataset_id=?
                                 ORDER BY newest.created_at DESC, newest.rowid DESC
                                 LIMIT 1
                            )
                     )""",
                (
                    active_index, active_alias, document_count,
                    last_ingested_at, active_index, active_alias,
                    document_count, last_ingested_at, _utcnow(),
                    dataset_id, ingestion_id, dataset_id, active_index,
                    dataset_id,
                ),
            )
        return cur.rowcount > 0

    def conditional_transition(
        self,
        dataset_id: str,
        from_status: str,
        to_status: str,
    ) -> bool:
        """Atomic status transition guarded by *from_status* (Phase 6.3).

        Executes ``UPDATE ... SET status=to_status WHERE dataset_id=? AND
        status=from_status`` so two concurrent ingestion starts cannot
        both win: the second sees zero rows affected (stale read → no-op).

        Returns True when the row was updated, False when the status had
        already changed.  This is the write-side guard for the
        read-assert-write races the manager's lifecycle methods used to
        have (Phase 6.3 audit defect D8).
        """
        cur = self.conn.execute(
            "UPDATE datasets SET status=?, updated_at=? "
            "WHERE dataset_id=? AND status=?",
            (to_status, _utcnow(), dataset_id, from_status),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def start_ingestion_atomic(
        self,
        dataset_id: str,
        source_filename: str = "",
        file_hash: str = "",
        staging_index: str = "",
        document_count: int = 0,
        persist_source_filename: bool = False,
    ) -> tuple[Optional[str], Optional[str], Optional[IngestionStartSnapshot]]:
        """Atomically transition a dataset to INGESTING and open its
        durable ``in_progress`` ingestion record (Phase 6.3.1, P0).

        The status update and the ``ingestion_history`` INSERT run inside
        ONE SQLite transaction.  A crash (or any SQLite error) between the
        two writes rolls the whole transaction back, so an INGESTING
        dataset can never exist without the attempt record that owns it.

        A dataset in FAILED is walked through FAILED -> VALIDATED ->
        INGESTING inside the same transaction (the state machine has no
        direct FAILED -> INGESTING edge).  Every status update is guarded
        by the status it replaces, so two concurrent starts cannot both
        win: the loser gets ``(None, reason)`` with no write applied.

        Returns:
            ``(ingestion_id, None, snapshot)`` when the attempt started, or
            ``(None, reason, None)`` when it was rejected or rolled back.
        """
        ingestion_id = f"ing_{secrets.token_hex(6)}"
        now = _utcnow()
        try:
            with self.conn:
                locked = self.conn.execute(
                    "UPDATE datasets SET updated_at=updated_at WHERE dataset_id=?",
                    (dataset_id,),
                )
                if locked.rowcount == 0:
                    return None, f"dataset {dataset_id!r} not found", None
                row = self.conn.execute(
                    """SELECT status, active_index, active_alias, document_count
                         FROM datasets WHERE dataset_id=?""",
                    (dataset_id,),
                ).fetchone()
                if row is None:
                    return None, f"dataset {dataset_id!r} not found", None
                status = row["status"]
                snapshot = IngestionStartSnapshot(
                    status=status,
                    active_index=row["active_index"],
                    active_alias=row["active_alias"],
                    document_count=row["document_count"],
                )
                if status in ("deleting", "deleted"):
                    return None, (
                        f"cannot start ingestion for dataset in status {status!r}"
                    ), None
                if status == "ingesting":
                    # Phase 6.3.1 (P0): an attempt is already running.  The
                    # guarded UPDATE below would otherwise match the same
                    # status it writes ('ingesting' -> 'ingesting') and let
                    # a second concurrent attempt win.  Reject here, before
                    # any write or Elasticsearch state is touched.
                    return None, (
                        f"concurrent ingestion attempt detected for dataset "
                        f"{dataset_id!r}; this attempt was rejected before any "
                        "Elasticsearch state was touched"
                    ), None
                if status == "failed":
                    cur = self.conn.execute(
                        "UPDATE datasets SET status='validated', updated_at=? "
                        "WHERE dataset_id=? AND status='failed'",
                        (now, dataset_id),
                    )
                    if cur.rowcount == 0:
                        return None, (
                            "concurrent state change while retrying from FAILED"
                        ), None
                    status = "validated"
                if persist_source_filename:
                    cur = self.conn.execute(
                        """UPDATE datasets
                             SET status='ingesting', source_filename=?,
                                 updated_at=?
                           WHERE dataset_id=? AND status=?""",
                        (source_filename, now, dataset_id, status),
                    )
                else:
                    cur = self.conn.execute(
                        "UPDATE datasets SET status='ingesting', updated_at=? "
                        "WHERE dataset_id=? AND status=?",
                        (now, dataset_id, status),
                    )
                if cur.rowcount == 0:
                    return None, (
                        f"concurrent ingestion attempt detected for dataset "
                        f"{dataset_id!r}; this attempt was rejected before any "
                        "Elasticsearch state was touched"
                    ), None
                self.conn.execute(
                    """INSERT INTO ingestion_history
                       (ingestion_id, dataset_id, source_filename, file_hash,
                        staging_index, previous_index, previous_alias,
                        previous_document_count, previous_status, document_count,
                        status, error_message, created_at, completed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ingestion_id,
                        dataset_id,
                        source_filename,
                        file_hash,
                        staging_index,
                        snapshot.active_index,
                        snapshot.active_alias,
                        snapshot.document_count,
                        snapshot.status,
                        document_count,
                        "in_progress",
                        None,
                        now,
                        None,
                    ),
                )
            return ingestion_id, None, snapshot
        except sqlite3.Error as exc:
            # ``with self.conn`` already rolled the transaction back.
            return None, f"failed to record ingestion attempt: {exc}", None

    def start_ingestion_with_mapping_atomic(
        self,
        dataset_id: str,
        source_filename: str,
        mapping_dict: Dict[str, Any],
        value_type_hints: Optional[Dict[str, str]],
        file_hash: str = "",
    ) -> tuple[
        Optional[str],
        Optional[str],
        str,
        Dict[str, Any],
        Optional[IngestionStartSnapshot],
    ]:
        """Resolve/persist the authoritative mapping and start ingestion
        in the same SQLite write transaction."""
        ingestion_id = f"ing_{secrets.token_hex(6)}"
        now = _utcnow()
        policy = "not_attempted"
        try:
            with self.conn:
                locked = self.conn.execute(
                    "UPDATE datasets SET updated_at=updated_at "
                    "WHERE dataset_id=?",
                    (dataset_id,),
                )
                if locked.rowcount == 0:
                    return None, f"dataset {dataset_id!r} not found", "not_found", {}, None
                row = self.conn.execute(
                    """SELECT status, active_index, active_alias, document_count
                         FROM datasets WHERE dataset_id=?""",
                    (dataset_id,),
                ).fetchone()
                if row is None:
                    return None, f"dataset {dataset_id!r} not found", "not_found", {}, None
                status = row["status"]
                snapshot = IngestionStartSnapshot(
                    status=status,
                    active_index=row["active_index"],
                    active_alias=row["active_alias"],
                    document_count=row["document_count"],
                )
                if status in ("deleting", "deleted", "ingesting"):
                    return None, (
                        f"cannot start ingestion for dataset in status {status!r}"
                    ), policy, {}, None

                policy = self._persist_mapping_for_ingestion(
                    dataset_id, mapping_dict, value_type_hints,
                )
                if policy not in (
                    "persisted", "refreshed_auto", "preserved_manual",
                ):
                    raise ValueError(
                        f"mapping persistence did not establish authority: {policy}"
                    )
                stored = self.conn.execute(
                    "SELECT column_mapping FROM datasets WHERE dataset_id=?",
                    (dataset_id,),
                ).fetchone()
                try:
                    authoritative = json.loads(stored["column_mapping"])
                except (TypeError, json.JSONDecodeError) as exc:
                    raise ValueError(
                        f"authoritative mapping is invalid: {exc}"
                    ) from exc
                if (
                    not isinstance(authoritative, dict)
                    or not authoritative.get("source_to_canonical")
                    or not authoritative.get("canonical_to_source")
                ):
                    raise ValueError(
                        "authoritative mapping is empty or incomplete"
                    )

                if status == "failed":
                    cur = self.conn.execute(
                        "UPDATE datasets SET status='validated', updated_at=? "
                        "WHERE dataset_id=? AND status='failed'",
                        (now, dataset_id),
                    )
                    if cur.rowcount == 0:
                        return None, (
                            "concurrent state change while retrying from FAILED"
                        ), policy, {}, None
                    status = "validated"
                cur = self.conn.execute(
                    "UPDATE datasets SET status='ingesting', updated_at=? "
                    "WHERE dataset_id=? AND status=?",
                    (now, dataset_id, status),
                )
                if cur.rowcount == 0:
                    return None, (
                        f"concurrent ingestion attempt detected for dataset "
                        f"{dataset_id!r}; this attempt was rejected before any "
                        "Elasticsearch state was touched"
                    ), policy, {}, None
                self.conn.execute(
                    """INSERT INTO ingestion_history
                       (ingestion_id, dataset_id, source_filename, file_hash,
                        staging_index, previous_index, previous_alias,
                        previous_document_count, previous_status, document_count,
                        status, error_message, capability_status, created_at,
                        completed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ingestion_id, dataset_id, source_filename, file_hash,
                        "", snapshot.active_index, snapshot.active_alias,
                        snapshot.document_count, snapshot.status, 0,
                        "in_progress", None, "pending", now, None,
                    ),
                )
            return ingestion_id, None, policy, authoritative, snapshot
        except (sqlite3.Error, ValueError) as exc:
            return (
                None,
                f"failed to resolve mapping/start ingestion: {exc}",
                f"failed: {exc}",
                {},
                None,
            )

    def _persist_mapping_for_ingestion(
        self,
        dataset_id: str,
        mapping_dict: Dict[str, Any],
        value_type_hints: Optional[Dict[str, str]],
    ) -> str:
        now = _utcnow()
        hints_json = json.dumps(value_type_hints) if value_type_hints else None
        cur = self.conn.execute(
            """UPDATE datasets
                 SET column_mapping=?, value_type_hints=?, updated_at=?
               WHERE dataset_id=?
                 AND (column_mapping IS NULL
                      OR column_mapping IN ('', '{}', 'null'))""",
            (
                json.dumps(mapping_dict), json.dumps(value_type_hints or {}),
                now, dataset_id,
            ),
        )
        if cur.rowcount:
            return "persisted"
        cur = self.conn.execute(
            """UPDATE datasets
                 SET column_mapping=?,
                     value_type_hints=COALESCE(?, value_type_hints),
                     updated_at=?
               WHERE dataset_id=?
                 AND CASE WHEN json_valid(column_mapping)
                          THEN json_extract(column_mapping, '$.auto')
                     END = 1""",
            (json.dumps(mapping_dict), hints_json, now, dataset_id),
        )
        if cur.rowcount:
            return "refreshed_auto"
        exists = self.conn.execute(
            "SELECT 1 FROM datasets WHERE dataset_id=?", (dataset_id,)
        ).fetchone()
        if not exists:
            return "not_found"
        if value_type_hints:
            self.conn.execute(
                """UPDATE datasets
                     SET value_type_hints=?, updated_at=?
                   WHERE dataset_id=?
                     AND (value_type_hints IS NULL
                          OR value_type_hints IN ('', '{}', 'null'))""",
                (json.dumps(value_type_hints), now, dataset_id),
            )
        return "preserved_manual"

    def persist_resolved_mapping(
        self,
        dataset_id: str,
        mapping_dict: Dict[str, Any],
        value_type_hints: Optional[Dict[str, str]] = None,
    ) -> str:
        """Persist a resolved column mapping with ownership-aware policy
        (Phase 6.3.3).

        Ownership is the stored mapping's ``auto`` flag, and the decision
        runs inside ONE SQLite transaction with the ownership predicate in
        each UPDATE's WHERE clause (no app-side read-then-write):

        - empty / NULL stored mapping → written (``"persisted"``);
        - stored automatic mapping (``auto: true``) → replaced by the newly
          resolved mapping (``"refreshed_auto"``);
        - stored manual mapping (``auto: false`` or missing) → never
          overwritten (``"preserved_manual"``).

        A manual mapping committed concurrently can never be clobbered: the
        refresh UPDATE re-evaluates ``auto`` inside SQLite after acquiring
        the write lock, so it matches zero rows once the row is manual.

        Returns one of:
            ``"persisted"``        — no previous mapping; written;
            ``"refreshed_auto"``   — an automatic mapping was replaced;
            ``"preserved_manual"`` — an existing manual mapping was kept;
            ``"not_found"``        — no such dataset.

        ``value_type_hints`` are replaced on persist/refresh; when an
        existing manual mapping is preserved they are filled only when still
        empty (F4), so the profiling-time type hints are never dropped.
        """
        now = _utcnow()
        hints_json = json.dumps(value_type_hints) if value_type_hints else None
        with self.conn:
            cur = self.conn.execute(
                """UPDATE datasets
                     SET column_mapping=?,
                         value_type_hints=?,
                         updated_at=?
                   WHERE dataset_id=?
                     AND (column_mapping IS NULL
                          OR column_mapping IN ('', '{}', 'null'))""",
                (
                    json.dumps(mapping_dict),
                    json.dumps(value_type_hints or {}),
                    now,
                    dataset_id,
                ),
            )
            if cur.rowcount > 0:
                return "persisted"
            # Refresh only when the stored mapping is automatic.  json_valid
            # is checked first because json_extract raises on malformed JSON.
            cur = self.conn.execute(
                """UPDATE datasets
                     SET column_mapping=?,
                         value_type_hints=COALESCE(?, value_type_hints),
                         updated_at=?
                   WHERE dataset_id=?
                     AND CASE WHEN json_valid(column_mapping)
                              THEN json_extract(column_mapping, '$.auto')
                         END = 1""",
                (json.dumps(mapping_dict), hints_json, now, dataset_id),
            )
            if cur.rowcount > 0:
                return "refreshed_auto"
            exists = self.conn.execute(
                "SELECT 1 FROM datasets WHERE dataset_id=?", (dataset_id,)
            ).fetchone()
            if not exists:
                return "not_found"
            if value_type_hints:
                self.conn.execute(
                    """UPDATE datasets
                         SET value_type_hints=?, updated_at=?
                       WHERE dataset_id=?
                         AND (value_type_hints IS NULL
                              OR value_type_hints IN ('', '{}', 'null'))""",
                    (json.dumps(value_type_hints), now, dataset_id),
                )
        return "preserved_manual"

    def update_ingestion_staging(
        self,
        ingestion_id: str,
        staging_index: str,
    ) -> bool:
        """Persist the real staging-index name on an in-progress record
        (Phase 6.3, ES/SQLite saga property C.1/C.2).

        The record is created with ``staging_index=''`` because the name
        is not known until the ES connection is probed.  This update runs
        immediately after the staging index is created and BEFORE any bulk
        write or alias change, so a crash mid-ingestion leaves enough
        durable intent to identify (and, where authorized, clean up) the
        orphaned staging index.

        Guarded by ``status='in_progress'`` so a completed record is never
        rewritten.  Returns True when the row was updated.
        """
        cur = self.conn.execute(
            "UPDATE ingestion_history SET staging_index=? "
            "WHERE ingestion_id=? AND status='in_progress'",
            (staging_index, ingestion_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def conditional_fail(
        self,
        dataset_id: str,
        from_status: str,
        reason: str,
    ) -> bool:
        """Atomic INGESTING → FAILED transition guarded by *from_status*.

        Appends *reason* to the description only when the update actually
        fires.  Returns True when the row was updated, False when the
        status had already changed (stale read → no write).
        """
        cur = self.conn.execute(
            "SELECT description FROM datasets WHERE dataset_id=?",
            (dataset_id,),
        ).fetchone()
        desc = cur["description"] if cur else ""
        new_desc = (desc + f"\n[failed: {reason}]" if reason else desc) or desc

        affected = self.conn.execute(
            """UPDATE datasets
                 SET status='failed',
                     description=?,
                     updated_at=?
               WHERE dataset_id=? AND status=?""",
            (new_desc, _utcnow(), dataset_id, from_status),
        )
        self.conn.commit()
        return affected.rowcount > 0

    def force_fail_ingestion(self, dataset_id: str, reason: str) -> bool:
        """Atomically fail a stuck dataset and close its open latest attempt."""
        now = _utcnow()
        with self.conn:
            row = self.conn.execute(
                "SELECT description FROM datasets WHERE dataset_id=?",
                (dataset_id,),
            ).fetchone()
            if row is None:
                return False
            description = row["description"] or ""
            new_description = f"{description}\n[failed: {reason}]" if reason else description
            changed = self.conn.execute(
                """UPDATE datasets
                      SET status='failed', description=?, updated_at=?
                    WHERE dataset_id=? AND status='ingesting'""",
                (new_description, now, dataset_id),
            )
            if changed.rowcount != 1:
                return False
            self.conn.execute(
                """UPDATE ingestion_history
                      SET status='failed', completed_at=?, error_message=?
                    WHERE ingestion_id=(
                        SELECT ingestion_id FROM ingestion_history
                         WHERE dataset_id=? ORDER BY rowid DESC LIMIT 1
                    ) AND status='in_progress'""",
                (now, reason, dataset_id),
            )
        return True

    def claim_dataset_deletion(self, dataset_id: str) -> Optional[str]:
        """Conditionally claim deletion and return the resulting/current status."""
        allowed = ("created", "validated", "active", "failed")
        with self.conn:
            self.conn.execute(
                "UPDATE datasets SET updated_at=updated_at WHERE dataset_id=?",
                (dataset_id,),
            )
            row = self.conn.execute(
                "SELECT status FROM datasets WHERE dataset_id=?",
                (dataset_id,),
            ).fetchone()
            if row is None:
                return None
            status = row["status"]
            if status == "deleting":
                return status
            if status not in allowed:
                return status
            cur = self.conn.execute(
                """UPDATE datasets SET status='deleting', updated_at=?
                     WHERE dataset_id=? AND status=?
                       AND NOT EXISTS (
                           SELECT 1 FROM ingestion_history
                            WHERE dataset_id=? AND status='in_progress'
                       )""",
                (_utcnow(), dataset_id, status, dataset_id),
            )
            if cur.rowcount == 1:
                return "deleting"
            current = self.conn.execute(
                "SELECT status FROM datasets WHERE dataset_id=?",
                (dataset_id,),
            ).fetchone()
            return current["status"] if current is not None else None

    def delete_dataset(self, dataset_id: str) -> bool:
        """Finalize an already claimed deletion and purge history atomically."""
        with self.conn:
            cur = self.conn.execute(
                """UPDATE datasets SET status='deleted', updated_at=?
                     WHERE dataset_id=? AND status='deleting'""",
                (_utcnow(), dataset_id),
            )
            if cur.rowcount == 1:
                self.conn.execute(
                    "DELETE FROM ingestion_history WHERE dataset_id=?",
                    (dataset_id,),
                )
                return True
            row = self.conn.execute(
                "SELECT status FROM datasets WHERE dataset_id=?",
                (dataset_id,),
            ).fetchone()
            return bool(row is not None and row["status"] == "deleted")

    # -- ingestion history --------------------------------------------------

    def record_ingestion(
        self,
        dataset_id: str,
        source_filename: str,
        file_hash: str,
        staging_index: str,
        previous_index: Optional[str],
        document_count: int,
    ) -> str:
        ingestion_id = f"ing_{secrets.token_hex(6)}"
        self.conn.execute(
            """INSERT INTO ingestion_history
               (ingestion_id, dataset_id, source_filename, file_hash,
                staging_index, previous_index, document_count, status,
                error_message, created_at, completed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ingestion_id,
                dataset_id,
                source_filename,
                file_hash,
                staging_index,
                previous_index,
                document_count,
                "in_progress",
                None,
                _utcnow(),
                None,
            ),
        )
        self.conn.commit()
        return ingestion_id

    def complete_ingestion(
        self,
        ingestion_id: str,
        status: str,
        error_message: Optional[str] = None,
        staging_index: Optional[str] = None,
        document_count: Optional[int] = None,
    ) -> None:
        sets = ["status=?", "error_message=?", "completed_at=?"]
        params: List[Any] = [status, error_message, _utcnow()]
        if status == "failed":
            sets.extend(["capability_status='not_required'", "capability_error=NULL"])
        if status == "completed" and staging_index:
            sets.append("staging_index=?")
            params.append(staging_index)
        if status == "completed" and document_count is not None:
            sets.append("document_count=?")
            params.append(document_count)
        params.append(ingestion_id)
        self.conn.execute(
            f"UPDATE ingestion_history SET {', '.join(sets)} WHERE ingestion_id=?",
            tuple(params),
        )
        self.conn.commit()

    def ingestion_capability_status(
        self, ingestion_id: str
    ) -> Optional[str]:
        row = self.conn.execute(
            "SELECT capability_status FROM ingestion_history WHERE ingestion_id=?",
            (ingestion_id,),
        ).fetchone()
        return row["capability_status"] if row else None

    def complete_capability_recomputation(
        self,
        dataset_id: str,
        ingestion_id: str,
        capability_profile: CapabilityProfile,
    ) -> None:
        """Atomically persist the profile and mark its ingestion complete."""
        with self.conn:
            record = self.conn.execute(
                """SELECT status, capability_status FROM ingestion_history
                     WHERE ingestion_id=? AND dataset_id=?""",
                (ingestion_id, dataset_id),
            ).fetchone()
            if (
                record is None
                or record["status"] != "completed"
                or record["capability_status"] != "pending"
            ):
                raise RuntimeError(
                    "capability recomputation requires a completed ingestion "
                    "with pending capability status"
                )
            dataset_update = self.conn.execute(
                """UPDATE datasets SET capability_profile=?, updated_at=?
                     WHERE dataset_id=? AND status='ingesting'""",
                (
                    json.dumps(capability_profile.model_dump()),
                    _utcnow(),
                    dataset_id,
                ),
            )
            if dataset_update.rowcount != 1:
                raise RuntimeError(
                    "dataset is no longer INGESTING; capability profile was "
                    "not persisted"
                )
            state_update = self.conn.execute(
                """UPDATE ingestion_history
                     SET capability_status='completed', capability_error=NULL
                   WHERE ingestion_id=? AND dataset_id=?
                     AND status='completed' AND capability_status='pending'""",
                (ingestion_id, dataset_id),
            )
            if state_update.rowcount != 1:
                raise RuntimeError(
                    "capability recomputation state changed concurrently"
                )

    def fail_capability_recomputation(
        self, ingestion_id: str, error_message: str
    ) -> bool:
        cur = self.conn.execute(
            """UPDATE ingestion_history
                 SET capability_status='failed', capability_error=?
               WHERE ingestion_id=? AND status='completed'
                 AND capability_status='pending'""",
            (error_message, ingestion_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def ingestion_history(self, dataset_id: str) -> List[IngestionRecord]:
        rows = self.conn.execute(
            "SELECT * FROM ingestion_history WHERE dataset_id=? "
            "ORDER BY created_at DESC, rowid DESC",
            (dataset_id,),
        ).fetchall()
        return [_row_to_ingestion(r) for r in rows]

    def get_ingestion(self, ingestion_id: str) -> Optional[IngestionRecord]:
        row = self.conn.execute(
            "SELECT * FROM ingestion_history WHERE ingestion_id=?",
            (ingestion_id,),
        ).fetchone()
        return _row_to_ingestion(row) if row is not None else None

    def latest_ingestion(self, dataset_id: str) -> Optional[IngestionRecord]:
        """Return the most recently inserted attempt for *dataset_id*.

        Uses authoritative insertion order (``rowid``) instead of the
        presentation ordering in :meth:`ingestion_history`, so a legacy
        record with a malformed ``created_at`` cannot be mistaken for the
        newest attempt.
        """
        row = self.conn.execute(
            "SELECT * FROM ingestion_history WHERE dataset_id=? "
            "ORDER BY rowid DESC LIMIT 1",
            (dataset_id,),
        ).fetchone()
        return _row_to_ingestion(row) if row is not None else None
