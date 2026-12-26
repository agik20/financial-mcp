"""Phase 6.2.2 — Critical Capability & Recovery Remediation Tests.

Covers acceptance criteria AC05–AC11 and AC13–AC14:

AC05 — compute_transaction_month_coverage (producer from canonical docs)
AC06 — unknown vs confirmed-empty coverage distinction
AC07 — coverage survives persistence, reload, and recomputation
AC08 — monthly warning fires only when coverage is known and month is absent
AC09 — conditional_activate/conditional_fail stale-state outcomes
AC10 — repeated / competing recovery attempts (sequential simulation)
AC11 — reconcile_stuck_ingestions operational limitation is documented
AC13 — canonical field single source of truth
AC14 — dataset A/B/C partition completeness
"""
from tests.dataset_fixture import persist_dataset_fixture

import json
import os
import tempfile
from decimal import Decimal
from typing import Dict, List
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
from financial_mcp.schema.profiler import FileProfile
from tests.profile_factory import make_profile


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mgr(tmp_path) -> DatasetManager:
    db = str(tmp_path / "phase622.sqlite3")
    return DatasetManager(db_path=db)


def _valid_doc(
    type: str = "Income",
    date: str = "2025-01-15",
    amount: int = 100000,
    signed: int = 100000,
    **overrides,
) -> dict:
    doc = {
        "transaction_id": "tx-1",
        "transaction_date": date,
        "category": "Food",
        "type": type,
        "parent_category": "Living",
        "source_account": "BNI",
        "destination_account": None,
        "amount": amount,
        "signed_amount": signed,
        "currency": "IDR",
        "description": "test",
        "pay_cycle": None,
    }
    doc.update(overrides)
    return doc


# ---------------------------------------------------------------------------
# AC05: compute_transaction_month_coverage — producer from canonical docs
# ---------------------------------------------------------------------------

class TestTransactionMonthCoverageProducer:
    """AC05: The in-memory producer is the authoritative source.

    It takes the canonical converted documents (the same list that is
    validated and bulk-indexed), extracts distinct YYYY-MM months from
    transaction_date, deduplicates, and sorts them deterministically.
    """

    def test_reprsentative_dates(self):
        """A mix of valid dates spanning multiple months → sorted list."""
        docs = [
            _valid_doc(date="2025-03-15", transaction_id="a"),
            _valid_doc(date="2025-01-01", transaction_id="b"),
            _valid_doc(date="2025-02-28", transaction_id="c"),
            _valid_doc(date="2025-01-20", transaction_id="d"),  # same month as b
        ]
        result = compute_transaction_month_coverage(docs)
        assert result == ["2025-01", "2025-02", "2025-03"]

    def test_duplicate_months_deduplicated(self):
        docs = [
            _valid_doc(date="2025-01-01", transaction_id="a"),
            _valid_doc(date="2025-01-15", transaction_id="b"),
            _valid_doc(date="2025-01-31", transaction_id="c"),
        ]
        result = compute_transaction_month_coverage(docs)
        assert result == ["2025-01"]

    def test_deterministic_ordering(self):
        """Output must always be sorted regardless of input order."""
        docs1 = [
            _valid_doc(date="2025-12-01", transaction_id="a"),
            _valid_doc(date="2025-01-01", transaction_id="b"),
            _valid_doc(date="2025-06-15", transaction_id="c"),
        ]
        docs2 = [
            _valid_doc(date="2025-06-15", transaction_id="c"),
            _valid_doc(date="2025-01-01", transaction_id="b"),
            _valid_doc(date="2025-12-01", transaction_id="a"),
        ]
        assert compute_transaction_month_coverage(docs1) == \
               compute_transaction_month_coverage(docs2)

    def test_malformed_dates_skipped(self):
        """Invalid dates do not crash the producer; they are simply skipped."""
        docs = [
            _valid_doc(date="2025-01-01", transaction_id="a"),
            # Malformed — skipped by the regex in compute_transaction_month_coverage
            _valid_doc(date="not-a-date", transaction_id="b"),
            _valid_doc(date="2025-01-15", transaction_id="c"),
            _valid_doc(date="garbage", transaction_id="d"),
        ]
        result = compute_transaction_month_coverage(docs)
        assert result == ["2025-01"]

    def test_empty_docs_returns_empty_list(self):
        """Zero rows → empty list (legitimately empty dataset)."""
        result = compute_transaction_month_coverage([])
        assert result == []

    def test_all_malformed_returns_empty_list(self):
        """All dates invalid → empty list (producer ran, no valid months).
        The producer validates month is 01-12, so "2025-13-99" is
        skipped (month 13 is out of range)."""
        docs = [
            _valid_doc(date="bad", transaction_id="a"),
            _valid_doc(date="2025-13-99", transaction_id="b"),  # month 13 out of range
        ]
        result = compute_transaction_month_coverage(docs)
        assert result == [], \
            f"expected empty list for all-malformed dates, got {result}"


