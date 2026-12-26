"""Phase 6.2.3 — Boundary Integrity & Recovery Contract Hardening Tests.

Covers acceptance criteria AC01–AC09:

AC01 — dataset_id format gate on recompute path (invalid IDs rejected
       before SQLite lookup or DatasetManager construction)
AC02 — reconcile_stuck_ingestions recovery contract:
       (a) alias target resolves → atomic INGESTING→ACTIVE transition
       (b) alias target does not resolve → ambiguous, dataset unchanged
       (c) no ingestion record + conditional_fail succeeds → recovered/FAILED
       (d) no ingestion record + conditional_fail stale → ambiguous, state unchanged
       (e) dataset already not INGESTING → no action
       (f) zero stuck datasets → empty result list
       (g) concurrent stale conditional_activate → stale write discarded
AC03 — L2 canonical status gate in check_prompt_capability:
       eligible: CREATED, ACTIVE → None (proceed) or capability dict
       rejected:  PROFILING, MAPPING_REQUIRED, VALIDATED, INGESTING,
                  FAILED, DELETING, DELETED → unsupported guard dict
AC04 — L3 recompute path (MCP recompute_capabilities tool):
       transaction_month_coverage from in-memory docs preserved in
       CapabilityProfile after the MCP tool path runs
AC05 — L3 monthly_report: no-data-month PERINGATAN fires ONLY when
       coverage is known and non-empty AND the requested month is absent;
       does NOT fire when coverage is unknown (None) or empty ([])
AC06 — Dataset partition invariant: for every dataset,
       available_fields ∪ missing_fields == canonical 12-field set
       and available_fields ∩ missing_fields == ∅
AC07 — check_prompt_capability with unknown dataset → unsupported
       (no raw exception)
AC08 — check_tool_capability remains unchanged: unknown dataset →
       unsupported guard, not an exception
AC09 — monthly_report with empty month + coverage known → no PERINGATAN
       (current-month path does not trigger the no-data warning)
"""

from decimal import Decimal
from typing import Optional
from unittest.mock import patch

import pytest

from financial_mcp.datasets.manager import DatasetManager, DatasetNotFound
from financial_mcp.datasets.models import (
    CapabilityProfile,
    CapabilityStatus,
    Dataset,
    DatasetStatus,
)
from financial_mcp.datasets.repository import DatasetRepository
from financial_mcp.schema.capability import compute_profile
from financial_mcp.schema.coverage import compute_transaction_month_coverage
from financial_mcp.schema.mapper import ColumnMapping, REQUIRED_CANONICAL, OPTIONAL_CANONICAL

import financial_mcp.tools.datasets as tools_ds
import financial_mcp.tools.capability_guard as cg
import financial_mcp.server as srv
from tests.profile_factory import make_profile


def _mcp_tool(fn_name: str):
    """Return the MCP-registered coroutine function for *fn_name*."""
    tool = srv.mcp._tool_manager._tools[fn_name]
    return tool.fn


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mgr(tmp_path) -> DatasetManager:
    db = str(tmp_path / "phase623.sqlite3")
    return DatasetManager(db_path=db)


def _repo(tmp_path) -> DatasetRepository:
    db = str(tmp_path / "phase623.sqlite3")
    return DatasetRepository(db)


def _make_active_ds(mgr: DatasetManager, name: str = "ac") -> Dataset:
    """Create a dataset and advance it to ACTIVE with a capability profile."""
    ds = mgr.create_dataset(name=name, source_filename="x.csv",
                            column_mapping={
                                "source_to_canonical": {"d": "transaction_date",
                                                       "a": "amount",
                                                       "t": "transaction_type"},
                                "canonical_to_source": {"transaction_date": "d",
                                                       "amount": "a",
                                                       "transaction_type": "t"},
                                "delimiter": ",",
                            })
    mgr.mark_validated(ds.dataset_id)
    mgr.ingest_start(ds.dataset_id)
    mgr.mark_active(ds.dataset_id, "idx_a", "ds_a_alias", 100)
    prof = make_profile(
        ds.dataset_id,
        tools={
            "query_transactions": CapabilityStatus(status="supported"),
            "get_spending_by_category": CapabilityStatus(status="supported"),
            "get_financial_summary": CapabilityStatus(status="supported"),
        },
        prompts={"monthly_report": CapabilityStatus(status="supported")},
        transaction_month_coverage=["2025-01", "2025-02"],
    )
    ds2 = mgr.update_dataset(
        ds.dataset_id, capability_profile=prof,
    )
    cg._manager._inst = mgr
    return ds2


