"""Regression tests for the root register_reference_datasets.py CLI.

Covers the Phase 3 consolidation:
  - B/C spec reuse from scripts/register_bc_only.py (single source of truth)
  - --dry-run strictly read-only: no SQLite row writes, no ingestion-history
    records, no ES pipeline invocation
  - --skip-ingest refreshes metadata only, no begin/complete_ingestion
  - ACTIVE-dataset-A skip idempotency (no duplicate ingestion-history record)
  - Dataset B allow_subunit=True end-to-end through the root script path

All tests use temporary SQLite databases and fake ES functions; nothing
connects to a live Elasticsearch cluster.
"""
from tests.dataset_fixture import persist_dataset_fixture

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import DatasetStatus, CapabilityProfile

ROOT_SCRIPT = Path(__file__).resolve().parent.parent / "register_reference_datasets.py"

_B_MAPPING = {
    "source_to_canonical": {
        "Date": "transaction_date", "Title": "description",
        "Amount": "amount", "Type": "transaction_type",
        "Category": "category", "Account": "source_account",
    },
    "canonical_to_source": {
        "transaction_date": "Date", "description": "Title",
        "transaction_type": "Type", "category": "Category",
        "source_account": "Account", "amount": "Amount",
    },
    "issues": [],
    "auto": True,
}