# ---------------------------------------------------------------------------
# AC06: unknown vs confirmed-empty coverage distinction
# ---------------------------------------------------------------------------

class TestCoverageUnknownVsEmpty:
    """AC06: The three states must be distinguished:

    - None   → coverage was never computed (legacy profile, producer not called)
    - []     → producer ran and found no valid dates (legitimately empty)
    - ["…"]  → producer ran and found these confirmed months

    _coverage_available returns True ONLY for the third case.
    """

    def test_none_coverage_is_not_available(self, tmp_path):
        """UNKNOWN state: coverage_computed=False → _coverage_months
        returns None even though the stored list is empty.

        Phase 6.2.4 (Defect A): the state is carried by the explicit
        ``coverage_computed`` flag, NOT by list emptiness.  A legacy
        profile (flag False) is UNKNOWN."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac06-none")
        prof = make_profile(
            ds.dataset_id,
            transaction_month_coverage=[],
            coverage_computed=False,  # UNKNOWN — producer never ran
        )
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)

        mgr2 = _mgr(tmp_path)
        loaded = mgr2.get_dataset(ds.dataset_id)
        import financial_mcp.server as srv
        import financial_mcp.tools.capability_guard as cg
        cg._manager._inst = mgr2
        result = srv._coverage_months(ds.dataset_id)
        assert result is None, f"expected None for unknown coverage, got {result!r}"

    def test_confirmed_empty_coverage_is_set_but_not_available(self, tmp_path):
        """CONFIRMED_EMPTY state: coverage_computed=True + [] → set(),
        but ``_coverage_available`` is still False (no confirmed month)."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac06-confirmed-empty")
        prof = make_profile(
            ds.dataset_id,
            transaction_month_coverage=[],
            coverage_computed=True,  # producer ran, found no valid dates
        )
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)

        mgr2 = _mgr(tmp_path)
        import financial_mcp.server as srv
        import financial_mcp.tools.capability_guard as cg
        cg._manager._inst = mgr2
        result = srv._coverage_months(ds.dataset_id)
        assert result == set(), f"expected empty set, got {result!r}"

    def test_known_months_are_available(self, tmp_path):
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac06-known")
        prof = make_profile(
            ds.dataset_id,
            transaction_month_coverage=["2025-01", "2025-02", "2025-03"],
        )
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)

        mgr2 = _mgr(tmp_path)
        import financial_mcp.server as srv
        import financial_mcp.tools.capability_guard as cg
        cg._manager._inst = mgr2
        months = srv._coverage_months(ds.dataset_id)
        assert months == {"2025-01", "2025-02", "2025-03"}

    def test_unknown_does_not_prove_no_data(self, tmp_path):
        """No coverage stored (None) → no PERINGATAN warning even for a
        month that has no data — we can't distinguish 'no data' from
        'unknown' without a computed coverage set."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac06-unknown")
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        mgr.mark_active(ds.dataset_id, "idx_x", "ds_x_alias", 100)
        # No coverage in the profile
        prof = make_profile(
            ds.dataset_id,
            tools={
                "query_transactions": CapabilityStatus(status="supported"),
                "get_spending_by_category": CapabilityStatus(status="supported"),
                "get_financial_summary": CapabilityStatus(status="supported"),
            },
            prompts={"monthly_report": CapabilityStatus(status="supported")},
            transaction_month_coverage=[],  # unknown — no producer ran
            coverage_computed=False,
        )
        ds2 = mgr.get_dataset(ds.dataset_id)
        ds2.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds2)

        import financial_mcp.server as srv
        import financial_mcp.tools.capability_guard as cg
        cg._manager._inst = mgr

        result = srv.monthly_report("2099-12", dataset_id=ds.dataset_id)
        # No PERINGATAN — coverage is unknown, not confirmed empty
        assert "PERINGATAN" not in result, \
            f"must not warn when coverage is unknown, got: ...{result[-200:]}"


# ---------------------------------------------------------------------------
# AC07: coverage survives persistence, reload, and recomputation
# ---------------------------------------------------------------------------

class TestCoveragePersistenceRoundTrip:
    """AC07: The full persistence chain must preserve transaction_month_coverage.

    SQLite write → reload → recompute_capabilities (with None producer)
    must not erase an existing coverage value.
    """

    def test_persistence_round_trip(self, tmp_path):
        """Write a profile with coverage → SQLite → reload → coverage intact."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac07-roundtrip")
        months = ["2025-01", "2025-02"]
        prof = make_profile(
            ds.dataset_id,
            transaction_month_coverage=months,
        )
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)

        # Simulate a new process (new manager instance, same DB)
        mgr2 = _mgr(tmp_path)
        loaded = mgr2.get_dataset(ds.dataset_id)
        assert loaded.capability_profile is not None
        assert sorted(loaded.capability_profile.transaction_month_coverage) == months, \
            f"round-trip failed: {sorted(loaded.capability_profile.transaction_month_coverage)}"

    def test_recompute_with_none_preserves_existing_coverage(self, tmp_path):
        """recompute_capabilities(transaction_month_coverage=None) must NOT
        reset an already-persisted coverage list.
        The actual signature: recompute_capabilities(dataset_id,
        signed_coverage=None, transaction_month_coverage=None) — no
        FileProfile/ColumnMapping params; it rebuilds them internally."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac07-recompute",
                                column_mapping={
                                    "source_to_canonical": {"d": "transaction_date",
                                                           "a": "amount",
                                                           "t": "transaction_type"},
                                    "canonical_to_source": {"transaction_date": "d",
                                                           "amount": "a",
                                                           "transaction_type": "t"},
                                    "delimiter": ",",
                                })
        # Persist a known coverage
        prof = make_profile(
            ds.dataset_id,
            transaction_month_coverage=["2025-06", "2025-07"],
        )
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)

        # Now recompute WITHOUT passing transaction_month_coverage (None → preserve)
        cap = mgr.recompute_capabilities(
            ds.dataset_id,
            transaction_month_coverage=None,  # explicit None → preserve existing
        )
        # Coverage must survive
        assert sorted(cap.transaction_month_coverage) == ["2025-06", "2025-07"], \
            f"recompute erased coverage: {cap.transaction_month_coverage}"

    def test_recompute_with_new_coverage_replaces(self, tmp_path):
        """When a real producer value is passed, it replaces the stored value."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac07-replace",
                                column_mapping={
                                    "source_to_canonical": {"d": "transaction_date",
                                                           "a": "amount",
                                                           "t": "transaction_type"},
                                    "canonical_to_source": {"transaction_date": "d",
                                                           "amount": "a",
                                                           "transaction_type": "t"},
                                    "delimiter": ",",
                                })
        prof = make_profile(
            ds.dataset_id,
            transaction_month_coverage=["2025-01"],
        )
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)

        new_months = ["2025-03", "2025-04", "2025-05"]
        cap = mgr.recompute_capabilities(
            ds.dataset_id,
            transaction_month_coverage=new_months,
        )
        assert sorted(cap.transaction_month_coverage) == new_months

    def test_json_serialization_round_trip(self):
        """CapabilityProfile with transaction_month_coverage must survive
        a JSON serialize → deserialize cycle (the repository path)."""
        prof = make_profile(
            "ds_test",
            transaction_month_coverage=["2025-01", "2025-02", "2025-03"],
        )
        dumped = json.dumps(prof.model_dump())
        restored = CapabilityProfile.model_validate(json.loads(dumped))
        assert sorted(restored.transaction_month_coverage) == \
               ["2025-01", "2025-02", "2025-03"]

    def test_legacy_profile_without_coverage_field(self):
        """A profile serialized before the field was added deserializes
        with an empty list — not None, not a crash."""
        raw = json.dumps(make_profile(
            "ds_legacy",
            tools={},
            prompts={},
        ).model_dump())
        # Remove the new field to simulate a legacy payload
        d = json.loads(raw)
        d.pop("transaction_month_coverage", None)
        restored = CapabilityProfile.model_validate(d)
        assert restored.transaction_month_coverage == [], \
            f"legacy profile should have empty coverage list, got {restored.transaction_month_coverage!r}"


