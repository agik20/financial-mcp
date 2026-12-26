"""Tests for the dataset registry: models, repository, manager, lifecycle."""

import os
import pytest

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import Dataset, DatasetStatus, IngestionRecord
from financial_mcp.datasets.repository import DatasetRepository
from financial_mcp.datasets.lifecycle import assert_transition, can_transition, InvalidTransition


@pytest.fixture
def repo(tmp_path):
    path = str(tmp_path / "ds.sqlite3")
    r = DatasetRepository(path)
    yield r
    r.close()


@pytest.fixture
def mgr(repo):
    return DatasetManager(repo=repo)


# ---------------------------------------------------------------------------
# Lifecycle state machine
# ---------------------------------------------------------------------------

class TestLifecycle:
    def test_created_to_profiling_allowed(self):
        assert can_transition("created", "profiling")

    def test_created_to_active_allowed(self):
        # F-060.1: a dataset may be ingested directly from CREATED (the
        # single authoritative metadata write in run_ingest() covers
        # first-time ingestion; the profiling/mapping flow is optional).
        assert can_transition("created", "active")

    def test_active_to_ingesting_allowed(self):
        assert can_transition("active", "ingesting")

    def test_ingesting_to_active_allowed(self):
        assert can_transition("ingesting", "active")

    def test_ingesting_to_failed_allowed(self):
        assert can_transition("ingesting", "failed")

    def test_failed_to_validated_allowed(self):
        assert can_transition("failed", "validated")

    def test_deleted_is_terminal(self):
        assert not can_transition("deleted", "created")
        assert not can_transition("deleted", "ingesting")

    def test_deleting_to_deleted_allowed(self):
        assert can_transition("deleting", "deleted")


# ---------------------------------------------------------------------------
# Repository
# ---------------------------------------------------------------------------

class TestRepository:
    def test_create_and_get(self, repo):
        ds = Dataset.new(dataset_name="Test DS")
        repo.create_dataset(
            dataset_name=ds.dataset_name,
            description="d",
            source_filename="a.csv",
            currency="IDR",
            column_mapping={"amount": "Amount"},
        )
        rows = repo.list_datasets()
        assert len(rows) == 1
        fetched = repo.get_dataset(rows[0].dataset_id)
        assert fetched is not None
        assert fetched.dataset_name == "Test DS"
        assert fetched.column_mapping == {"amount": "Amount"}
        assert fetched.currency == "IDR"

    def test_update_dataset_persists_capability_profile(self, repo):
        from financial_mcp.datasets.models import CapabilityProfile, CapabilityStatus
        from tests.profile_factory import make_profile
        ds = repo.create_dataset(dataset_name="P", currency="IDR")
        profile = make_profile(
            ds.dataset_id,
            available_fields=["amount"],
            tools={"get_all_transactions": CapabilityStatus(status="supported")},
            prompts={},
        )
        repo.update_dataset(ds.dataset_id, capability_profile=profile)
        fetched = repo.get_dataset(ds.dataset_id)
        assert fetched.capability_profile is not None
        assert fetched.capability_profile.available_fields == ["amount"]
        assert fetched.capability_profile.tool_status("get_all_transactions").status == "supported"

    def test_delete_cascades_history(self, repo):
        ds = repo.create_dataset(dataset_name="X")
        ing_id = repo.record_ingestion(
            ds.dataset_id, "f.csv", "hash1", "stg-1", None, 10
        )
        repo.complete_ingestion(ing_id, "completed")
        assert repo.ingestion_history(ds.dataset_id)
        assert repo.claim_dataset_deletion(ds.dataset_id) == "deleting"
        repo.delete_dataset(ds.dataset_id)
        # history purged on delete
        assert repo.ingestion_history(ds.dataset_id) == []

    def test_dataset_ids_are_unique(self, repo):
        ids = set()
        for i in range(20):
            ds = repo.create_dataset(dataset_name=f"DS {i}")
            ids.add(ds.dataset_id)
        assert len(ids) == 20

    def test_refuses_incompatible_schema_version(self, repo, tmp_path):
        # Bump the version then re-open: must raise.
        repo.conn.execute(
            "UPDATE _meta SET value='99' WHERE key='schema_version'"
        )
        repo.conn.commit()
        with pytest.raises(RuntimeError):
            DatasetRepository(repo.db_path)


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------