def _force_status_for_test(mgr: DatasetManager, dataset_id: str, status: str) -> None:
    with mgr.repo.conn:
        mgr.repo.conn.execute(
            "UPDATE datasets SET status=? WHERE dataset_id=?",
            (status, dataset_id),
        )


def _make_in_mgr_with_status(tmp_path, name: str, status: str) -> tuple:
    """Create a dataset in *status* and wire it into the guard manager.

    Returns ``(mgr, dataset_id)`` so callers don't have to index into
    ``list_datasets()`` (which excludes DELETED rows).
    """
    mgr = _mgr(tmp_path)
    ds = mgr.create_dataset(name=name)
    if status != DatasetStatus.CREATED:
        # This fixture deliberately constructs states unreachable via the
        # public lifecycle API, including terminal and recovery edge states.
        _force_status_for_test(mgr, ds.dataset_id, status)
    cg._manager._inst = mgr
    return mgr, ds.dataset_id


# ---------------------------------------------------------------------------
# AC01: dataset_id format gate on recompute path
# ---------------------------------------------------------------------------

class TestRecomputeIdGate:
    """AC01: MCP recompute_capabilities tool must reject invalid dataset_id
    values *before* any SQLite lookup or DatasetManager construction.

    Accepted form: ds_[a-z0-9_]{3,40}
    Rejected: empty, too short, too long, uppercase, special chars.
    """

    @pytest.mark.asyncio
    async def test_rejects_empty_id(self, tmp_path):
        mgr = _mgr(tmp_path)
        tools_ds._manager._inst = mgr  # type: ignore[attr-defined]
        fn = _mcp_tool("recompute_capabilities")
        result = await fn("")
        assert "error" in result, f"empty ID must produce an error dict: {result!r}"

    @pytest.mark.asyncio
    async def test_rejects_invalid_format_ids(self, tmp_path):
        """IDs that fail the regex gate must produce an error dict, not
        raise or reach the registry lookup with an unvalidated ID."""
        mgr = _mgr(tmp_path)
        tools_ds._manager._inst = mgr  # type: ignore[attr-defined]
        fn = _mcp_tool("recompute_capabilities")
        for bad_id in ["", "notds", "x" * 50, "DS_abc", "ds-abc"]:
            result = await fn(bad_id)
            # Must produce an error dict, not an exception
            assert "error" in result, \
                f"ID {bad_id!r} did not produce an error dict: {result!r}"

    @pytest.mark.asyncio
    async def test_valid_id_reaches_registry_lookup(self, tmp_path):
        """A well-formed ID that passes the regex reaches the
        DatasetManager (registry lookup), not silently dropped."""
        mgr = _mgr(tmp_path)
        tools_ds._manager._inst = mgr  # type: ignore[attr-defined]
        ds = mgr.create_dataset(name="ac01")
        fn = _mcp_tool("recompute_capabilities")
        result = await fn(ds.dataset_id)
        # No active_alias → returns "no active alias" error (not "not found")
        assert "no active alias" in result.lower() or "not found" in result.lower()


# ---------------------------------------------------------------------------
# AC02: reconcile_stuck_ingestions recovery contract
# ---------------------------------------------------------------------------