# ---------------------------------------------------------------------------
# AC08: monthly warning fires only when coverage is known and month is absent
# ---------------------------------------------------------------------------

class TestMonthlyWarningLogic:
    """AC08: The PERINGATAN note must appear ONLY when:
    1. coverage is known (non-empty set stored in profile), AND
    2. the requested month is not in that set.
    """

    @staticmethod
    def _make_active_with_coverage(tmp_path, months, name="ac08"):
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name=name)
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
            transaction_month_coverage=months,
        )
        ds2 = mgr.get_dataset(ds.dataset_id)
        ds2.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds2)
        import financial_mcp.tools.capability_guard as cg
        cg._manager._inst = mgr
        return ds.dataset_id, mgr

    def test_warning_fires_for_month_outside_coverage(self, tmp_path):
        ds_id, mgr = self._make_active_with_coverage(
            tmp_path, ["2025-01", "2025-02"],
        )
        import financial_mcp.server as srv
        result = srv.monthly_report("2025-03", dataset_id=ds_id)
        assert "PERINGATAN" in result, \
            f"warning must fire for uncovered month; got: ...{result[-200:]}"
        assert "2025-03" in result

    def test_no_warning_for_covered_month(self, tmp_path):
        ds_id, mgr = self._make_active_with_coverage(
            tmp_path, ["2025-01", "2025-02", "2025-03"],
        )
        import financial_mcp.server as srv
        result = srv.monthly_report("2025-02", dataset_id=ds_id)
        assert "PERINGATAN" not in result, \
            f"must not warn for a covered month; got: ...{result[-200:]}"

    def test_no_warning_when_coverage_is_unknown(self, tmp_path):
        """UNKNOWN coverage (coverage_computed=False) → no false warning
        even for a month that has no data."""
        ds_id, mgr = self._make_active_with_coverage(tmp_path, [])
        import financial_mcp.server as srv
        ds = mgr.get_dataset(ds_id)
        prof = make_profile(
            ds_id,
            tools={
                "query_transactions": CapabilityStatus(status="supported"),
                "get_spending_by_category": CapabilityStatus(status="supported"),
                "get_financial_summary": CapabilityStatus(status="supported"),
            },
            prompts={"monthly_report": CapabilityStatus(status="supported")},
            transaction_month_coverage=[],
            coverage_computed=False,
        )
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)
        result = srv.monthly_report("2099-12", dataset_id=ds_id)
        assert "PERINGATAN" not in result, \
            f"must not warn when coverage is unknown; got: ...{result[-200:]}"

    def test_no_warning_for_empty_month_param(self, tmp_path):
        """month='' → no PERINGATAN, no matter the coverage state."""
        ds_id, mgr = self._make_active_with_coverage(
            tmp_path, ["2025-01"],
        )
        import financial_mcp.server as srv
        result = srv.monthly_report("", dataset_id=ds_id)
        assert "PERINGATAN" not in result