class TestManager:
    def test_create_dataset_returns_created(self, mgr):
        ds = mgr.create_dataset("Household", currency="IDR")
        assert ds.status == "created"
        assert ds.dataset_id.startswith("ds_")

    def test_invalid_name_rejected(self, mgr):
        with pytest.raises(ValueError):
            mgr.create_dataset("   ")

    def test_lifecycle_walk_to_active(self, mgr):
        ds = mgr.create_dataset("Walk")
        mgr.mark_profiling(ds.dataset_id)
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        active = mgr.mark_active(ds.dataset_id, "idx-1", "alias-1", 100)
        assert active.status == "active"
        assert active.document_count == 100
        assert active.active_alias == "alias-1"

    def test_invalid_transition_raises(self, mgr):
        ds = mgr.create_dataset("Bad")
        ds.status = DatasetStatus.DELETED  # terminal: no transitions allowed
        with pytest.raises(InvalidTransition):
            assert_transition(ds.status, DatasetStatus.ACTIVE)

    def test_delete_ingesting_rejected(self, mgr):
        ds = mgr.create_dataset("Busy")
        mgr.mark_profiling(ds.dataset_id)
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        with pytest.raises(ValueError):
            mgr.delete_dataset(ds.dataset_id)

    def test_delete_non_ingesting_succeeds(self, mgr):
        ds = mgr.create_dataset("Gone")
        mgr.mark_profiling(ds.dataset_id)
        mgr.mark_validated(ds.dataset_id)
        deleted = mgr.delete_dataset(ds.dataset_id)
        assert deleted.status == "deleted"

    def test_ingestion_history_roundtrip(self, mgr, repo):
        ds = mgr.create_dataset("Hist")
        ing = repo.record_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 5)
        repo.complete_ingestion(ing, "completed")
        records = mgr.ingestion_history(ds.dataset_id)
        assert len(records) == 1
        assert records[0].status == "completed"
        assert records[0].document_count == 5

    def test_audit_capabilities_persists_profile(self, mgr):
        from financial_mcp.schema.profiler import FileProfile, ColumnProfile
        from financial_mcp.schema.mapper import ColumnMapping

        ds = mgr.create_dataset("Cap", currency="IDR")

        profile = FileProfile(
            delimiter=",",
            encoding="utf-8-sig",
            header=["Date", "Type", "Amount", "Category"],
            row_count=10,
            columns=[
                ColumnProfile(name="Date", distinct_count=10, samples=[], all_values_blank=False, value_type_hint="date"),
                ColumnProfile(name="Type", distinct_count=3, samples=[], all_values_blank=False, value_type_hint="categorical"),
                ColumnProfile(name="Amount", distinct_count=10, samples=[], all_values_blank=False, value_type_hint="numeric"),
                ColumnProfile(name="Category", distinct_count=5, samples=[], all_values_blank=False, value_type_hint="categorical"),
            ],
        )
        mapping = ColumnMapping(
            source_to_canonical={
                "Date": "transaction_date",
                "Type": "transaction_type",
                "Amount": "amount",
                "Category": "category",
            },
            canonical_to_source={
                "transaction_date": "Date",
                "transaction_type": "Type",
                "amount": "Amount",
                "category": "Category",
            },
            auto=True,
        )

        cap = mgr.audit_capabilities(ds.dataset_id, profile=profile, mapping=mapping)
        assert cap is not None
        assert cap.dataset_id == ds.dataset_id
        # get_spending_by_category: mandatory category+amounts both present,
        # but optional transaction_type/source_account/dates_parseable are
        # absent -> "partial" with clear missing_capabilities
        entry = cap.tool_status("get_spending_by_category")
        assert entry.status == "partial"
        assert "source_account" in entry.missing_capabilities
        # get_all_transactions: mandatory dates+amounts present, but optional
        # category/type/account are all mapped here too... actually only
        # transaction_type is mapped, source_account and category are mapped
        # -> all three optionals present -> supported
        assert cap.tool_status("get_all_transactions").status == "supported"

    def test_audit_capabilities_requires_profile_and_mapping(self, mgr):
        ds = mgr.create_dataset("NoProfile", currency="IDR")
        import pytest
        with pytest.raises(ValueError, match="requires a FileProfile"):
            mgr.audit_capabilities(ds.dataset_id)