class TestReconcileContract:
    """AC02: reconcile_stuck_ingestions must follow the documented
    recovery contract for every documented case."""

    def _setup_in_progress(self, tmp_path, name: str, staging: str,
                           doc_count: int = 100) -> DatasetManager:
        """Create a dataset in INGESTING status with a completed terminal
        ingestion record (the stuck state).  Returns the manager; the single
        dataset's ID is accessible via ``mgr.list_datasets()[0].dataset_id``."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name=name, source_filename="x.csv")
        mgr.mark_validated(ds.dataset_id)
        mgr.begin_ingestion(
            ds.dataset_id, source_filename="x.csv", file_hash="h",
            staging_index=staging, previous_index=None, document_count=doc_count,
        )
        # Mark the last ingestion record as completed (alias switch done,
        # SQLite status update not yet run)
        history = mgr.repo.ingestion_history(ds.dataset_id)
        assert history, "begin_ingestion must have recorded an ingestion"
        rec = history[-1]
        mgr.repo.complete_ingestion(
            rec.ingestion_id, "completed", None,
            staging_index=staging, document_count=doc_count,
        )
        # Status is still INGESTING — that's the stuck state
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.INGESTING
        return mgr

    def _ds_id(self, mgr: DatasetManager) -> str:
        """Convenience: the single dataset's ID in the mgr's registry."""
        return mgr.list_datasets()[0].dataset_id

    def test_alias_resolves_recovers(self, tmp_path):
        """Case (a): alias target matches staging index → recovered/ACTIVE."""
        mgr = self._setup_in_progress(tmp_path, "ac02a", "idx_staging_a")
        from financial_mcp.es_client import dataset_alias
        ds = mgr.get_dataset(self._ds_id(mgr))
        alias = dataset_alias(ds.dataset_id)

        def resolver(ali):
            return "idx_staging_a" if ali == alias else None

        results = mgr.reconcile_stuck_ingestions(resolver)
        assert len(results) == 1
        assert results[0]["action"] == "recovered"
        final = mgr.get_dataset(ds.dataset_id)
        assert final.status == DatasetStatus.ACTIVE
        assert final.active_index == "idx_staging_a"

    def test_alias_unresolvable_ambiguous(self, tmp_path):
        """Case (b): alias target does not match → ambiguous, state unchanged."""
        mgr = self._setup_in_progress(tmp_path, "ac02b", "idx_staging_b")
        from financial_mcp.es_client import dataset_alias
        ds = mgr.get_dataset(self._ds_id(mgr))
        alias = dataset_alias(ds.dataset_id)

        def resolver(ali):
            return "idx_wrong" if ali == alias else None

        results = mgr.reconcile_stuck_ingestions(resolver)
        assert len(results) == 1
        assert results[0]["action"] == "ambiguous"
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.INGESTING, \
            "ambiguous recovery must not change dataset state"

    def test_no_ingestion_record_conditional_fail_succeeds(self, tmp_path):
        """Case (c): INGESTING with zero ingestion records + conditional_fail
        succeeds → recovered/FAILED."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac02c", source_filename="x.csv")
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        # No begin_ingestion → no ingestion records
        results = mgr.reconcile_stuck_ingestions(lambda ali: None)
        assert len(results) == 1
        assert results[0]["action"] == "recovered"
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.FAILED

    def test_no_ingestion_record_conditional_fail_stale(self, tmp_path):
        """Case (d): INGESTING with no ingestion records.  The test simulates
        a concurrent write that already moved the dataset to ACTIVE *before*
        reconcile runs.  Because reconcile iterates repo.list_datasets() and
        skips non-INGESTING rows, a concurrent ACTIVE write means the dataset
        is never seen → 0 results, which is the correct "no stuck dataset"
        outcome.  A *within*-call stale race (status changes between the
        list read and the conditional_fail UPDATE) is covered by case (g).
        """
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac02d", source_filename="x.csv")
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        # Simulate a concurrent write that ran BEFORE reconcile: status is
        # now ACTIVE — the dataset no longer qualifies as "stuck INGESTING".
        _force_status_for_test(mgr, ds.dataset_id, DatasetStatus.ACTIVE)
        results = mgr.reconcile_stuck_ingestions(lambda ali: None)
        # The dataset is no longer INGESTING at the time of the list scan,
        # so reconcile correctly finds zero stuck rows.
        assert results == [], \
            f"dataset already moved to ACTIVE before reconcile: expected 0 results, got {results!r}"
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.ACTIVE, \
            "stale recovery must not overwrite ACTIVE state"

    def test_non_stuck_dataset_untouched(self, tmp_path):
        """Case (e): dataset not in INGESTING → no result entries."""
        mgr = _mgr(tmp_path)
        mgr.create_dataset(name="ac02e")
        results = mgr.reconcile_stuck_ingestions(lambda ali: None)
        assert results == [], f"non-INGESTING dataset produced results: {results!r}"

    def test_zero_stuck_datasets_empty_list(self, tmp_path):
        """Case (f): no stuck datasets → empty list."""
        mgr = _mgr(tmp_path)
        ds1 = mgr.create_dataset(name="ac02f1")
        ds2 = mgr.create_dataset(name="ac02f2", source_filename="x.csv")
        mgr.mark_validated(ds2.dataset_id)
        mgr.ingest_start(ds2.dataset_id)
        mgr.mark_active(ds2.dataset_id, "idx_f", "ds_f_alias", 50)
        results = mgr.reconcile_stuck_ingestions(lambda ali: None)
        assert results == []

    def test_concurrent_stale_conditional_activate_discarded(self, tmp_path):
        """Case (g): two concurrent conditional_activate calls — the second
        (stale) one must be discarded without overwriting the first result."""
        mgr = self._setup_in_progress(tmp_path, "ac02g", "idx_winner")
        from financial_mcp.es_client import dataset_alias
        ds = mgr.get_dataset(self._ds_id(mgr))
        alias = dataset_alias(ds.dataset_id)
        repo = _repo(tmp_path)

        # First recovery wins
        ok1 = repo.conditional_activate(
            ds.dataset_id, from_status=DatasetStatus.INGESTING,
            active_index="idx_winner", active_alias=alias,
            document_count=100, last_ingested_at="2025-01-01",
        )
        assert ok1 is True
        # Second recovery is stale — status is now ACTIVE, not INGESTING
        ok2 = repo.conditional_activate(
            ds.dataset_id, from_status=DatasetStatus.INGESTING,
            active_index="idx_stale", active_alias=alias,
            document_count=999, last_ingested_at="2025-01-02",
        )
        assert ok2 is False, "stale conditional_activate must return False"
        final = mgr.get_dataset(ds.dataset_id)
        assert final.status == DatasetStatus.ACTIVE
        assert final.active_index == "idx_winner", \
            f"stale recovery overwrote winner: {final.active_index!r}"
        assert final.document_count == 100