# ---------------------------------------------------------------------------
# AC09 / AC10: conditional_activate / conditional_fail stale-state tests
# ---------------------------------------------------------------------------

class TestConditionalAtomicTransitions:
    """AC09: conditional_activate / conditional_fail must:
    - Update the row ONLY when the prior status matches (rowcount > 0)
    - Return False when the prior status does not match (rowcount == 0)
    - Not overwrite a newer state with a stale outcome
    """

    def _make_repo(self, tmp_path) -> DatasetRepository:
        # Must use the SAME DB path as _mgr() so both connections see
        # the same data.
        db = str(tmp_path / "phase622.sqlite3")
        return DatasetRepository(db)

    def test_conditional_activate_success(self, tmp_path):
        """INGESTING + matching from_status → True, status=ACTIVE."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac09-active")
        mgr.mark_validated(ds.dataset_id)
        mgr.begin_ingestion(ds.dataset_id, source_filename="x.csv",
                            file_hash="h", staging_index="idx-s",
                            previous_index=None,
                            document_count=100)
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.INGESTING

        repo = self._make_repo(tmp_path)
        ok = repo.conditional_activate(
            ds.dataset_id,
            from_status=DatasetStatus.INGESTING,
            active_index="idx-s",
            active_alias="ds-s",
            document_count=100,
            last_ingested_at="2025-01-01T00:00:00",
        )
        assert ok is True
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.ACTIVE
        assert mgr.get_dataset(ds.dataset_id).active_index == "idx-s"

    def test_conditional_activate_stale_returns_false(self, tmp_path):
        """Dataset is already ACTIVE → conditional_activate(INGESTING)
        matches zero rows → returns False, does NOT overwrite."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac09-stale")
        mgr.mark_validated(ds.dataset_id)
        mgr.begin_ingestion(ds.dataset_id, source_filename="x.csv",
                            file_hash="h", staging_index="idx-s",
                            previous_index=None,
                            document_count=100)
        # First recovery succeeds
        repo = self._make_repo(tmp_path)
        ok1 = repo.conditional_activate(
            ds.dataset_id, from_status=DatasetStatus.INGESTING,
            active_index="idx-s", active_alias="ds-s",
            document_count=100, last_ingested_at="2025-01-01",
        )
        assert ok1 is True
        # Second recovery (stale read) — status is now ACTIVE, not INGESTING
        ok2 = repo.conditional_activate(
            ds.dataset_id, from_status=DatasetStatus.INGESTING,
            active_index="idx-t", active_alias="ds-t",  # different!
            document_count=200, last_ingested_at="2025-01-02",
        )
        assert ok2 is False, "stale conditional_activate must return False"
        # The stale write must NOT have overwritten the real state
        ds_loaded = mgr.get_dataset(ds.dataset_id)
        assert ds_loaded.status == DatasetStatus.ACTIVE
        assert ds_loaded.active_index == "idx-s", \
            f"stale recovery must not overwrite: got {ds_loaded.active_index!r}"
        assert ds_loaded.document_count == 100

    def test_conditional_fail_success(self, tmp_path):
        """INGESTING + matching from_status → True, status=FAILED."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac09-fail")
        mgr.mark_validated(ds.dataset_id)
        mgr.begin_ingestion(ds.dataset_id, source_filename="x.csv",
                            file_hash="h", staging_index="idx-s",
                            previous_index=None,
                            document_count=100)
        repo = self._make_repo(tmp_path)
        ok = repo.conditional_fail(
            ds.dataset_id, from_status=DatasetStatus.INGESTING,
            reason="staging index not found",
        )
        assert ok is True
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.FAILED

    def test_conditional_fail_stale_returns_false(self, tmp_path):
        """Dataset already ACTIVE → conditional_fail(INGESTING)
        matches zero rows → returns False, ACTIVE state unchanged."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac09-fail-stale")
        mgr.mark_validated(ds.dataset_id)
        mgr.begin_ingestion(ds.dataset_id, source_filename="x.csv",
                            file_hash="h", staging_index="idx-s",
                            previous_index=None,
                            document_count=100)
        repo = self._make_repo(tmp_path)
        # Set ACTIVE directly to simulate a concurrent successful recovery
        persist_dataset_fixture(
            mgr.repo,
            _set_status(mgr.get_dataset(ds.dataset_id), DatasetStatus.ACTIVE),
        )
        ok = repo.conditional_fail(
            ds.dataset_id, from_status=DatasetStatus.INGESTING,
            reason="should not fire",
        )
        assert ok is False, "stale conditional_fail must return False"
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.ACTIVE

    def test_repeated_recovery_is_noop_after_first(self, tmp_path):
        """AC10: calling reconcile_stuck_ingestions twice with a resolver
        that always returns the correct staging index → the second call
        finds no stuck datasets (the first call already fixed them)."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac10-repeat", source_filename="x.csv")
        mgr.mark_validated(ds.dataset_id)
        mgr.begin_ingestion(ds.dataset_id, source_filename="x.csv",
                            file_hash="h", staging_index="idx-repeat",
                            previous_index=None,
                            document_count=50)

        from financial_mcp.es_client import dataset_alias
        alias = dataset_alias(ds.dataset_id)

        def resolver(ali):
            return "idx-repeat" if ali == alias else None

        r1 = mgr.reconcile_stuck_ingestions(resolver)
        assert len(r1) == 1
        assert r1[0]["action"] == "recovered"
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.ACTIVE

        # Second call: no stuck datasets
        r2 = mgr.reconcile_stuck_ingestions(resolver)
        assert r2 == [], f"second reconciliation found stuck datasets: {r2}"

    def test_competing_recovery_attempts_sequential(self, tmp_path):
        """AC10: Two sequential recovery attempts — the first succeeds,
        the second sees no stuck datasets (or the stale-state guard
        prevents a double-write)."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac10-compete", source_filename="x.csv")
        mgr.mark_validated(ds.dataset_id)
        mgr.begin_ingestion(ds.dataset_id, source_filename="x.csv",
                            file_hash="h", staging_index="idx-c",
                            previous_index=None,
                            document_count=10)

        # Simulate two competing workers (sequential, not truly concurrent)
        repo = self._make_repo(tmp_path)
        ok_a = repo.conditional_activate(
            ds.dataset_id, from_status=DatasetStatus.INGESTING,
            active_index="idx-c", active_alias="ds-c",
            document_count=10, last_ingested_at="2025-01-01",
        )
        ok_b = repo.conditional_activate(
            ds.dataset_id, from_status=DatasetStatus.INGESTING,
            active_index="idx-d",  # competitor's different index
            active_alias="ds-d",
            document_count=20, last_ingested_at="2025-01-02",
        )
        assert ok_a is True
        assert ok_b is False, "second (stale) recovery must be no-op"
        # Winner's state is preserved
        assert mgr.get_dataset(ds.dataset_id).active_index == "idx-c"
        assert mgr.get_dataset(ds.dataset_id).document_count == 10

    def test_database_exception_does_not_corrupt(self, tmp_path):
        """If the SQLite connection fails mid-update, the dataset status
        is either INGESTING (unchanged) or the new state — never a
        corrupt hybrid."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac09-exc")
        mgr.mark_validated(ds.dataset_id)
        mgr.begin_ingestion(ds.dataset_id, source_filename="x.csv",
                            file_hash="h", staging_index="idx-e",
                            previous_index=None,
                            document_count=100)
        repo = self._make_repo(tmp_path)
        # Simulate a connection error by closing the repo
        repo.conn.close()
        with pytest.raises(Exception):
            repo.conditional_activate(
                ds.dataset_id, from_status=DatasetStatus.INGESTING,
                active_index="idx-e", active_alias="ds-e",
                document_count=100, last_ingested_at="2025-01-01",
            )
        # The dataset should still be INGESTING (the write didn't commit)
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.INGESTING


def _set_status(ds: Dataset, status: str) -> Dataset:
    ds.status = status
    return ds


# ---------------------------------------------------------------------------
# AC11: reconcile_stuck_ingestions operational limitation
# ---------------------------------------------------------------------------

class TestReconcileOperationalLimitation:
    """AC11: reconcile_stuck_ingestions has no production caller in the
    current deployment architecture.  The operational invocation mechanism
    is a manual operator action — this test documents that limitation."""

    def test_reconcile_is_not_called_at_startup(self):
        """The MCP server module does not import or call
        reconcile_stuck_ingestions at module load time.  Automatic
        recovery is NOT wired into the startup path.
        An operator must call it explicitly (e.g. via a scheduled
        task or manual CLI invocation) after a crash or ES outage."""
        import financial_mcp.server as srv
        import inspect
        src = inspect.getsource(srv)
        assert "reconcile_stuck_ingestions" not in src, \
            "reconcile_stuck_ingestions must not be called at server startup"

    def test_reconcile_requires_resolvable_alias(self, tmp_path):
        """The resolver callable is required — reconcile cannot run
        without a way to query the live ES alias target."""
        mgr = _mgr(tmp_path)
        ds = mgr.create_dataset(name="ac11")
        mgr.mark_validated(ds.dataset_id)
        mgr.begin_ingestion(ds.dataset_id, source_filename="x.csv",
                            file_hash="h", staging_index="idx-11",
                            previous_index=None,
                            document_count=10)
        # A resolver that returns None for everything → ambiguous, no auto-recovery
        results = mgr.reconcile_stuck_ingestions(lambda ali: None)
        assert len(results) == 1
        assert results[0]["action"] == "ambiguous"
        # Dataset remains INGESTING
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.INGESTING


# ---------------------------------------------------------------------------
# AC13: canonical field single source of truth
# ---------------------------------------------------------------------------

class TestCanonicalFieldSourceOfTruth:
    """AC13: The 12-field canonical schema must be defined in exactly one
    authoritative location.  capability.py and mapper.py must agree."""

    def test_mapper_canonical_fields_complete(self):
        """REQUIRED + OPTIONAL canonical fields = 12 total."""
        all_canonical = set(REQUIRED_CANONICAL) | set(OPTIONAL_CANONICAL)
        assert len(all_canonical) == 12, \
            f"expected 12 canonical fields, got {len(all_canonical)}: {sorted(all_canonical)}"

    def test_no_overlap_required_optional(self):
        """A field cannot be both required and optional."""
        overlap = set(REQUIRED_CANONICAL) & set(OPTIONAL_CANONICAL)
        assert not overlap, f"fields in both REQUIRED and OPTIONAL: {overlap}"

    def test_mapper_and_converter_agree(self):
        """converter._CANONICAL_OUTPUT_FIELDS must be a subset of the
        mapper canonical fields (plus 'currency' which is converter-specific)."""
        from financial_mcp.schema.converter import _CANONICAL_OUTPUT_FIELDS
        all_canonical = set(REQUIRED_CANONICAL) | set(OPTIONAL_CANONICAL)
        # Converter uses 'type' not 'transaction_type' — that's the canonical name
        # in the document, but the mapper uses 'transaction_type' for the field
        # name.  Both refer to the same concept.  Check that every converter
        # field (except 'type' and 'currency') is in the mapper set.
        converter_extras = set(_CANONICAL_OUTPUT_FIELDS) - all_canonical
        # 'type' is the document-level name for 'transaction_type'
        # 'currency' is converter-specific (not a source column)
        allowed_extras = {"type", "currency"}
        unexpected = converter_extras - allowed_extras
        assert not unexpected, \
            f"converter has fields not in mapper canonical set: {unexpected}"


# ---------------------------------------------------------------------------
# AC14: dataset A/B/C partition completeness
# ---------------------------------------------------------------------------

class TestPartitionCompleteness:
    """AC14: For every dataset, available_fields ∪ missing_fields
    must equal CANONICAL_FIELDS (the 12-field mapper set), and
    available_fields ∩ missing_fields must be empty."""

    # The 12 canonical fields used by capability.py's available/missing split
    _CANONICAL_12 = (
        "transaction_date", "transaction_type", "amount", "signed_amount",
        "category", "sub_category", "source_account",
        "destination_account", "description", "parent_category",
        "pay_cycle", "transaction_id",
    )

    @staticmethod
    def _make_profile(
        dataset_id: str,
        available: set,
        missing: set,
    ) -> CapabilityProfile:
        prof = CapabilityProfile(
            dataset_id=dataset_id,
            available_fields=sorted(available),
            missing_fields=sorted(missing),
        )
        return prof

    def test_full_dataset_partition_is_complete(self):
        """Dataset A — all 12 fields available, zero missing."""
        full = set(self._CANONICAL_12)
        prof = self._make_profile("ds_A", full, set())
        union = set(prof.available_fields) | set(prof.missing_fields)
        inter = set(prof.available_fields) & set(prof.missing_fields)
        assert union == full, f"union ≠ canonical: {union ^ full}"
        assert not inter, f"intersection non-empty: {inter}"

    def test_partial_dataset_partition_is_complete(self):
        """Dataset B — has subunit + full fields; some fields absent."""
        avail = {
            "transaction_date", "transaction_type", "amount",
            "signed_amount", "category", "sub_category",
            "source_account", "destination_account",
            "description", "parent_category",
            # Missing: pay_cycle, transaction_id
        }
        missing = set(self._CANONICAL_12) - avail
        prof = self._make_profile("ds_B", avail, missing)
        union = set(prof.available_fields) | set(prof.missing_fields)
        inter = set(prof.available_fields) & set(prof.missing_fields)
        assert union == set(self._CANONICAL_12), \
            f"partition incomplete: missing from union = {set(self._CANONICAL_12) - union}"
        assert not inter, f"intersection non-empty: {inter}"

    def test_minimal_dataset_partition_is_complete(self):
        """Dataset C — only required fields + a few optionals."""
        avail = {"transaction_date", "amount", "transaction_type"}
        missing = set(self._CANONICAL_12) - avail
        prof = self._make_profile("ds_C", avail, missing)
        union = set(prof.available_fields) | set(prof.missing_fields)
        inter = set(prof.available_fields) & set(prof.missing_fields)
        assert union == set(self._CANONICAL_12)
        assert not inter

    def test_no_unknown_fields_in_partition(self):
        """Neither available_fields nor missing_fields may contain
        a value not in the canonical 12-field set."""
        avail = {"transaction_date", "amount"}
        missing = set(self._CANONICAL_12) - avail
        prof = self._make_profile("ds_X", avail, missing)
        known = set(self._CANONICAL_12)
        unknown_avail = set(prof.available_fields) - known
        unknown_missing = set(prof.missing_fields) - known
        assert not unknown_avail, f"unknown fields in available: {unknown_avail}"
        assert not unknown_missing, f"unknown fields in missing: {unknown_missing}"

    def test_computed_profile_partition(self):
        """A profile computed by compute_profile() must also satisfy
        the partition completeness invariant."""
        # Minimal mapping: only required fields + category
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
        known = set(self._CANONICAL_12)
        union = set(prof.available_fields) | set(prof.missing_fields)
        assert union == known, \
            f"computed profile partition incomplete: {known - union}"
        inter = set(prof.available_fields) & set(prof.missing_fields)
        assert not inter, f"intersection non-empty: {inter}"