# ---------------------------------------------------------------------------
# F-061 regression tests
# ---------------------------------------------------------------------------

class TestIngestionHistoryColumnIntegrity:
    """Regression tests for the record_ingestion INSERT parameter-shift bug."""

    def test_ingestion_history_created_at_is_timestamp(self, mgr, repo):
        ds = mgr.create_dataset("HistTs")
        ing = repo.record_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 5)
        repo.complete_ingestion(ing, "completed")
        records = mgr.ingestion_history(ds.dataset_id)
        assert len(records) == 1
        rec = records[0]
        # F-061: before the fix, created_at held the literal 'in_progress'
        assert rec.created_at != "in_progress"
        assert rec.status == "completed"
        assert rec.completed_at is not None

    def test_ingestion_history_status_is_in_progress_before_completion(self, mgr, repo):
        ds = mgr.create_dataset("HistSt")
        ing = repo.record_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 5)
        # Read back immediately (before complete_ingestion)
        records = mgr.ingestion_history(ds.dataset_id)
        assert records[0].status == "in_progress"
        # created_at must be a timestamp string, not the status literal
        assert records[0].created_at != "in_progress"
        assert records[0].completed_at is None

    def test_ingestion_history_document_count_preserved(self, mgr, repo):
        ds = mgr.create_dataset("HistCnt")
        ing = repo.record_ingestion(ds.dataset_id, "f.csv", "h", "stg", "prev", 42)
        repo.complete_ingestion(ing, "completed")
        rec = mgr.ingestion_history(ds.dataset_id)[0]
        assert rec.document_count == 42
        assert rec.previous_index == "prev"

    def test_ingestion_history_failed_stores_error(self, mgr, repo):
        ds = mgr.create_dataset("HistErr")
        ing = repo.record_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 0)
        repo.complete_ingestion(ing, "failed", "ES timeout")
        rec = mgr.ingestion_history(ds.dataset_id)[0]
        assert rec.status == "failed"
        assert rec.error_message == "ES timeout"
        assert rec.completed_at is not None

    def test_ingestion_history_chronological_ordering(self, mgr, repo):
        ds = mgr.create_dataset("HistOrd")
        ing1 = repo.record_ingestion(ds.dataset_id, "a.csv", "h1", "stg1", None, 1)
        repo.complete_ingestion(ing1, "completed")
        import time; time.sleep(1.1)  # _utcnow() has 1-second resolution
        ing2 = repo.record_ingestion(ds.dataset_id, "b.csv", "h2", "stg2", None, 2)
        repo.complete_ingestion(ing2, "completed")
        records = mgr.ingestion_history(ds.dataset_id)
        # repository orders by created_at DESC, so record 2 (newest) first
        assert len(records) == 2
        assert records[0].ingestion_id == ing2
        assert records[1].ingestion_id == ing1


class TestMarkActiveIdempotency:
    """Regression tests for the double mark_active crash (F-061)."""

    def test_mark_active_noop_when_already_active_same_index(self, mgr):
        ds = mgr.create_dataset("Idem")
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        mgr.mark_active(ds.dataset_id, "idx-1", "alias-1", 100)
        # second call — same index/alias — must not raise
        result = mgr.mark_active(ds.dataset_id, "idx-1", "alias-1", 100)
        assert result.status == "active"
        assert result.document_count == 100

    def test_mark_active_different_index_still_rejected_from_active(self, mgr):
        ds = mgr.create_dataset("Idem2")
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        mgr.mark_active(ds.dataset_id, "idx-1", "alias-1", 100)
        # A different index/alias from ACTIVE is NOT the same-metadata no-op;
        # ACTIVE -> ACTIVE is not in the transition map, so it must raise.
        with pytest.raises(Exception):
            mgr.mark_active(ds.dataset_id, "idx-2", "alias-2", 200)

    def test_complete_ingestion_twice_no_double_active_crash(self, mgr):
        ds = mgr.create_dataset("Complete2")
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, True,
                               active_index="stg", active_alias="alias-x", doc_count=50)
        # Second complete_ingestion call (simulating the run_ingest + wrapper
        # double-mark_active path) must not crash — mark_active is a no-op
        # for the same index/alias.
        ing2 = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing2, True,
                               active_index="stg", active_alias="alias-x", doc_count=50)
        final = mgr.get_dataset(ds.dataset_id)
        assert final.status == "active"
        assert final.document_count == 50


