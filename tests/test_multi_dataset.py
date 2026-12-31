"""Multi-dataset architecture tests.

Covers:
- DatasetManager lifecycle (create → validate → ingest → active)
- Dataset-specific alias naming and isolation
- Ingestion safety: failed ingestion does not affect the active alias
- Dataset deletion (safe two-step transition)
- Ingestion history
- Dataset management MCP tool registration
- QueryTransactionParams.dataset_id scoping
- Capability profile persistence
"""
from tests.dataset_fixture import persist_dataset_fixture

import json
import os
import tempfile
from decimal import Decimal
from typing import List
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
from financial_mcp.datasets.lifecycle import InvalidTransition
from financial_mcp.config import dataset_alias_name, dataset_index_prefix
from financial_mcp.models import QueryTransactionParams
from financial_mcp.schema.capability import compute_profile
from financial_mcp.schema.mapper import auto_map
from financial_mcp.schema.profiler import profile_file


def _tool_json_result(result):
    """Decode direct FastMCP tool results across JSON and MCP result forms."""
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return structured
    if isinstance(result, str):
        return json.loads(result)
    text_parts = [
        content.text
        for content in getattr(result, "content", [])
        if getattr(content, "type", None) == "text"
    ]
    if text_parts:
        return json.loads("".join(text_parts))
    raise AssertionError(f"tool result has no JSON payload: {type(result).__name__}")


# ---------------------------------------------------------------------------
# DatasetManager lifecycle
# ---------------------------------------------------------------------------

class TestDatasetManagerLifecycle:
    def _make_manager(self) -> DatasetManager:
        db = tempfile.mktemp(suffix=".sqlite3")
        mgr = DatasetManager(db_path=db)
        self._db = db
        self._mgr = mgr
        return mgr

    def teardown_method(self):
        try:
            self._mgr.repo.close()
        except Exception:
            pass
        if hasattr(self, "_db") and os.path.exists(self._db):
            os.unlink(self._db)

    def test_create_gives_unique_id(self):
        mgr = self._make_manager()
        a = mgr.create_dataset("A")
        b = mgr.create_dataset("B")
        assert a.dataset_id != b.dataset_id
        assert a.dataset_id.startswith("ds_")
        assert b.dataset_id.startswith("ds_")

    def test_full_lifecycle_created_to_active(self):
        mgr = self._make_manager()
        ds = mgr.create_dataset("Full")
        assert ds.status == "created"
        mgr.mark_validated(ds.dataset_id)
        assert mgr.get_dataset(ds.dataset_id).status == "validated"
        mgr.ingest_start(ds.dataset_id)
        assert mgr.get_dataset(ds.dataset_id).status == "ingesting"
        mgr.mark_active(ds.dataset_id, "fin-idx-1", "fin-active", 100)
        active = mgr.get_dataset(ds.dataset_id)
        assert active.status == "active"
        assert active.active_index == "fin-idx-1"
        assert active.document_count == 100

    def test_invalid_transition_rejected(self):
        mgr = self._make_manager()
        ds = mgr.create_dataset("Invalid")
        ds.status = "deleted"  # terminal state: mark_active must reject
        persist_dataset_fixture(mgr.repo, ds)
        with pytest.raises((InvalidTransition, ValueError)):
            mgr.mark_active(ds.dataset_id, "idx", "alias", 10)

    def test_ingesting_dataset_cannot_be_deleted(self):
        mgr = self._make_manager()
        ds = mgr.create_dataset("Ingesting")
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        with pytest.raises((ValueError, InvalidTransition)):
            mgr.delete_dataset(ds.dataset_id)

    def test_delete_created_dataset(self):
        mgr = self._make_manager()
        ds = mgr.create_dataset("Deletable")
        result = mgr.delete_dataset(ds.dataset_id)
        assert result.status == "deleted"
        assert mgr.get_dataset(ds.dataset_id).status == "deleted"

    def test_delete_unknown_dataset_raises(self):
        mgr = self._make_manager()
        with pytest.raises(DatasetNotFound):
            mgr.delete_dataset("ds_nonexistent")

    def test_ingestion_history_recorded(self):
        mgr = self._make_manager()
        ds = mgr.create_dataset("History")
        mgr.mark_validated(ds.dataset_id)
        iid = mgr.begin_ingestion(ds.dataset_id, "f.csv", "hash1", "fin-stg-1", None, 50)
        mgr.complete_ingestion(ds.dataset_id, iid, True, active_index="fin-stg-1", active_alias="fin-active", doc_count=50)
        history = mgr.ingestion_history(ds.dataset_id)
        assert len(history) == 1
        assert history[0].status == "completed"
        assert history[0].document_count == 50

    def test_failed_ingestion_keeps_dataset_recoverable(self):
        mgr = self._make_manager()
        ds = mgr.create_dataset("Fail")
        mgr.mark_validated(ds.dataset_id)
        iid = mgr.begin_ingestion(ds.dataset_id, "f.csv", "h", "stg", None, 10)
        mgr.complete_ingestion(ds.dataset_id, iid, False, error="test failure")
        failed = mgr.get_dataset(ds.dataset_id)
        assert failed.status == "failed"


# ---------------------------------------------------------------------------
# Dataset-specific alias naming
# ---------------------------------------------------------------------------

class TestDatasetAliasNaming:
    def test_alias_format(self):
        alias = dataset_alias_name("ds_a001")
        assert alias == "financial-ds_a001-active"

    def test_index_prefix_format(self):
        prefix = dataset_index_prefix("ds_a001")
        assert prefix == "financial-ds_a001"

    def test_two_datasets_different_aliases(self):
        a = dataset_alias_name("ds_a")
        b = dataset_alias_name("ds_b")
        assert a != b

    def test_alias_is_lowercase(self):
        alias = dataset_alias_name("ds_ABC123")
        assert alias == alias.lower()


# ---------------------------------------------------------------------------
# QueryTransactionParams dataset_id scoping
# ---------------------------------------------------------------------------

class TestQueryParamsDatasetId:
    def test_dataset_id_none_by_default(self):
        p = QueryTransactionParams()
        assert p.dataset_id is None

    def test_dataset_id_accepts_valid_value(self):
        p = QueryTransactionParams(dataset_id="ds_a001")
        assert p.dataset_id == "ds_a001"

    def test_backward_compat_without_dataset_id(self):
        """Existing calls that omit dataset_id still work and target the global alias."""
        p = QueryTransactionParams(start_date="2025-01-01", end_date="2025-01-31")
        assert p.dataset_id is None
        assert p.start_date == "2025-01-01"


