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
        ds = repo.create_dataset(dataset_name="P", currency="IDR")
        profile = CapabilityProfile(
            dataset_id=ds.dataset_id,
            available_fields=["amount"],
            missing_fields=["category"],
            tools={"get_all_transactions": CapabilityStatus(status="supported")},
            prompts={},
        )
        ds.capability_profile = profile
        repo.update_dataset(ds)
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
        mgr.update_dataset(ds)
        with pytest.raises(InvalidTransition):
            mgr.mark_active(ds.dataset_id, "i", "a", 1)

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