class TestRegistrationLifecycleStates:
    """Regression tests for all lifecycle states the registration script must handle."""

    def test_created_registration_path(self, mgr):
        ds = mgr.create_dataset("New", currency="IDR")
        assert ds.status == "created"
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, True,
                               active_index="stg", active_alias="a", doc_count=10)
        assert mgr.get_dataset(ds.dataset_id).status == "active"

    def test_failed_registration_retries_via_validated(self, mgr):
        ds = mgr.create_dataset("Fail", currency="IDR")
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, False, error="boom")
        assert mgr.get_dataset(ds.dataset_id).status == "failed"
        # Re-register: FAILED -> VALIDATED -> INGESTING -> ACTIVE
        mgr.mark_validated(ds.dataset_id)
        ing2 = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing2, True,
                               active_index="stg2", active_alias="a2", doc_count=20)
        assert mgr.get_dataset(ds.dataset_id).status == "active"

    def test_active_reingest_path(self, mgr):
        ds = mgr.create_dataset("Active", currency="IDR")
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, True,
                               active_index="stg", active_alias="a", doc_count=10)
        # ACTIVE -> INGESTING (re-ingest)
        ing2 = mgr.begin_ingestion(ds.dataset_id, "f2.csv", "h2", "stg2", "stg", 0)
        mgr.complete_ingestion(ds.dataset_id, ing2, True,
                               active_index="stg2", active_alias="a", doc_count=20)
        final = mgr.get_dataset(ds.dataset_id)
        assert final.status == "active"
        assert final.active_index == "stg2"
        assert final.document_count == 20

    def test_active_failed_reingest_preserves_alias(self, mgr):
        ds = mgr.create_dataset("ActiveFail", currency="IDR")
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, True,
                               active_index="stg", active_alias="a", doc_count=10)
        # Re-ingest fails — active_index from the last successful run must be preserved
        ing2 = mgr.begin_ingestion(ds.dataset_id, "f2.csv", "h2", "stg2", "stg", 0)
        mgr.complete_ingestion(ds.dataset_id, ing2, False, error="switch failed")
        final = mgr.get_dataset(ds.dataset_id)
        assert final.status == "failed"
        assert final.active_index == "stg"  # preserved from last success

    def test_validated_ingest_path(self, mgr):
        ds = mgr.create_dataset("Validated", currency="IDR")
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, True,
                               active_index="stg", active_alias="a", doc_count=5)
        assert mgr.get_dataset(ds.dataset_id).status == "active"


class TestHistoryBackfill:
    """§5 audit: complete_ingestion backfills the history row's
    staging_index/document_count from its own arguments, so a CLI/
    script ingest that began with empty values stays auditable."""

    def test_success_backfills_history_row(self, mgr):
        ds = mgr.create_dataset("H1", source_filename="f.csv")
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, True,
                               active_index="stg-real", active_alias="a", doc_count=1200)
        rec = mgr.ingestion_history(ds.dataset_id)[0]
        assert rec.staging_index == "stg-real"
        assert rec.document_count == 1200

    def test_failure_does_not_backfill(self, mgr):
        ds = mgr.create_dataset("H2", source_filename="f.csv")
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, False, error="boom")
        rec = mgr.ingestion_history(ds.dataset_id)[0]
        assert rec.staging_index == ""
        assert rec.document_count == 0
        assert rec.error_message == "boom"