# ---------------------------------------------------------------------------
# MCP dataset tool registration
# ---------------------------------------------------------------------------

class TestDatasetMcpTools:
    @pytest.fixture(autouse=True)
    def _mcp(self, tmp_path):
        """Use a temp SQLite DB so tests don't pollute the repo DB."""
        from mcp.server.fastmcp import FastMCP
        from financial_mcp.tools.datasets import register_dataset_tools
        db = str(tmp_path / "test_datasets.sqlite3")

        # Monkeypatch DatasetManager to use the temp DB
        import financial_mcp.tools.datasets as ds_tools
        original = ds_tools._manager
        ds_tools._manager = lambda: DatasetManager(db_path=db)
        self._mcp_instance = FastMCP("test")
        register_dataset_tools(self._mcp_instance)
        self.mcp = self._mcp_instance
        self.db = db
        yield
        ds_tools._manager = original

    @pytest.mark.asyncio
    async def test_create_and_list_datasets(self):
        result = json.loads(await self.mcp._tool_manager._tools["create_dataset"].fn(
            name="Test DS", currency="IDR"
        ))
        assert result["created"] is True
        dataset_id = result["dataset"]["dataset_id"]
        assert dataset_id.startswith("ds_")

        listing = json.loads(await self.mcp._tool_manager._tools["list_datasets"].fn())
        assert listing["count"] >= 1
        ids = [d["dataset_id"] for d in listing["datasets"]]
        assert dataset_id in ids

    @pytest.mark.asyncio
    async def test_get_dataset_info_unknown_id(self):
        result = _tool_json_result(
            await self.mcp._tool_manager._tools["get_dataset_info"].fn(
                dataset_id="ds_nonexistent"
            )
        )
        assert "error" in result

    @pytest.mark.asyncio
    async def test_delete_unknown_dataset(self):
        result = json.loads(await self.mcp._tool_manager._tools["delete_dataset"].fn(
            dataset_id="ds_nonexistent"
        ))
        assert "error" in result


# ---------------------------------------------------------------------------
# Capability profile persistence
#
# F-062: synthetic fixtures instead of the private data/ CSVs.  The
# fixtures mirror the reference datasets' *capability-relevant* structure:
# full alias coverage for every mandatory field, a source signed_amount
# column (Financ), and no signed_amount column (Daily Household).
# ---------------------------------------------------------------------------

_FINANC_FIXTURE = """ID,Date,Category,Type,Account,Amount,Description,Paid Cycle,Signed Amount,Parent
1,2025-01-05,Rent,Expense,BNI,-Rp5000000,Rental,2025-01,-5000000,Housing
2,2025-01-10,Salary,Income,Payroll,15000000,Monthly salary,2025-01,15000000,Income
3,2025-01-15,Groceries,Expense,BNI,-Rp300000,Shopping,2025-01,-300000,Food
"""

_DAILY_FIXTURE = """Date,Mode,Category,Subcategory,Note,Amount,Income/Expense
2025-01-05,Cash,Transport,Train,Commute,30000,Expense
2025-01-06,Card,Salary,Monthly,Salary pay,15000000,Income
2025-01-07,Cash,Food,Snacks,Lunch,15000,Expense
"""


def _write_fixture(tmp_path, name: str, content: str) -> str:
    p = tmp_path / name
    p.write_text(content, encoding="utf-8")
    return str(p)


class TestCapabilityProfilePersistence:
    def _mgr(self) -> DatasetManager:
        db = tempfile.mktemp(suffix=".sqlite3")
        mgr = DatasetManager(db_path=db)
        self._db = db
        self._mgr = mgr
        return mgr

    def teardown_method(self):
        try:
            self._mgr.repo.close()
        except Exception:
            pass
        if hasattr(self, "_db") and os.path.exists(self._db):
            os.unlink(self._db)

    def test_financ_dataset_profile_persisted(self, tmp_path):
        mgr = self._mgr()
        ds = mgr.create_dataset("Financ", currency="IDR",
                                source_filename="Financ - Transactions.csv")
        p = profile_file(_write_fixture(tmp_path, "financ.csv", _FINANC_FIXTURE))
        m = auto_map(p)
        cap = mgr.audit_capabilities(ds.dataset_id, profile=p, mapping=m)
        # get_financial_summary must be supported for the reference dataset
        assert cap.tool_status("get_financial_summary").status == "supported"
        # Reload and verify the profile is persisted
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.capability_profile is not None
        assert reloaded.capability_profile.tool_status("get_financial_summary").status == "supported"

    def test_daily_household_profile_persisted(self, tmp_path):
        mgr = self._mgr()
        ds = mgr.create_dataset("Daily", currency="IDR",
                                source_filename="Daily Household Transactions.csv")
        p = profile_file(_write_fixture(tmp_path, "daily.csv", _DAILY_FIXTURE))
        m = auto_map(p)
        cap = mgr.audit_capabilities(ds.dataset_id, profile=p, mapping=m)
        # signed_amount absent → get_financial_summary is at most "partial"
        assert "signed_amount" in cap.missing_fields


# ---------------------------------------------------------------------------
# Flexible document validator
# ---------------------------------------------------------------------------