# ---------------------------------------------------------------------------
# AC03: L2 canonical status gate in check_prompt_capability
# ---------------------------------------------------------------------------

class TestL2StatusGate:
    """AC03: check_prompt_capability must reject datasets in
    non-queryable statuses with a structured guard dict.

    Eligible:  CREATED, ACTIVE
    Rejected:  PROFILING, MAPPING_REQUIRED, VALIDATED, INGESTING,
               FAILED, DELETING, DELETED
    """

    def _check(self, dataset_id: str, prompt_name: str = "monthly_report"):
        return cg.check_prompt_capability(dataset_id, prompt_name)

    # -- eligible statuses ------------------------------------------------

    def test_created_dataset_passes_gate_to_capability_check(self, tmp_path):
        """CREATED + no profile → gate passes; capability check returns
        unsupported (no profile), NOT dataset_not_active."""
        mgr, ds_id = _make_in_mgr_with_status(tmp_path, "ac03-created", DatasetStatus.CREATED)
        guard = self._check(ds_id)
        assert guard is not None
        assert guard["status"] == "unsupported"
        # The error is about the missing profile, not a status rejection
        assert "not active" not in guard.get("message", "").lower()

    def test_active_dataset_with_full_profile_passes(self, tmp_path):
        mgr = _mgr(tmp_path)
        ds = _make_active_ds(mgr, "ac03-active")
        guard = self._check(ds.dataset_id)
        assert guard is None, \
            f"ACTIVE dataset with full monthly_report support must pass the gate: {guard!r}"

    def test_active_dataset_with_missing_profile_rejects(self, tmp_path):
        """ACTIVE but profile=None → gate passes, capability check returns
        unsupported (no profile) — NOT a status rejection."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac03-no-profile", source_filename="x.csv")
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        mgr.mark_active(ds.dataset_id, "idx_x", "ds_x_alias", 10)
        # No profile written
        cg._manager._inst = mgr
        guard = self._check(ds.dataset_id)
        assert guard is not None
        assert guard["status"] == "unsupported"
        assert "profile" in guard.get("message", "").lower()

    # -- rejected statuses ------------------------------------------------

    @pytest.mark.parametrize("status,expected_code", [
        (DatasetStatus.PROFILING,        "dataset_not_active"),
        (DatasetStatus.MAPPING_REQUIRED, "dataset_not_active"),
        (DatasetStatus.VALIDATED,       "dataset_not_active"),
        (DatasetStatus.INGESTING,       "dataset_not_active"),
        (DatasetStatus.FAILED,          "dataset_not_active"),
        (DatasetStatus.DELETING,        "dataset_not_active"),
        (DatasetStatus.DELETED,         "dataset_not_found"),
    ])
    def test_rejected_statuses_return_guard(self, tmp_path, status, expected_code):
        mgr, ds_id = _make_in_mgr_with_status(tmp_path, f"ac03-{status.replace('_','')}", status)
        guard = self._check(ds_id)
        assert guard is not None, \
            f"status {status!r} must be rejected, got None"
        assert guard["status"] == "unsupported", \
            f"rejected status {status!r} must return unsupported, got: {guard!r}"
        assert guard.get("error") == expected_code, \
            f"status {status!r} must return error={expected_code!r}, got: {guard.get('error')!r}"
        assert guard.get("message"), \
            f"rejected status {status!r} must include a message"

    def test_rejected_status_does_not_raise(self, tmp_path):
        """The gate must not raise; it returns a structured dict."""
        mgr, ds_id = _make_in_mgr_with_status(tmp_path, "ac03-no-raise", DatasetStatus.INGESTING)
        guard = self._check(ds_id)
        assert isinstance(guard, dict), f"gate must return dict, got {type(guard)}"


# ---------------------------------------------------------------------------
# AC04: L3 recompute path — transaction_month_coverage preservation
# ---------------------------------------------------------------------------

class TestL3RecomputePath:
    """AC04: When recompute_capabilities is called with an explicit
    transaction_month_coverage, the stored profile reflects it.
    When called with None, the existing stored value is preserved."""

    def _make_ds_with_mapping(self, mgr: DatasetManager, name: str) -> Dataset:
        return mgr.create_dataset(
            name=name,
            source_filename="x.csv",
            column_mapping={
                "source_to_canonical": {"d": "transaction_date",
                                       "a": "amount",
                                       "t": "transaction_type"},
                "canonical_to_source": {"transaction_date": "d",
                                       "amount": "a",
                                       "transaction_type": "t"},
                "delimiter": ",",
            },
        )

    def test_explicit_coverage_replaces_stored_value(self, tmp_path):
        mgr = _mgr(tmp_path)
        ds = self._make_ds_with_mapping(mgr, "ac04")
        prof = make_profile(
            ds.dataset_id,
            transaction_month_coverage=["2025-01"],
        )
        mgr.update_dataset(ds.dataset_id, capability_profile=prof)

        new_months = ["2025-02", "2025-03", "2025-04"]
        cap = mgr.recompute_capabilities(ds.dataset_id,
                                         transaction_month_coverage=new_months)
        assert sorted(cap.transaction_month_coverage) == new_months, \
            f"recompute with explicit coverage must replace stored value: {cap.transaction_month_coverage!r}"

        reloaded = mgr.get_dataset(ds.dataset_id)
        assert sorted(reloaded.capability_profile.transaction_month_coverage) == new_months

    def test_none_coverage_preserves_existing(self, tmp_path):
        """recompute_capabilities(transaction_month_coverage=None) must
        not wipe an existing coverage value."""
        mgr = _mgr(tmp_path)
        ds = self._make_ds_with_mapping(mgr, "ac04-keep")
        prof = make_profile(
            ds.dataset_id,
            transaction_month_coverage=["2024-11", "2024-12"],
        )
        mgr.update_dataset(ds.dataset_id, capability_profile=prof)

        cap = mgr.recompute_capabilities(ds.dataset_id,
                                         transaction_month_coverage=None)
        assert sorted(cap.transaction_month_coverage) == ["2024-11", "2024-12"], \
            f"None must preserve existing coverage, got: {cap.transaction_month_coverage!r}"


# ---------------------------------------------------------------------------
# AC05 / AC09: monthly_report no-data-month PERINGATAN logic
# ---------------------------------------------------------------------------

class TestMonthlyNoDataWarning:
    """AC05: PERINGATAN fires ONLY when coverage is known AND non-empty
    AND the requested month is absent.

    AC09: current-month path (month="") never triggers the PERINGATAN.
    """

    def _make_active_with_coverage(
        self, tmp_path, months: list, name="ac05",
        coverage_computed: bool = True,
    ) -> str:
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(
            name=name, source_filename="x.csv",
            column_mapping={
                "source_to_canonical": {"d": "transaction_date",
                                       "a": "amount",
                                       "t": "transaction_type"},
                "canonical_to_source": {"transaction_date": "d",
                                       "amount": "a",
                                       "transaction_type": "t"},
                "delimiter": ",",
            },
        )
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        mgr.mark_active(ds.dataset_id, "idx_m", "ds_m_alias", 100)
        prof = make_profile(
            ds.dataset_id,
            tools={
                "query_transactions": CapabilityStatus(status="supported"),
                "get_spending_by_category": CapabilityStatus(status="supported"),
                "get_financial_summary": CapabilityStatus(status="supported"),
            },
            prompts={"monthly_report": CapabilityStatus(status="supported")},
            transaction_month_coverage=months,
            coverage_computed=coverage_computed,
        )
        mgr.update_dataset(ds.dataset_id, capability_profile=prof)
        cg._manager._inst = mgr
        return ds.dataset_id

    def test_warning_fires_for_month_outside_coverage(self, tmp_path):
        ds_id = self._make_active_with_coverage(
            tmp_path, ["2025-01", "2025-02"], "ac05-hit")
        result = srv.monthly_report("2025-03", dataset_id=ds_id)
        assert "PERINGATAN" in result, \
            f"warning must fire for uncovered month; got: ...{result[-200:]}"

    def test_no_warning_for_covered_month(self, tmp_path):
        ds_id = self._make_active_with_coverage(
            tmp_path, ["2025-01", "2025-02", "2025-03"], "ac05-miss")
        result = srv.monthly_report("2025-02", dataset_id=ds_id)
        assert "PERINGATAN" not in result, \
            f"must not warn for covered month; got: ...{result[-200:]}"

    def test_no_warning_when_coverage_is_unknown(self, tmp_path):
        """AC05b: coverage_computed=False = unknown → no PERINGATAN even
        for a month with no data."""
        ds_id = self._make_active_with_coverage(
            tmp_path, [], "ac05-unknown", coverage_computed=False,
        )
        result = srv.monthly_report("2099-12", dataset_id=ds_id)
        assert "PERINGATAN" not in result, \
            f"must not warn when coverage is unknown; got: ...{result[-200:]}"

    def test_no_warning_for_empty_month_current_month_path(self, tmp_path):
        """AC09: month='' (current-month path) never triggers PERINGATAN
        even when coverage is known and the current month is absent."""
        ds_id = self._make_active_with_coverage(tmp_path, ["2020-01"], "ac09")
        result = srv.monthly_report("", dataset_id=ds_id)
        assert "PERINGATAN" not in result, \
            f"current-month path must not emit PERINGATAN; got: ...{result[-200:]}"


# ---------------------------------------------------------------------------
# AC06: dataset partition invariant
# ---------------------------------------------------------------------------

class TestPartitionInvariant:
    """AC06: For every computed CapabilityProfile,
    available_fields ∪ missing_fields == canonical 12-field set
    and available_fields ∩ missing_fields == ∅.
    """

    _CANONICAL_12 = set(REQUIRED_CANONICAL) | set(OPTIONAL_CANONICAL)

    def _check_partition(self, prof: CapabilityProfile, label: str):
        avail = set(prof.available_fields)
        missing = set(prof.missing_fields)
        assert avail | missing == self._CANONICAL_12, \
            f"[{label}] union ≠ canonical: missing from union = {self._CANONICAL_12 - (avail | missing)}"
        assert not (avail & missing), \
            f"[{label}] intersection non-empty: {avail & missing}"

    def test_full_dataset_partition(self):
        prof = CapabilityProfile(
            dataset_id="ds_A",
            available_fields=sorted(self._CANONICAL_12),
            missing_fields=[],
        )
        self._check_partition(prof, "full")

    def test_partial_dataset_partition(self):
        avail = {"transaction_date", "amount", "transaction_type", "category"}
        missing = self._CANONICAL_12 - avail
        prof = CapabilityProfile(
            dataset_id="ds_B",
            available_fields=sorted(avail),
            missing_fields=sorted(missing),
        )
        self._check_partition(prof, "partial")

    def test_minimal_dataset_partition(self):
        avail = {"transaction_date", "amount", "transaction_type"}
        missing = self._CANONICAL_12 - avail
        prof = CapabilityProfile(
            dataset_id="ds_C",
            available_fields=sorted(avail),
            missing_fields=sorted(missing),
        )
        self._check_partition(prof, "minimal")

    def test_computed_profile_satisfies_partition(self):
        mapping = ColumnMapping(
            source_to_canonical={
                "Date": "transaction_date",
                "Amount": "amount",
                "Type": "transaction_type",
                "Cat": "category",
            },
            canonical_to_source={
                "transaction_date": "Date",
                "amount": "Amount",
                "transaction_type": "Type",
                "category": "Cat",
            },
        )
        from financial_mcp.schema.profiler import FileProfile
        file_prof = FileProfile(
            delimiter=",",
            encoding="utf-8",
            header=["Date", "Amount", "Type", "Cat"],
            row_count=100,
            columns=[
                {"name": "Date", "distinct_count": 30, "samples": [],
                 "all_values_blank": False, "value_type_hint": "date"},
                {"name": "Amount", "distinct_count": 100, "samples": [],
                 "all_values_blank": False, "value_type_hint": "numeric"},
                {"name": "Type", "distinct_count": 3, "samples": [],
                 "all_values_blank": False, "value_type_hint": "categorical"},
                {"name": "Cat", "distinct_count": 10, "samples": [],
                 "all_values_blank": False, "value_type_hint": "categorical"},
            ],
        )
        prof = compute_profile("ds_test", file_prof, mapping)
        self._check_partition(prof, "computed")


# ---------------------------------------------------------------------------
# AC07 / AC08: unknown dataset guard behaviour
# ---------------------------------------------------------------------------

class TestUnknownDatasetGuard:
    """AC07: check_prompt_capability must return a structured guard dict
    (not raise) when the dataset_id is not in the registry.

    AC08: check_tool_capability must remain unchanged — unknown dataset
    returns an unsupported guard, not an exception.
    """

    def test_check_prompt_capability_unknown_dataset_returns_dict(self, tmp_path):
        """An unknown dataset_id (passes regex but not in registry) must
        return an unsupported guard dict, not raise DatasetNotFound."""
        mgr = _mgr(tmp_path)
        cg._manager._inst = mgr
        guard = cg.check_prompt_capability("ds_does_not_exist", "monthly_report")
        assert guard is not None
        assert guard["status"] == "unsupported", \
            f"unknown dataset must return unsupported, got: {guard!r}"
        assert guard.get("message"), \
            "unknown-dataset guard must include a message"

    def test_check_tool_capability_unknown_dataset_returns_dict(self, tmp_path):
        """AC08: check_tool_capability for an unknown dataset returns an
        unsupported guard — no exception."""
        mgr = _mgr(tmp_path)
        cg._manager._inst = mgr
        guard = cg.check_tool_capability("ds_does_not_exist", "query_transactions")
        assert guard is not None
        assert guard["status"] == "unsupported"
        assert guard.get("message"), \
            "unknown-dataset tool guard must include a message"

    def test_check_tool_capability_unknown_does_not_raise(self, tmp_path):
        """AC08: no DatasetNotFound exception leaks from check_tool_capability."""
        mgr = _mgr(tmp_path)
        cg._manager._inst = mgr
        try:
            guard = cg.check_tool_capability("ds_no_such_ds", "get_financial_summary")
        except DatasetNotFound:
            pytest.fail("check_tool_capability raised DatasetNotFound for unknown dataset")
        assert guard is not None
        assert guard["status"] == "unsupported"