# ---------------------------------------------------------------------------
# F4: synthetic FileProfile in recompute_capabilities now honours the
# source-column type hints so the decimal amount gate still blocks
# amounts_parseable on live recompute paths (no CSV re-read).
# ---------------------------------------------------------------------------

class TestF4DecimalHintGate:
    """recompute_capabilities must respect value_type_hints for decimal
    amount columns: without allow_subunit=True the "amounts_parseable"
    capability must NOT be granted, matching what the original
    profiler+compute_profile call would have produced."""

    def test_decimal_hint_blocks_amounts_parseable(self, mgr):
        from financial_mcp.schema.mapper import ColumnMapping
        from financial_mcp.schema.profiler import _infer_type_hint

        # Simulate a dataset whose source amount column was profiled as
        # "decimal" (sub-unit amounts, e.g. "1000.50").
        amount_hint = _infer_type_hint(["15907.28", "12793.08", "695.24"])
        assert amount_hint == "decimal", (
            "precondition: the profiler must tag sub-unit amounts as 'decimal'"
        )

        ds = mgr.create_dataset("F4 subunit", source_filename="f4.csv",
                                currency="IDR", allow_subunit=False)
        mapping = ColumnMapping(
            source_to_canonical={"Date": "transaction_date",
                                 "Amount": "amount",
                                 "Type": "transaction_type"},
            canonical_to_source={"transaction_date": "Date",
                                 "amount": "Amount",
                                 "transaction_type": "Type"},
            auto=True,
        )
        mgr.update_dataset(
            ds.dataset_id,
            column_mapping=mapping.to_dict(),
            value_type_hints={
                "Date": "date", "Amount": amount_hint, "Type": "categorical",
            },
        )

        cap = mgr.recompute_capabilities(ds.dataset_id,
                                         signed_coverage={"Income": "all", "Expense": "all"})
        # get_all_transactions requires "amounts_parseable" — the decimal
        # gate must block it when allow_subunit=False.
        assert cap.tool_status("get_all_transactions").status == "unsupported"

    def test_allow_subunit_true_lifts_gate(self, mgr):
        from financial_mcp.schema.mapper import ColumnMapping

        ds = mgr.create_dataset("F4 subunit ok", source_filename="f4b.csv",
                                currency="IDR", allow_subunit=True)
        mapping = ColumnMapping(
            source_to_canonical={"Date": "transaction_date",
                                 "Amount": "amount",
                                 "Type": "transaction_type"},
            canonical_to_source={"transaction_date": "Date",
                                 "amount": "Amount",
                                 "transaction_type": "Type"},
            auto=True,
        )
        mgr.update_dataset(
            ds.dataset_id,
            column_mapping=mapping.to_dict(),
            value_type_hints={
                "Date": "date", "Amount": "decimal", "Type": "categorical",
            },
        )

        cap = mgr.recompute_capabilities(ds.dataset_id,
                                         signed_coverage={"Income": "all", "Expense": "all"})
        assert cap.tool_status("get_all_transactions").status == "supported"

    def test_legacy_dataset_without_hints_falls_back_to_unknown(self, mgr):
        """Datasets persisted before the F4 fix have no value_type_hints.
        They must still work — the gate only blocks an explicit "decimal"
        hint, not "unknown"."""
        from financial_mcp.schema.mapper import ColumnMapping

        ds = mgr.create_dataset("F4 legacy", source_filename="legacy.csv",
                                currency="IDR", allow_subunit=False)
        mapping = ColumnMapping(
            source_to_canonical={"Date": "transaction_date",
                                 "Amount": "amount",
                                 "Type": "transaction_type"},
            canonical_to_source={"transaction_date": "Date",
                                 "amount": "Amount",
                                 "transaction_type": "Type"},
            auto=True,
        )
        mgr.update_dataset(ds.dataset_id, column_mapping=mapping.to_dict())

        cap = mgr.recompute_capabilities(ds.dataset_id,
                                         signed_coverage={"Income": "all", "Expense": "all"})
        # No "decimal" hint -> gate does not fire -> amounts_parseable granted.
        assert cap.tool_status("get_all_transactions").status == "supported"