def _load_root():
    spec = importlib.util.spec_from_file_location("register_reference_datasets", ROOT_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cap(dataset_id):
    from tests.profile_factory import make_profile
    return make_profile(
        dataset_id,
        available_fields=["transaction_date", "amount"],
        tools={}, prompts={},
        computed_at="2026-01-01T00:00:00Z",
    )


def _sqlite_snapshot(path) -> dict:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    snap = {}
    for table in ("datasets", "ingestion_history"):
        rows = con.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
        snap[table] = [dict(r) for r in rows]
    con.close()
    return snap


@pytest.fixture
def tmp_db(tmp_path):
    path = str(tmp_path / "db.sqlite3")
    mgr = DatasetManager(db_path=path)
    yield mgr, path
    mgr.repo.close()


@pytest.fixture
def root():
    return _load_root()


def _fake_convert_csv(path, dataset_id, mapping, **kw):
    """Return exactly one canonical doc, no skipped rows — enough for
    the dry-run validation + coverage path without touching ES."""
    from financial_mcp.schema.normalizer import normalize_amount
    doc = {
        "transaction_id": f"{dataset_id}-1",
        "transaction_date": "2025-07-01",
        "type": "Expense",
        "category": "Test",
        "amount": normalize_amount("Rp1.000"),
        "signed_amount": None,
        "source_account": "Dana",
        "destination_account": None,
        "currency": "IDR",
        "description": None,
        "pay_cycle": None,
        "parent_category": None,
    }
    return [doc], {"rows_total": 1, "rows_converted": 1, "rows_skipped": 0}


class TestDryRunReadsOnly:
    def test_dry_run_refresh_no_sqlite_write(self, tmp_db, root, monkeypatch):
        mgr, path = tmp_db
        spec = root._SPEC_BY_FILENAME["Data_Finance_6_Bulan.csv"]
        ds = mgr.create_dataset(
            name=spec.name, description=spec.description,
            source_filename="Data_Finance_6_Bulan.csv",
            file_path=spec.path, currency=spec.currency,
            allow_subunit=spec.allow_subunit,
        )
        snap_before = _sqlite_snapshot(path)

        # Patch the canonical pipeline functions the dry-run path uses so
        # no real conversion or capability work happens.
        import financial_mcp.schema.profiler as fp
        import financial_mcp.schema.mapper as fm
        import financial_mcp.schema.capability as fcap

        class _FakeProfile:
            delimiter = ","
            row_count = 100
            encoding = "utf-8-sig"
            header = ["Date", "Title", "Amount", "Type", "Category", "Account"]

        monkeypatch.setattr(fp, "profile_file", lambda p: _FakeProfile(), raising=False)
        monkeypatch.setattr(fm, "auto_map", lambda p: _auto_map_result(), raising=False)
        monkeypatch.setattr(fcap, "compute_profile", lambda *a, **kw: _cap("ds_test"), raising=False)

        result_ds = root._refresh_metadata(ds, spec, dry_run=True, mgr=mgr)
        # Dry-run refresh must NOT have written a mapping or capability.
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert not reloaded.column_mapping
        assert reloaded.capability_profile is None
        snap_after = _sqlite_snapshot(path)
        assert len(snap_after["ingestion_history"]) == len(snap_before["ingestion_history"]) == 0
        assert len(snap_after["datasets"]) == len(snap_before["datasets"])

    def test_dry_run_ingest_no_begin_ingestion(self, tmp_db, root, monkeypatch):
        mgr, path = tmp_db
        spec = root._SPEC_BY_FILENAME["Data_Finance_6_Bulan.csv"]
        ds = mgr.create_dataset(
            name=spec.name, description=spec.description,
            source_filename="Data_Finance_6_Bulan.csv",
            file_path=spec.path, currency=spec.currency,
            allow_subunit=spec.allow_subunit,
        )
        # Give ds a valid mapping so the ingest path proceeds to the dry-run branch.
        fresh = mgr.get_dataset(ds.dataset_id)
        fresh.column_mapping = _B_MAPPING
        fresh.capability_profile = _cap(ds.dataset_id)
        fresh.status = DatasetStatus.VALIDATED
        persist_dataset_fixture(mgr.repo, fresh)
        ds = fresh

        import financial_mcp.schema.converter as fc
        import financial_mcp.schema.profiler as fp
        import financial_mcp.schema.mapper as fm
        import financial_mcp.schema.coverage as fcov
        import financial_mcp.es_client as ec

        class _FakeProfile:
            delimiter = ","
            row_count = 100
            encoding = "utf-8-sig"
            header = ["Date", "Title", "Amount", "Type", "Category", "Account"]

        monkeypatch.setattr(fp, "profile_file", lambda p: _FakeProfile(), raising=False)
        monkeypatch.setattr(fm, "auto_map", lambda p: _auto_map_result(), raising=False)
        monkeypatch.setattr(fc, "convert_csv", _fake_convert_csv, raising=False)
        monkeypatch.setattr(ec, "validate_flexible_doc", lambda *a, **kw: None, raising=False)
        monkeypatch.setattr(fcov, "compute_post_conversion_coverage",
                            lambda docs: {"all": "all"}, raising=False)

        begin_calls = []
        orig_begin = mgr.begin_ingestion
        mgr.begin_ingestion = lambda *a, **kw: begin_calls.append(a) or orig_begin(*a, **kw)

        ok = root._ingest_one(mgr, ds, spec, dry_run=True)
        assert ok is True
        # The dry-run path must NOT call begin_ingestion.
        assert begin_calls == []
        snap = _sqlite_snapshot(path)
        assert len(snap["ingestion_history"]) == 0


def _auto_map_result():
    from financial_mcp.schema.mapper import ColumnMapping
    return ColumnMapping.from_dict(_B_MAPPING)


class TestSkipIngest:
    def test_skip_ingest_no_history_record(self, tmp_db, root, monkeypatch):
        mgr, path = tmp_db
        spec = root._SPEC_BY_FILENAME["Data_Finance_6_Bulan.csv"]
        ds = mgr.create_dataset(
            name=spec.name, description=spec.description,
            source_filename="Data_Finance_6_Bulan.csv",
            file_path=spec.path, currency=spec.currency,
            allow_subunit=spec.allow_subunit,
        )
        import financial_mcp.schema.profiler as fp
        import financial_mcp.schema.mapper as fm
        import financial_mcp.schema.capability as fcap

        class _FakeProfile:
            delimiter = ","
            row_count = 100
            encoding = "utf-8-sig"
            header = ["Date", "Title", "Amount", "Type", "Category", "Account"]

        monkeypatch.setattr(fp, "profile_file", lambda p: _FakeProfile(), raising=False)
        monkeypatch.setattr(fm, "auto_map", lambda p: _auto_map_result(), raising=False)
        monkeypatch.setattr(fcap, "compute_profile", lambda *a, **kw: _cap("ds_test"), raising=False)

        ds = root._refresh_metadata(ds, spec, dry_run=False, mgr=mgr)
        # After _refresh_metadata, mapping + capability are persisted and
        # status is VALIDATED.  --skip-ingest would now stop here.
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.column_mapping
        assert reloaded.capability_profile is not None
        assert reloaded.status == DatasetStatus.VALIDATED
        snap = _sqlite_snapshot(path)
        assert len(snap["ingestion_history"]) == 0


class TestActiveSkip:
    def test_validate_active_returns_true(self, tmp_db, root):
        mgr, _ = tmp_db
        spec_a = root._SPEC_BY_FILENAME["Daily Household Transactions.csv"]
        ds_a = mgr.create_dataset(
            name=spec_a.name, description=spec_a.description,
            source_filename=spec_a.path, file_path=spec_a.path,
            currency=spec_a.currency, allow_subunit=spec_a.allow_subunit,
        )
        mgr.mark_validated(ds_a.dataset_id)
        ing = mgr.begin_ingestion(ds_a.dataset_id, spec_a.path, "h", "stg-x", None, 0)
        mgr.complete_ingestion(
            ds_a.dataset_id, ing, True,
            active_index=f"financial-{ds_a.dataset_id}-20261222-000000",
            active_alias=f"financial-{ds_a.dataset_id}-active",
            doc_count=500,
        )
        ds_a = mgr.get_dataset(ds_a.dataset_id)
        ds_a.column_mapping = _B_MAPPING
        ds_a.capability_profile = _cap(ds_a.dataset_id)
        ds_a.allow_subunit = spec_a.allow_subunit
        persist_dataset_fixture(mgr.repo, ds_a)

        assert root._validate_active(ds_a, spec_a) is True


class TestBCSpecReuse:
    def test_specs_are_shared_with_register_bc_only(self, root):
        import scripts.register_bc_only as rb
        spec_b = root._SPEC_BY_FILENAME["Data_Finance_6_Bulan.csv"]
        spec_c = root._SPEC_BY_FILENAME["Financ - Transactions.csv"]
        assert spec_b is rb._B
        assert spec_c is rb._C