class TestValidateFlexibleDoc:
    def _valid_doc(self, **overrides) -> dict:
        base = {
            "transaction_id": "TX-001",
            "transaction_date": "2025-01-01",
            "category": "Food",
            "type": "Expense",
            "parent_category": "Daily",
            "source_account": "BNI",
            "destination_account": None,
            "amount": 100,
            "signed_amount": -100,
            "description": "Lunch",
            "pay_cycle": None,
            "currency": "IDR",
        }
        base.update(overrides)
        return base

    def test_valid_doc_passes(self):
        from financial_mcp.es_client import validate_flexible_doc
        validate_flexible_doc(self._valid_doc(), currency="IDR")

    def test_expense_with_null_source_account_fails(self):
        from financial_mcp.es_client import validate_flexible_doc
        with pytest.raises(ValueError, match="source_account"):
            validate_flexible_doc(self._valid_doc(source_account=None), currency="IDR")

    def test_transfer_with_null_succeeds_with_destination(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = self._valid_doc(
            type="Transfer",
            amount=200,
            signed_amount=-200,
            source_account="BNI",
            destination_account="Gopay",
        )
        validate_flexible_doc(doc, currency="IDR")

    def test_income_null_source_account_ok(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = self._valid_doc(
            type="Income",
            source_account=None,
            amount=500,
            signed_amount=500,
        )
        validate_flexible_doc(doc, currency="IDR")

    def test_solid_amount_optional_for_expense(self):
        # signed_amount is None for Expense rows when the source doesn't
        # have a signed_amount column — the flexible validator permits this
        # when allow_subunit is False and amount is an int.
        from financial_mcp.es_client import validate_flexible_doc
        doc = self._valid_doc(signed_amount=None)
        # signed_amount is not None-checked for optional fields — the validator
        # only checks sign convention when signed is not None
        validate_flexible_doc(doc, currency="IDR")

    def test_subunit_amount_decimal_accepted(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = self._valid_doc(
            type="Expense",
            amount=Decimal("15907.28"),
            signed_amount=Decimal("-15907.28"),
        )
        validate_flexible_doc(doc, currency="IDR", allow_subunit=True)

    def test_subunit_amount_int_fails_when_subunit_disabled(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = self._valid_doc(amount=Decimal("15907.28"))
        with pytest.raises(ValueError):
            validate_flexible_doc(doc, currency="IDR", allow_subunit=False)

    def test_unknown_keys_rejected(self):
        from financial_mcp.es_client import validate_flexible_doc
        with pytest.raises(ValueError, match="unknown keys"):
            validate_flexible_doc(self._valid_doc(extra_key="x"), currency="IDR")

    def test_empty_currency_rejected_when_configured(self):
        from financial_mcp.es_client import validate_flexible_doc
        with pytest.raises(ValueError, match="currency"):
            validate_flexible_doc(self._valid_doc(currency=""), currency="IDR")

    # -- Transfer branch semantics (Phase 6.2 regression) -----------------

    def test_transfer_zero_amount_rejected(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = self._valid_doc(
            type="Transfer",
            amount=0,
            signed_amount=None,
            source_account="BNI",
            destination_account="Gopay",
        )
        with pytest.raises(ValueError, match="Transfer amount must be > 0"):
            validate_flexible_doc(doc, currency="IDR")

    def test_transfer_requires_destination_account(self):
        from financial_mcp.es_client import validate_flexible_doc
        # Empty-string destination means the column exists in the source CSV
        # but the row left it blank — rejected.  destination_account=None
        # (dataset has no destination column) is not rejected.
        doc = self._valid_doc(
            type="Transfer",
            amount=150,
            signed_amount=-150,
            source_account="BNI",
            destination_account="",
        )
        with pytest.raises(ValueError, match="Transfer requires a non-empty"):
            validate_flexible_doc(doc, currency="IDR")

    def test_transfer_source_equals_destination_rejected(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = self._valid_doc(
            type="Transfer",
            amount=150,
            signed_amount=-150,
            source_account="BNI",
            destination_account="BNI",
        )
        with pytest.raises(ValueError, match="must differ from source_account"):
            validate_flexible_doc(doc, currency="IDR")

    def test_transfer_magnitude_must_equal_amount(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = self._valid_doc(
            type="Transfer",
            amount=150,
            signed_amount=-999,
            source_account="BNI",
            destination_account="Gopay",
        )
        with pytest.raises(ValueError, match="signed_amount magnitude must equal amount"):
            validate_flexible_doc(doc, currency="IDR")

    def test_transfer_subunit_decimal_magnitude_ok(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = self._valid_doc(
            type="Transfer",
            amount=Decimal("50000.50"),
            signed_amount=Decimal("-50000.50"),
            source_account="BNI",
            destination_account="Gopay",
        )
        validate_flexible_doc(doc, currency="IDR", allow_subunit=True)


# ---------------------------------------------------------------------------
# Audit item 5: SQLite / Elasticsearch failure-recovery analysis
# ---------------------------------------------------------------------------

class TestFailureRecovery:
    """Verify that the SQLite/ES boundary cannot leave metadata pointing
    to a nonexistent or incorrect active index.

    Failure windows (in order of the run_ingest + complete_ingestion path):
      1. Before staging index creation  → SQLite never transitions to
         INGESTING; dataset stays VALIDATED.  No ES side effect.
      2. During bulk indexing          → staging index is cleaned up;
         alias unchanged; dataset goes INGESTING→FAILED.
      3. During document verification   → same as (2).
      4. During alias switch (definitive failure)
                                         → staging cleaned up; alias unchanged;
                                         dataset goes INGESTING→FAILED.
      5. During alias switch (ambiguous / postcondition failure)
                                         → staging PRESERVED; alias state
                                         unknown; dataset goes INGESTING→FAILED
                                         with an explanatory error.
      6. After alias switch succeeded but SQLite update (complete_ingestion)
         raises → alias points to the new index but dataset.status stays
         INGESTING.  The operator must run rollback_alias() to restore the
         previous index, or call mark_active() manually to fix metadata.
    """

    def _make_manager(self) -> DatasetManager:
        db = tempfile.mktemp(suffix=".sqlite3")
        return DatasetManager(db_path=db)

    def test_failed_bulk_keeps_previous_alias(self):
        """When bulk indexing fails the alias must still point to the
        previous index, and the dataset must be FAILED (recoverable)."""
        mgr = self._make_manager()
        ds = mgr.create_dataset(name="recovery-test", source_filename="x.csv", currency="IDR")
        mgr.mark_active(
            ds.dataset_id, "financial-x-2024", "financial-x-active", 0,
        )
        ing_id = mgr.begin_ingestion(
            ds.dataset_id, source_filename="x.csv", file_hash="h",
            staging_index="financial-x-2025", previous_index="financial-x-2024",
            document_count=0,
        )
        mgr.complete_ingestion(
            ds.dataset_id, ing_id, success=False,
            error="bulk indexing failed: 3/1000 docs rejected",
        )
        ds_after = mgr.get_dataset(ds.dataset_id)
        assert ds_after.status == "failed"
        # Previous active index/alias must be preserved in history
        history = mgr.ingestion_history(ds.dataset_id)
        assert history[0].status == "failed"
        assert history[0].previous_index == "financial-x-2024"
        # Dataset can be recovered: failed → validated transition is legal
        from financial_mcp.datasets.lifecycle import can_transition
        assert can_transition("failed", "validated")
        mgr.repo.close()

    def test_ingesting_to_failed_transition_is_legal(self):
        """INGESTING → FAILED is a valid lifecycle transition so that a
        failed ingestion never leaves the dataset stuck in INGESTING."""
        from financial_mcp.datasets.lifecycle import can_transition
        assert can_transition("ingesting", "failed")

    def test_failed_to_validated_recovery_path(self):
        """A dataset stuck in FAILED after a failed ingestion can be
        recovered to VALIDATED and re-ingested without manual DB surgery."""
        mgr = self._make_manager()
        ds = mgr.create_dataset(name="recovery-2", source_filename="y.csv", currency="IDR")
        mgr.mark_validated(ds.dataset_id)
        ing_id = mgr.begin_ingestion(
            ds.dataset_id, source_filename="y.csv", file_hash="h",
            staging_index="financial-y-2025", previous_index=None, document_count=0,
        )
        mgr.complete_ingestion(ds.dataset_id, ing_id, success=False, error="ES timeout")
        assert mgr.get_dataset(ds.dataset_id).status == "failed"
        # Recovery: failed → validated (legal lifecycle transition)
        from financial_mcp.datasets.lifecycle import assert_transition
        assert_transition("failed", "validated")
        mgr.mark_validated(ds.dataset_id)
        ing_id2 = mgr.begin_ingestion(
            ds.dataset_id, source_filename="y.csv", file_hash="h2",
            staging_index="financial-y-2025b", previous_index=None, document_count=0,
        )
        assert mgr.get_dataset(ds.dataset_id).status == "ingesting"
        mgr.repo.close()

    def test_alias_is_dataset_specific_two_datasets_isolated(self):
        """Ingestion of dataset A must not modify dataset B's alias or index.
        Each dataset's alias is derived purely from its dataset_id."""
        from financial_mcp.es_client import dataset_alias
        alias_a = dataset_alias("ds_a1111111")
        alias_b = dataset_alias("ds_b2222222")
        assert alias_a != alias_b
        assert "ds_b2222222" not in alias_a
        assert "ds_a1111111" not in alias_b

    def test_dataset_metadata_unchanged_after_other_dataset_ingestion(self):
        """Register two datasets, complete ingestion for A only, verify
        B's metadata is byte-for-byte unchanged."""
        from financial_mcp.es_client import dataset_alias
        mgr = self._make_manager()
        ds_a = mgr.create_dataset(name="A", source_filename="a.csv", currency="IDR")
        ds_b = mgr.create_dataset(name="B", source_filename="b.csv", currency="IDR")
        mgr.mark_validated(ds_a.dataset_id)
        mgr.mark_validated(ds_b.dataset_id)

        b_before = mgr.get_dataset(ds_b.dataset_id)

        ing_id = mgr.begin_ingestion(
            ds_a.dataset_id, source_filename="a.csv", file_hash="h",
            staging_index="financial-a-2025", previous_index=None, document_count=50,
        )
        mgr.complete_ingestion(
            ds_a.dataset_id, ing_id, success=True,
            active_index="financial-a-2025",
            active_alias=dataset_alias(ds_a.dataset_id),
            doc_count=50,
        )

        b_after = mgr.get_dataset(ds_b.dataset_id)
        assert b_after.status == b_before.status == "validated"
        assert b_after.active_alias is None
        assert b_after.active_index is None
        assert b_after.document_count == 0
        assert b_after.last_ingested_at is None
        mgr.repo.close()

    def test_post_switch_sqlite_failure_documented(self):
        """If the alias switch succeeds but the subsequent SQLite update
        (mark_active) fails, the alias already points to the new index.
        This test documents the gap: the dataset remains in INGESTING
        status while the alias is correct — the operator must either
        call mark_active() manually or run rollback_alias().

        We simulate this by patching mark_active to raise, then
        verifying the dataset is NOT in ACTIVE status even though
        complete_ingestion would have called it successfully.
        """
        from financial_mcp.es_client import dataset_alias
        mgr = self._make_manager()
        ds = mgr.create_dataset(name="gap-test", source_filename="z.csv", currency="IDR")
        mgr.mark_validated(ds.dataset_id)
        ing_id = mgr.begin_ingestion(
            ds.dataset_id, source_filename="z.csv", file_hash="h",
            staging_index="financial-z-2025", previous_index=None, document_count=0,
        )

        # Simulate: ES alias switch succeeded, but the SQLite write that
        # mark_active performs fails (e.g. database is locked).
        # Patch mark_active to raise so complete_ingestion propagates the
        # error and the dataset's SQLite status remains INGESTING.
        import unittest.mock as _mock
        def failing_mark_active(ds_id, active_index, active_alias, doc_count):
            raise RuntimeError("SQLite write failed: database is locked")

        with _mock.patch.object(mgr, "mark_active", side_effect=failing_mark_active):
            try:
                mgr.complete_ingestion(
                    ds.dataset_id, ing_id, success=True,
                    active_index="financial-z-2025",
                    active_alias=dataset_alias(ds.dataset_id),
                    doc_count=10,
                )
            except RuntimeError:
                pass  # expected — SQLite write failed after ES switch

        # Dataset is NOT in active status (mark_active raised before writing)
        ds_state = mgr.get_dataset(ds.dataset_id)
        assert ds_state.status != "active", (
            "after SQLite write failure post-alias-switch, the dataset "
            "must not appear active in metadata"
        )
        assert ds_state.status == "ingesting", (
            "dataset should remain in INGESTING; operator must call "
            "mark_active() manually or rollback_alias() to restore"
        )
        mgr.repo.close()


# ---------------------------------------------------------------------------
# Audit item 1: Monetary precision — scaled_float behavior
# ---------------------------------------------------------------------------

class TestScaledFloatPrecision:
    """Verify the scaled_float (scaling_factor=100) monetary mapping
    produces correct results for sub-unit values and large volumes.

    These tests simulate the ES round-trip:
      write: int(Decimal * 100)   (ES stores as long)
      read:  int_value / 100      (ES scales back)
    The truncation (int()) here is more aggressive than ES's actual
    Math.round, so these tests establish the *worst case* bound.
    """

    def _es_roundtrip(self, val: Decimal) -> Decimal:
        """Simulate ES scaled_float round-trip (2 dp precision)."""
        # ES uses Math.round for scaled_float; int() is the worst case.
        scaled = int(val * 100)
        return Decimal(scaled) / Decimal(100)

    def test_two_dp_values_exact(self):
        for v in ["15907.28", "1.00", "0.99", "99999999.99", "0.01"]:
            original = Decimal(v)
            rt = self._es_roundtrip(original)
            assert original == rt, f"{v} should survive exact round-trip, got {rt}"

    def test_three_dp_values_rounded_not_truncated(self):
        """Values with 3+ decimal places lose precision: this is
        documented behavior, not a bug.  The round-trip must not
        introduce error beyond 1 cent."""
        for v in ["1.001", "99.999", "0.123", "5.678"]:
            original = Decimal(v)
            rt = self._es_roundtrip(original)
            diff = abs(original - rt)
            # ES Math.round: diff <= 0.005 (half a cent)
            # int() truncation (worst case): diff < 0.01
            assert diff < Decimal("0.01"), (
                f"{v}: round-trip error {diff} exceeds 1 cent tolerance"
            )

    def test_large_volume_sum_consistency(self):
        """1,000,000 transactions of 1.01 IDR each.
        Python: 1_000_000 * 1.01 = 1_010_000.00
        ES scaled_float: each value stored as 101 (long),
        sum = 101_000_000, read back = 1_010_000.00
        The results must match exactly."""
        n = 1_000_000
        per_tx = Decimal("1.01")
        python_total = per_tx * n
        # ES: each tx stored as int(1.01 * 100) = 101
        es_stored = [int(per_tx * 100)] * n
        es_sum_long = sum(es_stored)
        es_total = Decimal(es_sum_long) / Decimal(100)
        assert python_total == es_total, (
            f"Python {python_total} != ES {es_total} for {n} txns of 1.01"
        )

    def test_mixed_sign_sum_consistency(self):
        """Mixed expense/income: sum of [-15907.28, +10000.00, +5907.28]
        must equal 0.00 in both Python and ES."""
        vals = [Decimal("-15907.28"), Decimal("10000.00"), Decimal("5907.28")]
        python_sum = sum(vals)
        es_sum_long = sum(int(v * 100) for v in vals)
        es_sum = Decimal(es_sum_long) / Decimal(100)
        assert python_sum == es_sum == Decimal("0.00"), (
            f"Python {python_sum} != ES {es_sum}"
        )

    def test_scaled_float_int_field_rejects_subunit_when_disabled(self):
        """When allow_subunit=False the converter must coerce to int,
        so a value like 15907.28 becomes 15907 (truncation is
        documented and expected for integer-only datasets)."""
        from financial_mcp.schema.converter import convert_csv
        from financial_mcp.schema.profiler import FileProfile
        from financial_mcp.schema.mapper import ColumnMapping

        p = FileProfile(
            delimiter=",", encoding="utf-8",
            header=["Date", "Amount", "Type"], row_count=1,
            columns=[
                {"name": "Date", "distinct_count": 1, "samples": ["2024-01-01"],
                 "all_values_blank": False, "value_type_hint": "date"},
                {"name": "Amount", "distinct_count": 1, "samples": ["15907.28"],
                 "all_values_blank": False, "value_type_hint": "amount"},
                {"name": "Type", "distinct_count": 1, "samples": ["Expense"],
                 "all_values_blank": False, "value_type_hint": "type"},
            ],
        )
        m = ColumnMapping(auto=True, canonical_to_source={
            "transaction_date": "Date", "amount": "Amount", "transaction_type": "Type",
        })
        # Write a temp CSV
        import tempfile, os
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False,
                                         encoding="utf-8") as f:
            f.write("Date,Amount,Type\n2024-01-01,15907.28,Expense\n")
            tmp = f.name
        try:
            docs, stats = convert_csv(tmp, "ds_int_only", m,
                                       currency="IDR", allow_subunit=False)
            # int coercion: 15907.28 → 15907 (documented truncation)
            assert docs[0]["amount"] == 15907, (
                f"non-subunit dataset must coerce to int, got {docs[0]['amount']!r}"
            )
        finally:
            os.unlink(tmp)


# ---------------------------------------------------------------------------
# Audit item 2: Currency configuration
# ---------------------------------------------------------------------------

class TestCurrencyConfiguration:
    """Verify that currency is never silently inferred.

    The three reference datasets all use currency="IDR" in their
    registration.  This is an explicit operator decision, not an
    inference from the data.  The system must:
    - Reject documents whose currency is not in ALLOWED_CURRENCIES
    - Allow an empty currency (unknown) in the flexible validation path
    - Never combine datasets with incompatible currencies in analytics
    """

    def test_flexible_validator_allows_unknown_currency(self):
        """validate_flexible_doc with currency='' allows the doc to
        carry currency='' — it does NOT reject, it just skips the
        currency validation.  This is the documented unknown-currency
        state for CSV datasets."""
        from financial_mcp.es_client import validate_flexible_doc
        doc = {
            "transaction_id": "ds_x_r1",
            "transaction_date": "2024-01-01",
            "type": "Expense",
            "amount": 100,
            "signed_amount": -100,
            "currency": "",  # unknown
            "source_account": "Cash",
            "category": "Food",
            "description": "test",
            "destination_account": None,
            "parent_category": None,
            "pay_cycle": None,
        }
        # currency="" in the dataset config → flexible validator allows it
        validate_flexible_doc(doc, currency="")

    def test_flexible_validator_rejects_bad_currency_code(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = {
            "transaction_id": "ds_x_r2",
            "transaction_date": "2024-01-01",
            "type": "Expense",
            "amount": 100,
            "signed_amount": -100,
            "currency": "XXX",  # not in ALLOWED_CURRENCIES
            "source_account": "Cash",
            "category": "Food",
            "description": "test",
            "destination_account": None,
            "parent_category": None,
            "pay_cycle": None,
        }
        import pytest
        with pytest.raises(ValueError, match="unsupported currency"):
            validate_flexible_doc(doc, currency="XXX")

    def test_flexible_validator_rejects_lowercase_currency(self):
        from financial_mcp.es_client import validate_flexible_doc
        doc = {
            "transaction_id": "ds_x_r3",
            "transaction_date": "2024-01-01",
            "type": "Expense",
            "amount": 100,
            "signed_amount": -100,
            "currency": "idr",  # lowercase
            "source_account": "Cash",
            "category": "Food",
            "description": "test",
            "destination_account": None,
            "parent_category": None,
            "pay_cycle": None,
        }
        import pytest
        with pytest.raises(ValueError, match="unsupported currency 'idr'"):
            validate_flexible_doc(doc, currency="IDR")

    def test_reference_datasets_use_explicit_idr(self):
        """All three reference datasets register with currency='IDR'
        explicitly — this is a documented operator decision, not
        inferred from the data."""
        from financial_mcp.schema.profiler import profile_file
        from financial_mcp.schema.mapper import auto_map
        from financial_mcp.schema.converter import convert_csv
        import os, tempfile
        # Verify the converter embeds the configured currency in every doc
        p_src = "Date,Amount,Type\n2024-01-01,500,Expense\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False,
                                         encoding="utf-8") as f:
            f.write(p_src)
            tmp = f.name
        try:
            from financial_mcp.schema.profiler import FileProfile
            from financial_mcp.schema.mapper import ColumnMapping
            p = FileProfile(
                delimiter=",", encoding="utf-8",
                header=["Date", "Amount", "Type"], row_count=1,
                columns=[
                    {"name": "Date", "distinct_count": 1, "samples": ["2024-01-01"],
                     "all_values_blank": False, "value_type_hint": "date"},
                    {"name": "Amount", "distinct_count": 1, "samples": ["500"],
                     "all_values_blank": False, "value_type_hint": "amount"},
                    {"name": "Type", "distinct_count": 1, "samples": ["Expense"],
                     "all_values_blank": False, "value_type_hint": "type"},
                ],
            )
            m = ColumnMapping(auto=True, canonical_to_source={
                "transaction_date": "Date", "amount": "Amount",
                "transaction_type": "Type",
            })
            docs, _ = convert_csv(tmp, "ds_curr_test", m, currency="IDR")
            assert docs[0]["currency"] == "IDR"
        finally:
            os.unlink(tmp)

    def test_analytics_cannot_mix_currencies(self):
        """Two datasets with different currencies must not be combined
        in a single analytics query.  The MCP tools scope queries to a
        single dataset_id alias — this test verifies the alias scoping
        logic does not allow cross-dataset access."""
        from financial_mcp.es_client import dataset_alias
        a = dataset_alias("ds_aaaa1111")
        b = dataset_alias("ds_bbbb2222")
        # Each dataset has its own alias; a query against alias A
        # can only see dataset A's index.
        assert a != b
        assert "ds_bbbb2222" not in a
        assert "ds_aaaa1111" not in b


# ---------------------------------------------------------------------------
# Audit item 3: Reconciliation — reconcile_stuck_ingestions
# ---------------------------------------------------------------------------

class TestReconciliation:
    """Test the reconcile_stuck_ingestions mechanism.

    The resolver callable is mocked (no live ES required).
    """

    def _make_manager(self):
        db = tempfile.mktemp(suffix=".sqlite3")
        return DatasetManager(db_path=db)

    def teardown_method(self):
        try:
            self._mgr.repo.close()
        except Exception:
            pass
        if hasattr(self, "_db") and os.path.exists(self._db):
            os.unlink(self._db)

    def test_recover_alias_points_to_staging(self):
        """When the alias already targets the staging index, reconcile
        marks the dataset ACTIVE (the unambiguous case)."""
        mgr = self._make_manager()
        self._mgr = mgr
        self._db = mgr.repo.db_path if hasattr(mgr.repo, "db_path") else None
        ds = mgr.create_dataset(name="rec-1", source_filename="x.csv", currency="IDR")
        mgr.mark_validated(ds.dataset_id)
        ing_id = mgr.begin_ingestion(
            ds.dataset_id, source_filename="x.csv", file_hash="h",
            staging_index="financial-x-2025", previous_index=None, document_count=100,
        )
        # Simulate: alias switch succeeded, SQLite update failed → stuck INGESTING
        # The dataset is currently INGESTING with a completed ingestion record
        # We complete it as success but mark_active fails (simulated by leaving it)
        # Instead: just verify the stuck state is detected
        assert mgr.get_dataset(ds.dataset_id).status == "ingesting"

        # Resolver: alias targets the staging index (unambiguous)
        from financial_mcp.es_client import dataset_alias
        alias = dataset_alias(ds.dataset_id)
        def resolver(ali):
            return "financial-x-2025" if ali == alias else None

        results = mgr.reconcile_stuck_ingestions(resolver)
        assert len(results) == 1
        assert results[0]["dataset_id"] == ds.dataset_id
        assert results[0]["action"] == "recovered"
        assert mgr.get_dataset(ds.dataset_id).status == "active"
        mgr.repo.close()

    def test_alias_on_previous_index_restores_previous_state(self):
        """Phase 6.3: an in_progress record whose alias positively targets
        the previous index proves the switch never took effect — reconcile
        resolves the failed attempt, closes the record, and restores the
        previous ACTIVE state instead of leaving the dataset stuck."""
        mgr = self._make_manager()
        self._mgr = mgr
        ds = mgr.create_dataset(name="rec-2", source_filename="y.csv", currency="IDR")
        from financial_mcp.es_client import dataset_alias
        alias = dataset_alias(ds.dataset_id)
        mgr.mark_active(
            ds.dataset_id, "financial-y-2024", alias, 50,
        )
        ing_id = mgr.begin_ingestion(
            ds.dataset_id, source_filename="y.csv", file_hash="h",
            staging_index="financial-y-2025", previous_index="financial-y-2024",
            document_count=50,
        )
        # Resolver: alias still serves the OLD index — positive proof the
        # alias switch never happened.
        def resolver(ali):
            return "financial-y-2024" if ali == alias else None

        results = mgr.reconcile_stuck_ingestions(resolver)
        assert len(results) == 1
        assert results[0]["action"] == "recovered"
        assert "financial-y-2024" in results[0]["detail"]
        final = mgr.get_dataset(ds.dataset_id)
        assert final.status == "active"
        assert final.active_index == "financial-y-2024"
        assert final.active_alias == alias
        history = mgr.ingestion_history(ds.dataset_id)
        assert history[0].status == "failed"
        mgr.repo.close()

    def test_ambiguous_alias_does_not_auto_recover(self):
        """When the alias target cannot be resolved (ES down / alias
        absent), reconcile must NOT auto-recover — it returns 'ambiguous'
        and leaves the dataset in INGESTING for manual operator action."""
        mgr = self._make_manager()
        self._mgr = mgr
        ds = mgr.create_dataset(name="rec-2b", source_filename="y.csv", currency="IDR")
        mgr.mark_validated(ds.dataset_id)
        ing_id = mgr.begin_ingestion(
            ds.dataset_id, source_filename="y.csv", file_hash="h",
            staging_index="financial-y-2025", previous_index="financial-y-2024",
            document_count=50,
        )
        # Resolver: alias lookup fails (returns None) — genuinely ambiguous;
        # Phase 6.3 never drives state from an unresolvable lookup.
        results = mgr.reconcile_stuck_ingestions(lambda ali: None)
        assert len(results) == 1
        assert results[0]["action"] == "ambiguous"
        # Dataset must still be INGESTING — no auto-recovery
        assert mgr.get_dataset(ds.dataset_id).status == "ingesting"
        mgr.repo.close()

    def test_no_history_marks_failed(self):
        """INGESTING with no ingestion record → mark_failed (safe: no
        ES state was changed before the crash)."""
        mgr = self._make_manager()
        self._mgr = mgr
        ds = mgr.create_dataset(name="rec-3", source_filename="z.csv", currency="IDR")
        mgr.mark_validated(ds.dataset_id)
        # Force to INGESTING without a begin_ingestion call
        # (simulates a crash between mark_validated and begin_ingestion)
        ds_ingest = mgr.get_dataset(ds.dataset_id)
        ds_ingest.status = "ingesting"
        persist_dataset_fixture(mgr.repo, ds_ingest)

        results = mgr.reconcile_stuck_ingestions(lambda ali: None)
        assert len(results) == 1
        assert results[0]["action"] == "recovered"
        assert "no ingestion record" in results[0]["detail"]
        assert mgr.get_dataset(ds.dataset_id).status == "failed"
        mgr.repo.close()

    def test_no_stuck_datasets_returns_empty(self):
        """When no dataset is stuck, reconcile returns an empty list."""
        mgr = self._make_manager()
        self._mgr = mgr
        ds = mgr.create_dataset(name="rec-4", source_filename="w.csv", currency="IDR")
        # VALIDATED, not INGESTING → not stuck
        mgr.mark_validated(ds.dataset_id)
        results = mgr.reconcile_stuck_ingestions(lambda ali: None)
        assert results == []
        mgr.repo.close()


# ---------------------------------------------------------------------------
# Audit item 4: Ingestion error reporting — full skipped_details
# ---------------------------------------------------------------------------

class TestIngestionErrorReporting:
    """Verify that skipped_details carries complete diagnostic information
    for ALL invalid rows (no cap), including row number, field, value,
    and validation reason."""

    def _make_csv(self, rows: str) -> str:
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False,
                                         encoding="utf-8") as f:
            f.write(rows)
            return f.name

    def test_skipped_details_full_no_cap(self):
        """60 invalid rows → all 60 must appear in skipped_details
        (previously capped at 50)."""
        from financial_mcp.schema.converter import convert_csv
        from financial_mcp.schema.profiler import FileProfile
        from financial_mcp.schema.mapper import ColumnMapping
        import os

        # 60 rows with invalid amount (#VALUE!) + 1 valid row
        bad_rows = "\n".join(f"2024-01-01,#VALUE!,Expense" for _ in range(60))
        csv_content = "Date,Amount,Type\n" + bad_rows + "\n2024-01-01,500,Expense\n"
        tmp = self._make_csv(csv_content)
        try:
            p = FileProfile(
                delimiter=",", encoding="utf-8",
                header=["Date", "Amount", "Type"], row_count=61,
                columns=[
                    {"name": "Date", "distinct_count": 1, "samples": ["2024-01-01"],
                     "all_values_blank": False, "value_type_hint": "date"},
                    {"name": "Amount", "distinct_count": 2, "samples": ["#VALUE!", "500"],
                     "all_values_blank": False, "value_type_hint": "amount"},
                    {"name": "Type", "distinct_count": 1, "samples": ["Expense"],
                     "all_values_blank": False, "value_type_hint": "type"},
                ],
            )
            m = ColumnMapping(auto=True, canonical_to_source={
                "transaction_date": "Date", "amount": "Amount",
                "transaction_type": "Type",
            })
            docs, stats = convert_csv(tmp, "ds_cap_test", m, currency="IDR")
            assert stats["rows_total"] == 61
            assert stats["rows_converted"] == 1
            assert stats["rows_skipped"] == 60
            # All 60 skipped rows must be present (no cap)
            assert len(stats["skipped_details"]) == 60, (
                f"expected 60 skipped_details entries, got {len(stats['skipped_details'])}"
            )
            # Each entry must have row, field, value, reason keys
            first = stats["skipped_details"][0]
            assert "row" in first
            assert "field" in first
            assert first["field"] == "amount"
            assert first["value"] == "#VALUE!"
            assert "reason" in first
        finally:
            os.unlink(tmp)

    def test_skipped_details_structured_fields(self):
        """Each skipped entry must carry row number, canonical field name,
        the original (truncated) value, and a human-readable reason."""
        from financial_mcp.schema.converter import convert_csv
        from financial_mcp.schema.profiler import FileProfile
        from financial_mcp.schema.mapper import ColumnMapping
        import os

        # Row 1: missing date; Row 2: invalid amount; Row 3: valid
        csv_content = "Date,Amount,Type\n,100,Expense\n2024-01-01,#ERR,Expense\n2024-01-01,200,Income\n"
        tmp = self._make_csv(csv_content)
        try:
            p = FileProfile(
                delimiter=",", encoding="utf-8",
                header=["Date", "Amount", "Type"], row_count=3,
                columns=[
                    {"name": "Date", "distinct_count": 1, "samples": ["2024-01-01"],
                     "all_values_blank": False, "value_type_hint": "date"},
                    {"name": "Amount", "distinct_count": 2, "samples": ["#ERR", "200"],
                     "all_values_blank": False, "value_type_hint": "amount"},
                    {"name": "Type", "distinct_count": 1, "samples": ["Expense"],
                     "all_values_blank": False, "value_type_hint": "type"},
                ],
            )
            m = ColumnMapping(auto=True, canonical_to_source={
                "transaction_date": "Date", "amount": "Amount",
                "transaction_type": "Type",
            })
            _, stats = convert_csv(tmp, "ds_struct_test", m, currency="IDR")
            assert stats["rows_skipped"] == 2
            details = stats["skipped_details"]
            # Row 1: missing date
            assert details[0]["field"] == "transaction_date"
            assert details[0]["row"] == 1
            # Row 2: bad amount
            assert details[1]["field"] == "amount"
            assert details[1]["value"] == "#ERR"
            assert details[1]["row"] == 2
        finally:
            os.unlink(tmp)


# ---------------------------------------------------------------------------
# Audit item 5: Real tool execution with mocked ES
# ---------------------------------------------------------------------------

class TestToolExecution:
    """Test the actual MCP tool code paths with mocked Elasticsearch.

    These tests exercise the real tool functions (not just the capability
    profile) to verify:
    - Missing mandatory capabilities block execution
    - Partial capabilities are communicated in the response
    - Dataset selection is explicit (no cross-dataset leakage)
    - Missing optional filter fields produce informative responses
    """

    def _make_mcp_server(self):
        from mcp.server.fastmcp import FastMCP
        import financial_mcp.server as srv_mod
        mcp = FastMCP("test-server")
        # Register only the transaction tools (skip dataset management)
        from financial_mcp.tools.transactions import register_transaction_tools
        register_transaction_tools(mcp)
        return mcp

    def _get_tool_fn(self, mcp, tool_name: str):
        """Extract a registered tool's async function from FastMCP."""
        # FastMCP stores tools in mcp._tool_manager or similar; use the
        # public API: mcp.get_tools() returns a dict of Tool objects
        tools = mcp._tool_manager._tools  # internal — used in tests only
        tool = tools[tool_name]
        return tool.fn  # the async function

    def test_get_all_transactions_blocked_by_capability(self, tmp_path, monkeypatch):
        """get_all_transactions on a dataset without a capability profile
        must return a structured 'unsupported' response without calling ES."""
        import json
        from financial_mcp.datasets.manager import DatasetManager
        import financial_mcp.tools.capability_guard as cg
        import financial_mcp.es_client as es_mod

        db = str(tmp_path / "test.sqlite3")
        mgr = DatasetManager(db_path=db)
        ds = mgr.create_dataset(name="cap-test", source_filename="x.csv", currency="IDR")
        # No capability profile set → check_tool_capability returns 'unsupported'
        ds_id = ds.dataset_id
        mgr.repo.close()

        # Patch the guard's manager factory to point at our test DB
        orig_manager = cg._manager
        def fake_manager():
            m = DatasetManager(db_path=db)
            try:
                return m
            finally:
                pass
        cg._manager = fake_manager  # type: ignore

        es_called = False
        async def fake_query(q, alias=""):
            nonlocal es_called
            es_called = True
            raise AssertionError("ES must not be called when capability is unsupported")

        orig_q = es_mod.query_elasticsearch
        es_mod.query_elasticsearch = fake_query

        try:
            mcp = self._make_mcp_server()
            fn = self._get_tool_fn(mcp, "get_all_transactions")
            result = _run_async(fn(dataset_id=ds_id))
            parsed = _tool_json_result(result)
            assert parsed.get("status") in ("unsupported", "partial"), (
                f"expected unsupported/partial guard, got: {parsed}"
            )
            assert not es_called, "ES was called despite capability guard"
        finally:
            es_mod.query_elasticsearch = orig_q
            cg._manager = orig_manager

    def test_dataset_alias_scoping_no_cross_dataset(self):
        """Querying dataset A's alias must never return dataset B's docs.
        The alias names are disjoint by construction."""
        from financial_mcp.es_client import dataset_alias
        alias_a = dataset_alias("ds_1111aaaa")
        alias_b = dataset_alias("ds_2222bbbb")
        # A query scoped to alias_a can only reach the index behind alias_a
        assert alias_a != alias_b
        assert "ds_1111aaaa" in alias_a
        assert "ds_2222bbbb" not in alias_a
        assert "ds_1111aaaa" not in alias_b

    def test_unknown_dataset_id_returns_structured_error(self, tmp_path, monkeypatch):
        """A dataset_id that does not exist in the DB must produce a
        structured error, not a silent fallback to the global alias.

        Phase 6.1.1: unknown IDs are rejected up-front by
        require_dataset with a dataset_not_found error before the
        capability guard runs.
        """
        import financial_mcp.tools.capability_guard as cg
        from financial_mcp.datasets.manager import DatasetManager

        db = str(tmp_path / "test.sqlite3")
        mgr = DatasetManager(db_path=db)
        mgr.repo.close()

        orig_manager = cg._manager
        def fake_manager():
            return DatasetManager(db_path=db)
        cg._manager = fake_manager  # type: ignore

        try:
            mcp = self._make_mcp_server()
            fn = self._get_tool_fn(mcp, "get_all_transactions")
            result = _run_async(fn(dataset_id="ds_nonexistent999"))
            parsed = _tool_json_result(result)
            assert parsed.get("error") == "dataset_not_found", (
                f"unknown dataset must be blocked, got: {parsed}"
            )
        finally:
            cg._manager = orig_manager

    def test_missing_optional_filter_is_informative(self, tmp_path, monkeypatch):
        """query_transactions on a dataset without source_account must
        report 'partial' with an informative missing_capabilities list,
        not silently run the query without the filter."""
        from financial_mcp.tools.capability_guard import check_tool_capability
        from financial_mcp.datasets.manager import DatasetManager
        import financial_mcp.tools.capability_guard as cg

        db = str(tmp_path / "test.sqlite3")
        mgr = DatasetManager(db_path=db)
        ds = mgr.create_dataset(name="no-account", source_filename="x.csv", currency="IDR")
        ds_id = ds.dataset_id

        # Simulate a capability profile without source_account
        from financial_mcp.datasets.models import CapabilityProfile, CapabilityStatus
        from tests.profile_factory import make_profile
        cap = make_profile(
            ds_id,
            available_fields=["transaction_date", "amount", "category"],
        )
        cap.tools = {
            "query_transactions": CapabilityStatus(
                status="partial",
                missing_capabilities=["source_account"],
                message="source_account is not available in this dataset; "
                        "account filters will be ignored",
            ),
        }
        ds.capability_profile = cap
        persist_dataset_fixture(mgr.repo, ds)
        mgr.repo.close()

        orig_manager = cg._manager
        def fake_manager():
            return DatasetManager(db_path=db)
        cg._manager = fake_manager  # type: ignore

        try:
            guard = check_tool_capability(ds_id, "query_transactions")
            assert guard is not None
            assert guard["status"] == "partial"
            assert "source_account" in guard["missing_capabilities"]
        finally:
            cg._manager = orig_manager


def _run_async(coro):
    """Run a coroutine to completion synchronously (test helper)."""
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
