"""High-level dataset management operations.

All business rules — lifecycle transitions, safe deletion, ingestion
status updates — live here.  The :class:`DatasetRepository` is the only
I/O dependency so the manager can be tested with a temp SQLite DB.
"""

import os
from typing import Any, Callable, Dict, List, Optional

from financial_mcp.datasets.lifecycle import assert_transition
from financial_mcp.datasets.models import Dataset, DatasetStatus, IngestionRecord
from financial_mcp.datasets.repository import DatasetRepository, _DEFAULT_DB_PATH
from financial_mcp.datasets.models import CapabilityProfile


class DatasetNotFound(LookupError):
    pass


class DatasetManager:
    def __init__(
        self,
        repo: Optional[DatasetRepository] = None,
        db_path: str = "",
    ) -> None:
        if repo is None:
            path = db_path or _DEFAULT_DB_PATH
            repo = DatasetRepository(path)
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
        )

    def list_datasets(self, include_deleted: bool = False) -> List[Dataset]:
        return self.repo.list_datasets(include_deleted=include_deleted)

    def get_dataset(self, dataset_id: str) -> Dataset:
        ds = self.repo.get_dataset(dataset_id)
        if ds is None:
            raise DatasetNotFound(f"dataset {dataset_id!r} not found")
        return ds

    def update_dataset(self, dataset: Dataset) -> Dataset:
        self.repo.update_dataset(dataset)
        return dataset

    # -- lifecycle ---------------------------------------------------------

    def _transition(self, ds: Dataset, target: str) -> Dataset:
        assert_transition(ds.status, target)
        ds.status = target
        self.repo.update_dataset(ds)
        return ds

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
        ds.status = DatasetStatus.ACTIVE
        ds.active_index = active_index
        ds.active_alias = active_alias
        ds.document_count = doc_count
        from datetime import datetime, timezone
        ds.last_ingested_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.repo.update_dataset(ds)
        return ds

    def mark_failed(self, dataset_id: str, reason: str = "") -> Dataset:
        ds = self.get_dataset(dataset_id)
        assert_transition(ds.status, DatasetStatus.FAILED)
        ds.status = DatasetStatus.FAILED
        ds.description = (ds.description + f"\n[failed: {reason}]" if reason else ds.description)
        self.repo.update_dataset(ds)
        return ds

    def ingest_start(self, dataset_id: str) -> Dataset:
        """Transition to INGESTING.  Call before starting the ES staging flow."""
        ds = self.get_dataset(dataset_id)
        assert_transition(ds.status, DatasetStatus.INGESTING)
        ds.status = DatasetStatus.INGESTING
        self.repo.update_dataset(ds)
        return ds

    # -- deletion ----------------------------------------------------------

    def delete_dataset(self, dataset_id: str) -> Dataset:
        """Mark a dataset as deleted.  Only ACTIVE/CREATED/FAILED/VALIDATED
        datasets may be deleted; an INGESTING dataset must not be deleted
        mid-flight.  Deletion is a two-step transition:
        current -> deleting -> deleted (SQLite row marked deleted + history purged).
        """
        ds = self.get_dataset(dataset_id)
        if ds.status == DatasetStatus.INGESTING:
            raise ValueError(
                f"cannot delete dataset {dataset_id!r} while ingestion is in progress"
            )
        assert_transition(ds.status, DatasetStatus.DELETING)
        ds.status = DatasetStatus.DELETING
        self.repo.update_dataset(ds)
        self.repo.delete_dataset(dataset_id)
        ds.status = DatasetStatus.DELETED
        return ds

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
        ds = self.get_dataset(dataset_id)
        assert_transition(ds.status, DatasetStatus.INGESTING)
        ds.status = DatasetStatus.INGESTING
        ds.source_filename = source_filename
        self.repo.update_dataset(ds)
        return self.repo.record_ingestion(
            dataset_id, source_filename, file_hash, staging_index,
            previous_index, document_count,
        )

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

    def reconcile_stuck_ingestions(
        self,
        resolve_alias_target: "Callable[[str], Optional[str]]",
    ) -> List[Dict[str, Any]]:
        """Detect and reconcile datasets stuck in INGESTING status.

        A dataset is *stuck* when its status is INGESTING but the last
        ingestion record is in a terminal state (completed or failed) —
        meaning the alias switch and bulk indexing finished but the
        SQLite status update never ran (e.g. the process crashed after
        the ES alias switch succeeded).

        This method is **safe to call at any time**, including on
        server startup.  It takes a *read-only* alias resolver callable
        (``alias -> active_index_or_None``) so the caller controls which
        ES backend is queried; the manager itself makes no ES connection.

        For each stuck dataset:
        1. The actual ES alias target is inspected via *resolve_alias_target*.
        2. If the alias target matches the last ingestion's staging index,
           the dataset is unambiguously in the new-index state →
           :meth:`mark_active` is called to complete the transition.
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
        """
        from financial_mcp.datasets.models import DatasetStatus
        from financial_mcp.es_client import dataset_alias

        results: List[Dict[str, Any]] = []
        for ds in self.repo.list_datasets():
            if ds.status != DatasetStatus.INGESTING:
                continue

            history = self.repo.ingestion_history(ds.dataset_id)
            last_ing = history[-1] if history else None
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

            # INGESTING with a terminal ingestion record: the alias switch
            # may have succeeded before the SQLite update failed.
            alias = dataset_alias(ds.dataset_id)
            actual_target = resolve_alias_target(alias)
            expected_target = last_ing.staging_index

            if actual_target == expected_target:
                # Unambiguous: alias already points to the new index.
                # Use conditional_activate to atomically guard the
                # INGESTING→ACTIVE transition against a concurrent write.
                from datetime import datetime, timezone
                now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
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
                    # The dataset was already moved out of INGESTING by
                    # another process before our update ran.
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
        return results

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
        dataset.capability_profile = cap_profile
        self.repo.update_dataset(dataset)
        return cap_profile

    def recompute_capabilities(
        self,
        dataset_id: str,
        signed_coverage: Optional[Dict[str, str]] = None,
        transaction_month_coverage: Optional[List[str]] = None,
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

        Returns:
            The updated :class:`CapabilityProfile`.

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
        self.repo.update_dataset(dataset)
        return cap_profile
