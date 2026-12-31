"""High-level dataset management operations.

All business rules — lifecycle transitions, safe deletion, ingestion
status updates — live here.  The :class:`DatasetRepository` is the only
I/O dependency so the manager can be tested with a temp SQLite DB.
"""

import os
import sqlite3
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Literal,
    Optional,
    Tuple,
    Union,
    overload,
)

from financial_mcp.datasets.lifecycle import InvalidTransition, assert_transition
from financial_mcp.datasets.models import (
    Dataset,
    DatasetStatus,
    IngestionRecord,
    IngestionStartSnapshot,
)
from financial_mcp.datasets.repository import DatasetRepository, default_db_path
from financial_mcp.datasets.models import CapabilityProfile


class DatasetNotFound(LookupError):
    pass


def _resolve_alias_safely(
    resolve_alias_target: "Callable[[str], Optional[str]]",
    alias: str,
) -> Optional[str]:
    """Invoke the alias resolver without letting an exception escape.

    Phase 6.3.1 (P0) fail-safe contract: a resolver that raises (ES
    unreachable, socket error, ...) is treated exactly like one that
    returns ``None`` — the lookup is unresolvable, so recovery must
    report ``ambiguous`` and change no durable state.
    """
    try:
        return resolve_alias_target(alias)
    except Exception:
        return None


class DatasetManager:
    def __init__(
        self,
        repo: Optional[DatasetRepository] = None,
        db_path: str = "",
        read_only: bool = False,
    ) -> None:
        if repo is None:
            # Phase 9.3 (F4): explicit db_path > FINANCIAL_MCP_DB_PATH >
            # platform data dir (resolved at call time).
            path = db_path or default_db_path()
            repo = DatasetRepository(path, read_only=read_only)
        self.repo = repo

    # -- CRUD --------------------------------------------------------------

    def create_dataset(
        self,
        name: str,
        description: str = "",
        source_filename: Optional[str] = None,
        file_path: Optional[str] = None,
        currency: str = "IDR",
        column_mapping: Optional[dict] = None,
        allow_subunit: bool = False,
        value_type_hints: Optional[Dict[str, str]] = None,
        locale: Optional[str] = None,
    ) -> Dataset:
        if not name.strip():
            raise ValueError("dataset name must not be empty")
        return self.repo.create_dataset(
            dataset_name=name,
            description=description,
            source_filename=source_filename,
            file_path=file_path,
            currency=currency,
            column_mapping=column_mapping,
            allow_subunit=allow_subunit,
            value_type_hints=value_type_hints,
            locale=locale,
        )

    def list_datasets(self, include_deleted: bool = False) -> List[Dataset]:
        return self.repo.list_datasets(include_deleted=include_deleted)

    def list_datasets_with_errors(self, include_deleted: bool = False):
        return self.repo.list_datasets_with_errors(include_deleted=include_deleted)

    def list_dataset_identities(self, include_deleted: bool = False):
        return self.repo.list_dataset_identities(include_deleted=include_deleted)

    def get_dataset(self, dataset_id: str) -> Dataset:
        ds = self.repo.get_dataset(dataset_id)
        if ds is None:
            raise DatasetNotFound(f"dataset {dataset_id!r} not found")
        return ds

    def update_dataset(self, dataset_id: str, **changes: Any) -> Dataset:
        """Patch only explicitly supplied mutable metadata fields."""
        return self.repo.update_dataset(dataset_id, **changes)

    # -- lifecycle ---------------------------------------------------------

    def _transition(self, ds: Dataset, target: str) -> Dataset:
        assert_transition(ds.status, target)
        if not self.repo.conditional_transition(
            ds.dataset_id, from_status=ds.status, to_status=target,
        ):
            fresh = self.get_dataset(ds.dataset_id)
            raise InvalidTransition(fresh.status, target)
        return self.get_dataset(ds.dataset_id)

    def mark_profiling(self, dataset_id: str) -> Dataset:
        return self._transition(self.get_dataset(dataset_id), DatasetStatus.PROFILING)

    def mark_validated(self, dataset_id: str) -> Dataset:
        return self._transition(self.get_dataset(dataset_id), DatasetStatus.VALIDATED)

    def mark_active(self, dataset_id: str, active_index: str, active_alias: str, doc_count: int) -> Dataset:
        ds = self.get_dataset(dataset_id)
        # F-061: idempotent re-activation.  run_ingest() already calls
        # mark_active() after the confirmed alias switch; complete_ingestion()
        # calls it a second time.  If the dataset is already ACTIVE and the
        # metadata has not changed, return without re-asserting the
        # INGESTING->ACTIVE transition (which would raise on ACTIVE->ACTIVE).
        if ds.status == DatasetStatus.ACTIVE and ds.active_index == active_index and ds.active_alias == active_alias:
            return ds
        assert_transition(ds.status, DatasetStatus.ACTIVE)
        # Phase 6.3 (D8): conditional write — a concurrent transition that
        # moved the dataset out of the status we just read must not be
        # overwritten by this stale read-assert-write.  The SQL guard makes
        # the transition atomic; the re-read classifies the loss.
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ok = self.repo.conditional_activate(
            dataset_id,
            from_status=ds.status,
            active_index=active_index,
            active_alias=active_alias,
            document_count=doc_count,
            last_ingested_at=now,
        )
        if not ok:
            fresh = self.get_dataset(dataset_id)
            if (fresh.status == DatasetStatus.ACTIVE
                    and fresh.active_index == active_index
                    and fresh.active_alias == active_alias):
                return fresh  # concurrent writer reached the same state
            raise InvalidTransition(fresh.status, DatasetStatus.ACTIVE)
        return self.get_dataset(dataset_id)

    def mark_failed(self, dataset_id: str, reason: str = "") -> Dataset:
        ds = self.get_dataset(dataset_id)
        assert_transition(ds.status, DatasetStatus.FAILED)
        # Phase 6.3 (D8): conditional write, same rationale as mark_active.
        ok = self.repo.conditional_fail(
            dataset_id, from_status=ds.status, reason=reason,
        )
        if not ok:
            fresh = self.get_dataset(dataset_id)
            if fresh.status == DatasetStatus.FAILED:
                return fresh  # concurrent writer already failed it
            raise InvalidTransition(fresh.status, DatasetStatus.FAILED)
        return self.get_dataset(dataset_id)

    def ingest_start(self, dataset_id: str) -> Dataset:
        """Transition to INGESTING.  Call before starting the ES staging flow."""
        return self._transition(
            self.get_dataset(dataset_id), DatasetStatus.INGESTING
        )

    # -- Phase 6.3: guarded ingestion lifecycle ----------------------------
    #
    # run_ingest() is the single chokepoint that owns the lifecycle; the
    # methods below are the guarded primitives it drives.  The register
    # scripts no longer wrap ingestions with begin_ingestion()/
    # complete_ingestion() — doing both produced duplicate orchestration
    # and left the canonical CLI path (python -m financial_mcp.ingest
    # --csv) with no lifecycle at all (Phase 6.3 audit defects D1/D2/D7).

    @overload
    def start_ingestion(
        self,
        dataset_id: str,
        source_filename: str = "",
        file_hash: str = "",
        *,
        with_snapshot: Literal[True],
    ) -> tuple[
        Optional[str], Optional[str], Optional[IngestionStartSnapshot]
    ]: ...

    @overload
    def start_ingestion(
        self,
        dataset_id: str,
        source_filename: str = "",
        file_hash: str = "",
        *,
        with_snapshot: Literal[False] = False,
    ) -> tuple[Optional[str], Optional[str]]: ...

    def start_ingestion(
        self,
        dataset_id: str,
        source_filename: str = "",
        file_hash: str = "",
        *,
        with_snapshot: bool = False,
    ) -> Union[
        tuple[Optional[str], Optional[str]],
        tuple[Optional[str], Optional[str], Optional[IngestionStartSnapshot]],
    ]:
        """Guarded begin of one ingestion attempt (Phase 6.3, contract B).

        Atomically transitions the dataset to INGESTING and opens a
        durable ``in_progress`` ingestion record carrying the
        complete pre-ingestion state as recovery intent (saga property C.2).
        Every transition is a conditional SQL update guarded by the
        status that was just read, so two concurrent attempts for the
        same dataset can never both win (B.8): the loser is rejected
        here, before any Elasticsearch state is touched.

        Retry semantics (B/E): a dataset in FAILED is walked through
        FAILED -> VALIDATED -> INGESTING, matching the existing state
        machine (FAILED -> INGESTING is not a legal transition).

        Returns:
            By default, ``(ingestion_id, None)`` on success or
            ``(None, reason)`` on rejection. With ``with_snapshot=True``,
            the authoritative pre-ingestion snapshot is appended to the tuple.

        The record's ``staging_index`` starts empty (the name is unknown
        until the ES probe) and is filled in via
        :meth:`DatasetRepository.update_ingestion_staging` before any
        bulk write or alias change.
        """
        # Phase 6.3.1 (P0): the status transition AND the ingestion_history
        # INSERT run in ONE SQLite transaction (repository
        # .start_ingestion_atomic).  A crash between them can no longer
        # leave an INGESTING dataset without the attempt record that owns
        # it — the transaction rolls back as a unit.
        started = self.repo.start_ingestion_atomic(
            dataset_id,
            source_filename=source_filename,
            file_hash=file_hash,
        )
        return started if with_snapshot else started[:2]

    @overload
    def start_ingestion_with_mapping(
        self,
        dataset_id: str,
        source_filename: str,
        mapping_dict: Dict[str, Any],
        value_type_hints: Optional[Dict[str, str]] = None,
        *,
        file_hash: str = "",
        with_snapshot: Literal[True],
    ) -> tuple[
        Optional[str],
        Optional[str],
        str,
        Dict[str, Any],
        Optional[IngestionStartSnapshot],
    ]: ...

    @overload
    def start_ingestion_with_mapping(
        self,
        dataset_id: str,
        source_filename: str,
        mapping_dict: Dict[str, Any],
        value_type_hints: Optional[Dict[str, str]] = None,
        *,
        file_hash: str = "",
        with_snapshot: Literal[False] = False,
    ) -> tuple[Optional[str], Optional[str], str, Dict[str, Any]]: ...

    def start_ingestion_with_mapping(
        self,
        dataset_id: str,
        source_filename: str,
        mapping_dict: Dict[str, Any],
        value_type_hints: Optional[Dict[str, str]] = None,
        *,
        file_hash: str = "",
        with_snapshot: bool = False,
    ) -> Union[
        tuple[Optional[str], Optional[str], str, Dict[str, Any]],
        tuple[
            Optional[str],
            Optional[str],
            str,
            Dict[str, Any],
            Optional[IngestionStartSnapshot],
        ],
    ]:
        """Choose/persist the mapping and lock it for a complete ingestion."""
        started = self.repo.start_ingestion_with_mapping_atomic(
            dataset_id,
            source_filename=source_filename,
            mapping_dict=mapping_dict,
            value_type_hints=value_type_hints,
            file_hash=file_hash,
        )
        return started if with_snapshot else started[:4]

    def note_staging_index(self, ingestion_id: str, staging_index: str) -> bool:
        """Persist the staging-index name on an open ingestion record
        (Phase 6.3, C.1/C.2).

        Called by :func:`financial_mcp.ingest.run_ingest` immediately
        after the staging index is created and BEFORE any bulk write or
        alias change, so a crash mid-ingestion leaves enough durable
        intent to identify the orphaned staging index during recovery.

        Delegates to :meth:`DatasetRepository.update_ingestion_staging`;
        returns True when the row was updated (False for a completed
        record or unknown id).
        """
        return self.repo.update_ingestion_staging(ingestion_id, staging_index)

    def get_ingestion_start_snapshot(
        self, ingestion_id: str,
    ) -> Optional[IngestionStartSnapshot]:
        record = self.repo.get_ingestion(ingestion_id)
        if record is None or not record.previous_status:
            return None
        return IngestionStartSnapshot(
            status=record.previous_status,
            active_index=record.previous_index,
            active_alias=record.previous_alias,
            document_count=record.previous_document_count,
        )

    def finish_ingestion_success(
        self,
        dataset_id: str,
        ingestion_id: str,
        active_index: str,
        active_alias: str,
        doc_count: int,
        defer_activation: bool = False,
    ) -> str:
        """Terminal resolution of a successful attempt (C.4-C.6).

        Saga ordering: the ingestion record is completed FIRST, then the
        dataset row is conditionally activated.  A crash between the two
        leaves ``status=ingesting`` plus a completed record whose staging
        index the alias already targets — exactly the state
        :meth:`reconcile_stuck_ingestions` resolves by inspecting the
        actual alias (SQLite state is never trusted blindly).

        When ``defer_activation`` is true, verified active-index metadata is
        persisted while retaining ``INGESTING`` until capability
        recomputation releases the CSV mapping guard. Recovery does not
        activate a CSV record unless its durable capability status is
        ``completed``.

        Returns ``"ok"`` or ``"failed: <reason>"``; the ingestion's ES
        success is never downgraded by a metadata failure — the
        discrepancy is left recoverable instead.
        """
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            self.repo.complete_ingestion(
                ingestion_id, "completed",
                staging_index=active_index, document_count=doc_count,
            )
            if defer_activation:
                ok = self.repo.conditional_set_ingestion_metadata(
                    dataset_id,
                    active_index=active_index,
                    active_alias=active_alias,
                    document_count=doc_count,
                    last_ingested_at=now,
                )
                if ok:
                    return "ok"
                fresh = self.get_dataset(dataset_id)
                return (
                    f"failed: dataset status changed concurrently to "
                    f"{fresh.status!r}; left INGESTING for reconcile_stuck_ingestions"
                )
            ok = self.repo.conditional_activate(
                dataset_id,
                from_status=DatasetStatus.INGESTING,
                active_index=active_index,
                active_alias=active_alias,
                document_count=doc_count,
                last_ingested_at=now,
            )
            if ok:
                return "ok"
            fresh = self.get_dataset(dataset_id)
            if (fresh.status == DatasetStatus.ACTIVE
                    and fresh.active_index == active_index
                    and fresh.active_alias == active_alias):
                return "ok"  # concurrent writer reached the same state
            return (
                f"failed: dataset status changed concurrently to "
                f"{fresh.status!r}; left INGESTING for reconcile_stuck_ingestions"
            )
        except Exception as exc:  # noqa: BLE001 — report, never fail the ingest
            return f"failed: {exc}"

    def activate_after_capability_recomputation(
        self,
        dataset_id: str,
        ingestion_id: str,
        active_index: str,
        active_alias: str,
        doc_count: int,
    ) -> str:
        """Release the mapping guard only after its capability profile exists."""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            ok = self.repo.activate_after_capability_completion(
                dataset_id,
                ingestion_id=ingestion_id,
                active_index=active_index,
                active_alias=active_alias,
                document_count=doc_count,
                last_ingested_at=now,
            )
            if ok:
                return "ok"
            fresh = self.get_dataset(dataset_id)
            if (
                fresh.status == DatasetStatus.ACTIVE
                and fresh.active_index == active_index
                and fresh.active_alias == active_alias
            ):
                return "ok"
            return (
                f"failed: dataset status changed concurrently to "
                f"{fresh.status!r}; left INGESTING for reconcile_stuck_ingestions"
            )
        except Exception as exc:  # noqa: BLE001 — report, never fail the ingest
            return f"failed: {exc}"

    def finish_ingestion_failure(
        self,
        dataset_id: str,
        ingestion_id: str,
        error: str,
        previous_index: Optional[str] = None,
        previous_alias: Optional[str] = None,
        previous_doc_count: int = 0,
        previous_state: Optional[IngestionStartSnapshot] = None,
    ) -> str:
        """Terminal resolution of a failed attempt (B.5).

        The record is completed as ``failed`` first.  Then, when the
        alias switch never completed and the dataset had a previous
        active state, that state is **restored** — the dataset keeps
        serving its old data and is NOT marked failed.  First-ingestion
        failures transition INGESTING -> FAILED.  Never called for
        ambiguous switch outcomes (those stay INGESTING + in_progress
        for recovery to resolve against the live alias).

        Returns ``"ok"`` or ``"failed: <reason>"``.
        """
        try:
            record = self.repo.get_ingestion(ingestion_id)
            if previous_state is None and record is not None:
                if record.previous_status:
                    previous_state = IngestionStartSnapshot(
                        status=record.previous_status,
                        active_index=record.previous_index,
                        active_alias=record.previous_alias,
                        document_count=record.previous_document_count,
                    )
                else:
                    if previous_index is None:
                        previous_index = record.previous_index
                    if previous_alias is None:
                        previous_alias = record.previous_alias
                    if previous_doc_count == 0:
                        previous_doc_count = record.previous_document_count
            if previous_state is not None:
                previous_index = previous_state.active_index
                previous_alias = previous_state.active_alias
                previous_doc_count = previous_state.document_count
            self.repo.complete_ingestion(ingestion_id, "failed", error)
            ds = self.get_dataset(dataset_id)
            if previous_index:
                # Restore the previous ACTIVE state: the alias still
                # serves the old index, so the dataset is not failed.
                from datetime import datetime, timezone
                now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                ok = self.repo.conditional_activate(
                    dataset_id,
                    from_status=DatasetStatus.INGESTING,
                    active_index=previous_index,
                    active_alias=previous_alias or "",
                    document_count=previous_doc_count,
                    last_ingested_at=ds.last_ingested_at or now,
                )
            else:
                ok = self.repo.conditional_fail(
                    dataset_id, from_status=DatasetStatus.INGESTING, reason=error,
                )
            if ok:
                return "ok"
            fresh = self.get_dataset(dataset_id)
            if previous_index:
                if (fresh.status == DatasetStatus.ACTIVE
                        and fresh.active_index == previous_index):
                    return "ok"
            elif fresh.status == DatasetStatus.FAILED:
                return "ok"
            return (
                f"failed: dataset status changed concurrently to "
                f"{fresh.status!r}; left INGESTING for reconcile_stuck_ingestions"
            )
        except Exception as exc:  # noqa: BLE001 — report, never mask the error
            return f"failed: {exc}"

    # -- deletion ----------------------------------------------------------

    def delete_dataset(self, dataset_id: str) -> Dataset:
        """Mark a dataset as deleted.  Only ACTIVE/CREATED/FAILED/VALIDATED
        datasets may be deleted; an INGESTING dataset must not be deleted
        mid-flight. The conditional DELETING claim prevents a concurrent
        ingestion start; the final status and history purge share a transaction.
        """
        status = self.repo.claim_dataset_deletion(dataset_id)
        if status is None:
            raise DatasetNotFound(f"dataset {dataset_id!r} not found")
        if status == DatasetStatus.DELETED:
            return self.get_dataset(dataset_id)
        if status != DatasetStatus.DELETING:
            if status == DatasetStatus.INGESTING:
                raise ValueError(
                    f"cannot delete dataset {dataset_id!r} while ingestion "
                    "is in progress"
                )
            raise InvalidTransition(status, DatasetStatus.DELETING)
        if not self.repo.delete_dataset(dataset_id):
            raise RuntimeError(
                f"failed to finalize deletion for dataset {dataset_id!r}"
            )
        return self.get_dataset(dataset_id)

    # -- ingestion history -------------------------------------------------

    def begin_ingestion(
        self,
        dataset_id: str,
        source_filename: str,
        file_hash: str,
        staging_index: str,
        previous_index: Optional[str],
        document_count: int,
    ) -> str:
        """Legacy wrapper; the repository's transaction determines prior state.

        ``previous_index`` remains accepted for call compatibility but is
        intentionally not used as recovery intent.
        """
        ingestion_id, error, _snapshot = self.repo.start_ingestion_atomic(
            dataset_id,
            source_filename=source_filename,
            file_hash=file_hash,
            staging_index=staging_index,
            document_count=document_count,
            persist_source_filename=True,
        )
        if ingestion_id is None:
            raise ValueError(error or "failed to start ingestion")
        return ingestion_id

    def complete_ingestion(
        self,
        dataset_id: str,
        ingestion_id: str,
        success: bool,
        active_index: Optional[str] = None,
        active_alias: Optional[str] = None,
        doc_count: int = 0,
        error: Optional[str] = None,
    ) -> Dataset:
        self.repo.complete_ingestion(
            ingestion_id,
            "completed" if success else "failed",
            error,
            staging_index=active_index if success else None,
            document_count=doc_count if success else None,
        )
        ds = self.get_dataset(dataset_id)
        if success:
            self.mark_active(dataset_id, active_index or "", active_alias or "", doc_count)
        else:
            self.mark_failed(dataset_id, error or "")
        return ds

    def ingestion_history(self, dataset_id: str) -> List[IngestionRecord]:
        return self.repo.ingestion_history(dataset_id)

    def latest_ingestion(self, dataset_id: str) -> Optional[IngestionRecord]:
        """Return the most recently inserted attempt (insertion order)."""
        return self.repo.latest_ingestion(dataset_id)

    def reconcile_stuck_ingestions(
        self,
        resolve_alias_target: "Callable[[str], Optional[str]]",
        *,
        apply: bool = True,
        dataset_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Detect and reconcile datasets stuck in INGESTING status.

        A dataset is *stuck* when its status is INGESTING but the run
        that owns the attempt is gone.  Phase 6.3 extends the decision
        tree to every record state:

        - no record at all → pre-attempt crash → conditional_fail;
        - ``in_progress`` record → crash mid-attempt → the alias decides;
          non-CSV/legacy records keep the prior recovery behavior, while a
          CSV record remains INGESTING until its durable capability state is
          completed;
        - ``completed`` record → alias==staging; a CSV with pending/failed
          capabilities first repairs active metadata while remaining
          INGESTING, and activates only after durable capability completion;
        - ``failed`` record → status never resolved → alias positively
          targets previous/None-consistent state → restore/fail.

        An unresolvable alias lookup (resolver returns ``None``) is
        ALWAYS ambiguous — no state change is ever driven by a failed
        lookup (the pinned 6.2.2 fail-safe contract).

        This method is **safe to call at any time**.  It takes a
        *read-only* alias resolver callable
        (``alias -> active_index_or_None``) so the caller controls which
        ES backend is queried; the manager itself makes no ES connection.

        For each stuck dataset:
        1. The actual ES alias target is inspected via *resolve_alias_target*.
        2. If the alias target matches the last ingestion's staging index,
           CSV active metadata is conditionally repaired; activation still
           requires durable capability completion.
        3. If the alias target does NOT match (or cannot be determined),
           the dataset is left in INGESTING and a diagnostic is returned
           so an operator can run :func:`rollback_alias` manually.
           No destructive recovery is attempted in ambiguous states.

        Args:
            resolve_alias_target: callable taking an alias name and
                returning the physical index it targets, or ``None``
                when the alias does not exist or the lookup fails.

        Returns:
            A list of diagnostic dicts, one per stuck dataset:
            ``{"dataset_id", "action", "detail"}`` where ``action`` is
            one of ``"recovered"`` or ``"ambiguous"``.

            Phase 9.2: the registry listing isolates corrupt rows —
            a dataset whose persisted locale or capability profile fails
            validation is never reconstructed (and therefore never mutates
            state). It is reported as an entry with
            ``action="skipped_corrupt"`` whose detail states metadata is
            corrupt and ingestion history was not inspected, so the open-record
            state is unknown.  An I/O failure while reading a dataset's
            ingestion history (``sqlite3.Error`` or ``OSError``) produces
            the same read-only diagnostic with the note that history
            inspection failed; any other exception propagates.  Healthy
            datasets keep their prior behavior; corrupt rows are never
            written to.
        """
        if not apply:
            # Run the exact apply decision tree against an in-memory SQLite
            # snapshot. This preserves meaningful predictions while making
            # it impossible for this call to write to the source registry.
            snapshot = sqlite3.connect(":memory:")
            self.repo.conn.backup(snapshot)
            snapshot.row_factory = sqlite3.Row
            snapshot.execute("PRAGMA foreign_keys = ON")
            shadow_repo = DatasetRepository.__new__(DatasetRepository)
            shadow_repo.db_path = ":memory:"
            shadow_repo.read_only = False
            shadow_repo._conn = snapshot
            shadow = DatasetManager(repo=shadow_repo)
            try:
                predicted = shadow.reconcile_stuck_ingestions(
                    resolve_alias_target,
                    apply=True,
                    dataset_id=dataset_id,
                )
            finally:
                shadow_repo.close()
            return [
                {**entry, "predicted": True, "predicted_action": entry["action"]}
                for entry in predicted
            ]

        from financial_mcp.datasets.models import DatasetStatus
        from financial_mcp.es_client import dataset_alias

        results: List[Dict[str, Any]] = []
        datasets, corrupt = self.repo._load_dataset_rows()
        for exc in corrupt:
            if dataset_id is not None and exc.dataset_id != dataset_id:
                continue
            results.append({
                "dataset_id": exc.dataset_id,
                "action": "skipped_corrupt",
                "detail": (
                    f"persisted metadata for dataset {exc.dataset_id!r} is "
                    f"corrupt ({type(exc).__name__}); metadata was not "
                    "inspected and its ingestion history was not read; "
                    "the open-record state is unknown. Repair the stored "
                    "metadata using its relevant repair path, then reconcile again."
                ),
            })
        for ds in datasets:
            if dataset_id is not None and ds.dataset_id != dataset_id:
                continue
            # Phase 9.2.1: per-dataset ingestion-history read with a
            # narrow fault boundary.  Only I/O-level failures
            # (``sqlite3.Error``, ``OSError``) are isolated into the
            # read-only diagnostic — a programming error must propagate
            # rather than be silently downgraded to a skipped row.
            # Nothing has been mutated at this point.
            try:
                history = self.repo.ingestion_history(ds.dataset_id)
            except (sqlite3.Error, OSError) as exc:
                results.append({
                    "dataset_id": ds.dataset_id,
                    "action": "skipped_corrupt",
                    "detail": (
                        f"ingestion history inspection failed for dataset "
                        f"{ds.dataset_id!r} ({type(exc).__name__}: "
                        f"{exc}); the open-record state is unknown. No "
                        "dataset state was changed; inspect the durable "
                        "ingestion history manually and reconcile again."
                    ),
                })
                continue
            if ds.status == DatasetStatus.ACTIVE:
                # Phase 6.3.1 (P0): repair the legacy intermediate state
                # ACTIVE + open record.  The pre-6.3.1 in_progress path
                # activated the dataset BEFORE closing the record; a crash
                # between those writes left exactly this combination, which
                # the old reconcile skipped forever (it only scanned
                # INGESTING).  The alias remains the ground truth; no write
                # is ever driven by an unresolvable lookup.
                last_ing = history[0] if history else None
                if last_ing is None or last_ing.status != "in_progress":
                    continue
                alias = dataset_alias(ds.dataset_id)
                actual_target = _resolve_alias_safely(resolve_alias_target, alias)
                if actual_target is None:
                    results.append({
                        "dataset_id": ds.dataset_id,
                        "action": "ambiguous",
                        "detail": (
                            f"dataset ACTIVE with open ingestion record "
                            f"{last_ing.ingestion_id!r} but alias {alias!r} "
                            f"is unresolvable; operator should inspect."
                        ),
                    })
                    continue
                if (
                    last_ing.staging_index
                    and actual_target == last_ing.staging_index
                    and ds.active_index == last_ing.staging_index
                ):
                    self.repo.complete_ingestion(
                        last_ing.ingestion_id, "completed",
                        "recovered by reconcile_stuck_ingestions: dataset "
                        "already ACTIVE on the staging index",
                        staging_index=last_ing.staging_index,
                        document_count=(
                            last_ing.document_count or ds.document_count
                        ),
                    )
                    results.append({
                        "dataset_id": ds.dataset_id,
                        "action": "recovered",
                        "detail": (
                            f"dataset already ACTIVE on {actual_target!r}; "
                            f"closed dangling ingestion record "
                            f"{last_ing.ingestion_id!r} as completed"
                        ),
                    })
                elif actual_target == ds.active_index:
                    self.repo.complete_ingestion(
                        last_ing.ingestion_id, "failed",
                        "recovered by reconcile_stuck_ingestions: dataset "
                        "ACTIVE on the previous index; attempt never activated",
                    )
                    results.append({
                        "dataset_id": ds.dataset_id,
                        "action": "recovered",
                        "detail": (
                            f"dataset ACTIVE on {actual_target!r}; closed "
                            f"dangling ingestion record "
                            f"{last_ing.ingestion_id!r} as failed"
                        ),
                    })
                else:
                    results.append({
                        "dataset_id": ds.dataset_id,
                        "action": "ambiguous",
                        "detail": (
                            f"dataset ACTIVE on {ds.active_index!r} but alias "
                            f"{alias!r} targets {actual_target!r} and record "
                            f"{last_ing.ingestion_id!r} is still in_progress; "
                            f"operator should inspect."
                        ),
                    })
                continue
            if ds.status != DatasetStatus.INGESTING:
                continue

            # Phase 6.3 (D4): ingestion_history is ordered created_at DESC,
            # so the NEWEST attempt is history[0].  The pre-6.3 code read
            # history[-1] — the OLDEST record — so any dataset with more
            # than one attempt reconciled against a stale staging index.
            last_ing = history[0] if history else None
            if last_ing is None:
                # INGESTING but no ingestion record at all — pre-ingest
                # crash; safe to transition to FAILED (no ES state changed).
                # Use conditional_fail to guard against a concurrent write
                # that has already moved the dataset out of INGESTING.
                ok = self.repo.conditional_fail(
                    ds.dataset_id,
                    from_status=DatasetStatus.INGESTING,
                    reason="stuck INGESTING with no ingestion record",
                )
                if ok:
                    results.append({
                        "dataset_id": ds.dataset_id,
                        "action": "recovered",
                        "detail": "no ingestion record; marked FAILED",
                    })
                else:
                    # Another process already advanced the dataset; do not
                    # overwrite the newer state.
                    results.append({
                        "dataset_id": ds.dataset_id,
                        "action": "ambiguous",
                        "detail": (
                            "no ingestion record but dataset state has "
                            "already changed (concurrent recovery); "
                            "skipped to avoid overwriting newer state."
                        ),
                    })
                continue

            # INGESTING with an ingestion record: the actual Elasticsearch
            # alias is the ONLY ground truth (Phase 6.3, contract E — a
            # record's status alone never proves anything).
            alias = dataset_alias(ds.dataset_id)
            actual_target = _resolve_alias_safely(resolve_alias_target, alias)
            expected_target = last_ing.staging_index
            previous = (
                last_ing.previous_index
                if last_ing.previous_status
                else (last_ing.previous_index or ds.active_index)
            )

            if last_ing.status == "completed":
                if expected_target and actual_target == expected_target:
                    if last_ing.capability_status in ("pending", "failed"):
                        reason = (
                            last_ing.capability_error
                            if last_ing.capability_status == "failed"
                            else "recomputation has not completed"
                        )
                        from datetime import datetime, timezone
                        metadata_time = (
                            last_ing.completed_at
                            or last_ing.created_at
                            or datetime.now(timezone.utc).strftime(
                                "%Y-%m-%dT%H:%M:%SZ"
                            )
                        )
                        try:
                            metadata_saved = (
                                self.repo
                                .conditional_set_completed_ingestion_metadata(
                                    ds.dataset_id,
                                    ingestion_id=last_ing.ingestion_id,
                                    active_index=expected_target,
                                    active_alias=alias,
                                    document_count=last_ing.document_count,
                                    last_ingested_at=metadata_time,
                                )
                            )
                        except sqlite3.Error as exc:
                            results.append({
                                "dataset_id": ds.dataset_id,
                                "action": "pending",
                                "detail": (
                                    f"alias {alias!r} targets verified staging "
                                    f"{expected_target!r}, but active metadata "
                                    f"could not be persisted: {exc}. Dataset "
                                    "remains INGESTING and capability state is "
                                    f"{last_ing.capability_status}; operator "
                                    "intervention is required."
                                ),
                            })
                            continue
                        if not metadata_saved:
                            results.append({
                                "dataset_id": ds.dataset_id,
                                "action": "ambiguous",
                                "detail": (
                                    "alias targets the recorded staging index, "
                                    "but the dataset or latest ingestion changed "
                                    "concurrently; active metadata was not "
                                    "overwritten."
                                ),
                            })
                            continue
                        results.append({
                            "dataset_id": ds.dataset_id,
                            "action": "pending",
                            "detail": (
                                f"alias {alias!r} targets verified staging "
                                f"{expected_target!r}; active index, alias, "
                                f"document count, and timestamp were persisted. "
                                f"Capability recomputation is "
                                f"{last_ing.capability_status}: {reason}; "
                                "dataset remains INGESTING. Automatic recovery "
                                "will not bypass recomputation; operator "
                                "intervention is required."
                            ),
                        })
                        continue
                    # Unambiguous: alias already points to the new index.
                    # Use conditional_activate to atomically guard the
                    # INGESTING→ACTIVE transition against a concurrent write.
                    from datetime import datetime, timezone
                    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if last_ing.capability_status == "completed":
                        ok = self.repo.activate_after_capability_completion(
                            ds.dataset_id,
                            ingestion_id=last_ing.ingestion_id,
                            active_index=actual_target or "",
                            active_alias=alias,
                            document_count=last_ing.document_count,
                            last_ingested_at=now,
                        )
                    else:
                        ok = self.repo.conditional_activate(
                            ds.dataset_id,
                            from_status=DatasetStatus.INGESTING,
                            active_index=actual_target or "",
                            active_alias=alias,
                            document_count=last_ing.document_count,
                            last_ingested_at=now,
                        )
                    if ok:
                        results.append({
                            "dataset_id": ds.dataset_id,
                            "action": "recovered",
                            "detail": (
                                f"alias {alias!r} targets {actual_target!r} "
                                f"(staging); marked ACTIVE"
                            ),
                        })
                    else:
                        results.append({
                            "dataset_id": ds.dataset_id,
                            "action": "ambiguous",
                            "detail": (
                                f"alias {alias!r} targets {actual_target!r} but "
                                f"the dataset state has already changed "
                                f"(concurrent recovery); skipped to avoid "
                                f"overwriting newer state."
                            ),
                        })
                else:
                    # Ambiguous: alias does not point to the expected staging
                    # index (or lookup failed).  No automatic recovery.
                    results.append({
                        "dataset_id": ds.dataset_id,
                        "action": "ambiguous",
                        "detail": (
                            f"alias {alias!r} targets {actual_target!r}, "
                            f"expected staging index {expected_target!r}. "
                            f"Operator should inspect the alias and call "
                            f"rollback_alias() or mark_active() manually."
                        ),
                    })
                continue

            if last_ing.status == "in_progress":
                # Phase 6.3 (E/D6): crash mid-attempt.  The run died before
                # its own terminal write; the alias decides the outcome.
                if expected_target and actual_target == expected_target:
                    # The switch was applied server-side before the crash.
                    # shortcut: document_count is unknown without a live
                    # query; the record's value (0 for records begun by
                    # start_ingestion) is used until the next re-ingest.
                    #
                    # Phase 6.3.1 (P0) saga ordering: close the ingestion
                    # record FIRST, then conditionally activate the dataset.
                    # A crash between the two writes leaves
                    # INGESTING + completed record, which the `completed`
                    # branch above resolves on the next reconciliation
                    # (record-then-activate is idempotent and always
                    # reachable).  The old order (activate, then complete)
                    # left ACTIVE + in_progress on a crash — a state the
                    # INGESTING-only scan skipped forever.
                    from datetime import datetime, timezone
                    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    recovered_count = (
                        last_ing.document_count or ds.document_count
                    )
                    if last_ing.capability_status in ("pending", "failed"):
                        metadata_set = self.repo.conditional_set_ingestion_metadata(
                            ds.dataset_id,
                            active_index=expected_target,
                            active_alias=alias,
                            document_count=recovered_count,
                            last_ingested_at=now,
                        )
                        if not metadata_set:
                            results.append({
                                "dataset_id": ds.dataset_id,
                                "action": "ambiguous",
                                "detail": (
                                    "alias targets staging, but verified active "
                                    "metadata could not be retained while "
                                    "INGESTING; no lifecycle state was advanced."
                                ),
                            })
                            continue
                    self.repo.complete_ingestion(
                        last_ing.ingestion_id, "completed",
                        "recovered by reconcile_stuck_ingestions: alias "
                        "already targets the staging index",
                        staging_index=expected_target,
                        document_count=recovered_count,
                    )
                    if last_ing.capability_status in ("pending", "failed"):
                        reason = (
                            last_ing.capability_error
                            if last_ing.capability_status == "failed"
                            else "recomputation has not completed"
                        )
                        results.append({
                            "dataset_id": ds.dataset_id,
                            "action": "pending",
                            "detail": (
                                f"crash recovery confirmed alias {alias!r} "
                                f"targets staging {expected_target!r}; ingestion "
                                "record is durably completed, but capability "
                                f"recomputation is {last_ing.capability_status}: "
                                f"{reason}. Dataset remains INGESTING; automatic "
                                "recovery will not bypass recomputation, so "
                                "operator intervention is required."
                            ),
                        })
                        continue
                    if last_ing.capability_status == "completed":
                        ok = self.repo.activate_after_capability_completion(
                            ds.dataset_id,
                            ingestion_id=last_ing.ingestion_id,
                            active_index=expected_target,
                            active_alias=alias,
                            document_count=recovered_count,
                            last_ingested_at=now,
                        )
                    else:
                        ok = self.repo.conditional_activate(
                            ds.dataset_id,
                            from_status=DatasetStatus.INGESTING,
                            active_index=expected_target,
                            active_alias=alias,
                            document_count=recovered_count,
                            last_ingested_at=now,
                        )
                    if ok:
                        results.append({
                            "dataset_id": ds.dataset_id,
                            "action": "recovered",
                            "detail": (
                                f"crash mid-attempt; alias {alias!r} already "
                                f"targets staging {expected_target!r}; "
                                f"record completed and dataset marked ACTIVE"
                            ),
                        })
                    else:
                        fresh = self.get_dataset(ds.dataset_id)
                        if (fresh.status == DatasetStatus.ACTIVE
                                and fresh.active_index == expected_target):
                            results.append({
                                "dataset_id": ds.dataset_id,
                                "action": "recovered",
                                "detail": (
                                    f"crash mid-attempt; alias {alias!r} "
                                    f"targets staging {expected_target!r}; "
                                    f"record completed and dataset already "
                                    f"ACTIVE (concurrent recovery reached the "
                                    f"same state)"
                                ),
                            })
                        else:
                            results.append({
                                "dataset_id": ds.dataset_id,
                                "action": "ambiguous",
                                "detail": (
                                    "alias targets the staging index; record "
                                    "completed, but dataset state changed "
                                    "concurrently; skipped to avoid "
                                    "overwriting newer state."
                                ),
                            })
                elif actual_target is not None and actual_target == previous:
                    # The switch never took effect (the resolver positively
                    # confirms the alias still serves the previous index).
                    # The attempt failed; resolve the status.
                    detail = self._resolve_failed_attempt(
                        ds, last_ing, previous, alias,
                        reason="crash mid-attempt; alias never moved to the "
                               "staging index",
                    )
                    results.append({
                        "dataset_id": ds.dataset_id,
                        "action": "recovered",
                        "detail": detail,
                    })
                else:
                    # Alias unresolvable (None — ES down or alias absent) or
                    # pointing somewhere unknown — never guess; the pinned
                    # 6.2.2 contract treats an unresolvable lookup as
                    # ambiguous, so no state change is ever driven by a
                    # failed lookup.  Operator must inspect; a supervised
                    # force-fail is available via the reconcile tool's
                    # force_fail_ids parameter.
                    results.append({
                        "dataset_id": ds.dataset_id,
                        "action": "ambiguous",
                        "detail": (
                            f"alias {alias!r} targets {actual_target!r}; "
                            f"expected staging {expected_target!r} or "
                            f"previous {previous!r}. Operator should "
                            f"inspect the alias manually."
                        ),
                    })
                continue

            # last_ing.status == "failed": the run closed the record as
            # failed but crashed before resolving the dataset status.
            if actual_target is not None and actual_target == previous:
                detail = self._resolve_failed_attempt(
                    ds, last_ing, previous, alias,
                    reason="failed attempt; dataset status never resolved",
                )
                results.append({
                    "dataset_id": ds.dataset_id,
                    "action": "recovered",
                    "detail": detail,
                })
            else:
                # Record says failed but the alias disagrees — never
                # auto-resolve a contradiction.
                results.append({
                    "dataset_id": ds.dataset_id,
                    "action": "ambiguous",
                    "detail": (
                        f"record says failed but alias {alias!r} targets "
                        f"{actual_target!r}; operator should inspect the "
                        f"alias manually."
                    ),
                })
        return results

    def _resolve_failed_attempt(
        self,
        ds: "Dataset",
        last_ing: "IngestionRecord",
        previous: Optional[str],
        alias: str,
        *,
        reason: str,
    ) -> str:
        """Complete an attempt known to have failed (alias ground truth
        confirms the switch never took effect).  Restores the previous
        ACTIVE state when one existed (B.5); otherwise transitions
        INGESTING -> FAILED.  Closes the record when it is still open.
        Never deletes any physical index (C.9)."""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if last_ing.status == "in_progress":
            self.repo.complete_ingestion(
                last_ing.ingestion_id, "failed", reason,
            )
        if previous:
            previous_alias = (
                last_ing.previous_alias
                if last_ing.previous_status
                else ds.active_alias
            )
            previous_count = (
                last_ing.previous_document_count
                if last_ing.previous_status
                else ds.document_count
            )
            ok = self.repo.conditional_activate(
                ds.dataset_id,
                from_status=DatasetStatus.INGESTING,
                active_index=previous,
                active_alias=previous_alias or alias,
                document_count=previous_count,
                last_ingested_at=ds.last_ingested_at or now,
            )
            if ok:
                return (
                    f"{reason}; alias still serves previous index "
                    f"{previous!r}; dataset restored to ACTIVE"
                )
        else:
            ok = self.repo.conditional_fail(
                ds.dataset_id,
                from_status=DatasetStatus.INGESTING,
                reason=reason,
            )
            if ok:
                return f"{reason}; dataset marked FAILED"
        fresh = self.get_dataset(ds.dataset_id)
        return (
            f"{reason}; dataset state changed concurrently to "
            f"{fresh.status!r}; no write performed"
        )

    def force_fail_stuck_ingestion(
        self,
        dataset_id: str,
        reason: str = "operator force-fail of a stuck ingestion",
    ) -> Tuple[bool, str]:
        """Supervised escape hatch for a stuck-INGESTING dataset whose
        alias is unresolvable (Phase 6.3, contract E).

        Automatic recovery deliberately never changes state when the
        alias lookup fails (the pinned 6.2.2 fail-safe contract), so a
        first-ingestion crash that happened before any alias existed can
        leave INGESTING + ambiguous forever — and INGESTING blocks both
        deletion and retry.  This method is the operator's explicit,
        human-supervised resolution: it conditionally transitions
        INGESTING -> FAILED and closes any open in_progress record as
        failed.  It never touches Elasticsearch or deletes any index.

        Idempotent: returns (False, reason) when the dataset is no longer
        INGESTING (already resolved — no write performed).
        """
        ds = self.get_dataset(dataset_id)
        if ds.status != DatasetStatus.INGESTING:
            return False, (
                f"dataset {dataset_id!r} is {ds.status!r}, not INGESTING; "
                "nothing to force-fail"
            )
        # Dataset transition and closing the latest in-progress attempt are
        # one SQLite transaction, so a crash cannot leave half-applied state.
        ok = self.repo.force_fail_ingestion(dataset_id, reason)
        if not ok:
            return False, (
                f"dataset {dataset_id!r} changed state concurrently; "
                "no write performed"
            )
        return True, f"dataset {dataset_id!r} force-failed from INGESTING"

    # -- capabilities ---------------------------------------------------

    def audit_capabilities(
        self,
        dataset_id: str,
        profile=None,
        mapping=None,
        signed_coverage=None,
        transaction_month_coverage: Optional[List[str]] = None,
    ) -> "CapabilityProfile":
        """Evaluate and persist the capability profile for a dataset.

        *mapping* (a :class:`ColumnMapping`) and *profile* (a
        :class:`FileProfile`) are required: capabilities are derived from
        the actual source-file structure, not from a bare column dict.
        The resulting :class:`CapabilityProfile` is stored on the record
        so MCP tools can read it without re-profiling the source file.

        *signed_coverage* (F-054): post-conversion ``signed_amount``
        value coverage per transaction type.  Pass it when converted
        documents are available.

        *transaction_month_coverage* (L3): a list of "YYYY-MM" strings
        for the months present in the transaction data.  Pass it when
        the month distribution is known (e.g. from the source-file
        profiler or a post-conversion scan); the monthly_report prompt
        uses this to warn about months with no data.  Omit when unknown.
        """
        from financial_mcp.schema.capability import compute_profile

        if profile is None or mapping is None:
            raise ValueError(
                "audit_capabilities requires a FileProfile and a ColumnMapping; "
                "profile the source file first"
            )
        dataset = self.get_dataset(dataset_id)
        cap_profile = compute_profile(
            dataset.dataset_id, profile, mapping,
            allow_subunit=dataset.allow_subunit,
            signed_coverage=signed_coverage,
            transaction_month_coverage=transaction_month_coverage,
        )
        self.repo.update_dataset(
            dataset_id, capability_profile=cap_profile,
        )
        return cap_profile

    def recompute_capabilities(
        self,
        dataset_id: str,
        signed_coverage: Optional[Dict[str, str]] = None,
        transaction_month_coverage: Optional[List[str]] = None,
        ingestion_id: Optional[str] = None,
    ) -> "CapabilityProfile":
        """Recompute and persist the capability profile for an ingested
        dataset using live post-conversion coverage (F-054 supported flow).

        Rebuilds a minimal :class:`FileProfile` from the stored
        ``column_mapping`` (the source structure has not changed since
        ingest) and passes *signed_coverage* — post-conversion
        ``signed_amount`` value coverage per transaction type — to
        :func:`~financial_mcp.schema.capability.compute_profile`, so the
        canonical capability reflects the actual indexed documents, not
        source-column presence.

        Phase 6.2.2: *transaction_month_coverage* — when supplied, is
        forwarded to :func:`compute_profile` and persisted into the new
        profile.  When ``None`` (producer not called, e.g. the MCP
        ``recompute_capabilities`` tool path without in-memory docs), the
        existing stored value is preserved so a plain recompute does not
        silently wipe a previously computed coverage.

        Args:
            dataset_id: The dataset to recompute.
            signed_coverage: Post-conversion coverage dict as produced by
                :func:`financial_mcp.schema.coverage.
                compute_post_conversion_coverage`, or a live-ES coverage
                measurement.  ``None`` falls back to source-mapping
                presence (legacy path).
            transaction_month_coverage: Sorted list of ``"YYYY-MM"``
                months with transaction data, computed by
                :func:`financial_mcp.schema.coverage.
                compute_transaction_month_coverage`.  ``None`` preserves
                the existing stored value.
            ingestion_id: CSV ingestion whose capability state must be
                completed atomically with the profile. Omit for legacy
                recomputations outside the ingestion lifecycle.

        Returns:
            The updated :class:`CapabilityProfile`.

            When *ingestion_id* is supplied for CSV ingestion, the profile
            and the ingestion's ``capability_status='completed'`` are written
            in one SQLite transaction before the caller activates the dataset.

        Raises:
            ValueError: if the dataset has no stored ``column_mapping``.
            LookupError: if the dataset does not exist.
        """
        from financial_mcp.datasets.models import CapabilityProfile
        dataset = self.get_dataset(dataset_id)
        mapping_dict = dataset.column_mapping or {}
        if not mapping_dict:
            raise ValueError(
                f"dataset {dataset_id!r} has no stored column_mapping; "
                "cannot recompute capabilities without re-ingesting"
            )
        from financial_mcp.schema.mapper import ColumnMapping
        from financial_mcp.schema.profiler import FileProfile
        from financial_mcp.schema.capability import compute_profile

        mapping = ColumnMapping.from_dict(mapping_dict)
        source_cols = list(mapping.source_to_canonical.keys())
        # F4 fix: reuse the source-column type hints captured at profiling
        # time so the decimal type-hint gate still fires on live recompute
        # paths (which never re-read the CSV).  Datasets persisted before
        # schema v3 have no hints and fall back to "unknown" (legacy
        # behaviour).
        hints = dataset.value_type_hints or {}
        synthetic_profile = FileProfile(
            delimiter=mapping_dict.get("delimiter", ","),
            encoding="utf-8-sig",
            header=source_cols,
            row_count=dataset.document_count,
            columns=[
                {
                    "name": src,
                    "distinct_count": 0,
                    "samples": [],
                    "value_type_hint": hints.get(src, "unknown"),
                    "all_values_blank": False,
                }
                for src in source_cols
            ],
        )
        # Phase 6.2.4 (Defect A): preserve BOTH the prior list AND the prior
        # computed-state when the caller supplies no new coverage (None).
        #
        # The state matters because ``None`` and ``[]`` mean different
        # things to compute_profile: ``None`` → UNKNOWN, ``[]`` →
        # CONFIRMED_EMPTY.  A legacy profile (coverage_computed=False, [])
        # must stay UNKNOWN on a plain recompute — it must NOT be promoted
        # to CONFIRMED_EMPTY just because the stored list happens to be [].
        prior = dataset.capability_profile
        if transaction_month_coverage is not None:
            _effective_month_coverage: Optional[List[str]] = transaction_month_coverage
        elif prior is not None and getattr(prior, "coverage_computed", False):
            _effective_month_coverage = list(prior.transaction_month_coverage)
        else:
            # No new coverage and no prior computed state → UNKNOWN.
            _effective_month_coverage = None

        cap_profile: CapabilityProfile = compute_profile(
            dataset.dataset_id,
            synthetic_profile,
            mapping,
            allow_subunit=dataset.allow_subunit,
            signed_coverage=signed_coverage,
            transaction_month_coverage=_effective_month_coverage,
        )
        dataset.capability_profile = cap_profile
        if ingestion_id is not None:
            self.repo.complete_capability_recomputation(
                dataset_id, ingestion_id, cap_profile,
            )
        else:
            self.repo.update_dataset(
                dataset_id, capability_profile=cap_profile,
            )
        return cap_profile

    def fail_capability_recomputation(
        self, ingestion_id: str, error_message: str
    ) -> bool:
        """Persist a failed CSV capability step for recovery diagnostics."""
        return self.repo.fail_capability_recomputation(
            ingestion_id, error_message,
        )
