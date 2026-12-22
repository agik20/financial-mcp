"""Tests for scripts/register_bc_only.py — dry-run read-only guarantee
(D1) and ACTIVE-skip idempotency (D3), plus Dataset A isolation.

All tests use temporary SQLite databases and fake ES functions; nothing
ever connects to a live Elasticsearch cluster.
"""

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import DatasetStatus, CapabilityProfile

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "register_bc_only.py"

# Canonical mapping/capability fixtures (field-level shape mirrors the
# real files; values are synthetic).
B_MAPPING = {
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
C_MAPPING = {
    "source_to_canonical": {
        "ID": "transaction_id", "Date": "transaction_date",
        "Category": "category", "Type": "transaction_type",
        "Amount": "amount", "Signed Amount": "signed_amount",
        "Detail Transaction": "description", "Pay Cycle": "pay_cycle",
    },
    "canonical_to_source": {
        "transaction_id": "ID", "transaction_date": "Date",
        "category": "Category", "transaction_type": "Type",
        "amount": "Amount", "signed_amount": "Signed Amount",
        "description": "Detail Transaction", "pay_cycle": "Pay Cycle",
    },
    "issues": [],
    "auto": True,
}


def _load_rb():
    spec = importlib.util.spec_from_file_location("register_bc_only", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cap(dataset_id: str) -> CapabilityProfile:
    return CapabilityProfile(
        dataset_id=dataset_id,
        available_fields=["transaction_date", "amount"],
        missing_fields=["category"],
        tools={}, prompts={},
        computed_at="2026-01-01T00:00:00Z",
    )


def _active_dataset(mgr, fname, mapping, doc_count=1200, allow_subunit=True):
    """Create a dataset in ACTIVE state with the given metadata."""
    ds = mgr.create_dataset(
        name=fname, source_filename=fname, currency="IDR",
        allow_subunit=allow_subunit,
    )
    mgr.mark_validated(ds.dataset_id)
    ing = mgr.begin_ingestion(
        ds.dataset_id, fname, "h", "stg-x", None, 0,
    )
    mgr.complete_ingestion(
        ds.dataset_id, ing, True,
        active_index=f"financial-{ds.dataset_id}-20261222-000000",
        active_alias=f"financial-{ds.dataset_id}-active",
        doc_count=doc_count,
    )
    ds = mgr.get_dataset(ds.dataset_id)
    ds.column_mapping = mapping
    ds.capability_profile = _cap(ds.dataset_id)
    mgr.update_dataset(ds)
    return ds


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
def rb():
    return _load_rb()


@pytest.fixture
def patch_ingest(monkeypatch, rb):
    """Patch the ES pipeline functions so no real ES work can happen,
    and count manager write calls.

    Patches target the *module* attributes that
    ``scripts/register_bc_only.py`` binds at call time
    (``_refresh_metadata`` imports ``profile_file`` etc. inside the
    function), so the fakes intercept every call regardless of import
    order.  ``ingest_one`` is replaced with a stub that records the call
    and returns True, so the ES pipeline (``ingest_dataset_csv``) never
    runs in these tests.
    """
    import financial_mcp.schema.profiler as prof
    import financial_mcp.schema.mapper as mapper
    import financial_mcp.schema.capability as capab
    import financial_mcp.ingest as ingest
    import financial_mcp.datasets.manager as mgr_mod

    def fake_profile(path, max_sample_rows=200):
        return object()

    def fake_auto_map(profile):
        m = mapper.ColumnMapping()
        m.auto = True
        return m

    def fake_compute_profile(dataset_id, profile, mapping,
                             allow_subunit=False, signed_coverage=None):
        return _cap(dataset_id)

    calls = {"begin": 0, "complete": 0, "ingest_one": 0}

    monkeypatch.setattr(prof, "profile_file", fake_profile)
    monkeypatch.setattr(mapper, "auto_map", fake_auto_map)
    monkeypatch.setattr(capab, "compute_profile", fake_compute_profile)
    monkeypatch.setattr(
        ingest, "ingest_dataset_csv",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("ingest_dataset_csv must not run in these tests")),
    )

    def fake_ingest_one(mgr, fname, ds, spec):
        calls["ingest_one"] += 1
        return True

    monkeypatch.setattr(rb, "ingest_one", fake_ingest_one)

    real_begin = mgr_mod.DatasetManager.begin_ingestion
    real_complete = mgr_mod.DatasetManager.complete_ingestion

    def spy_begin(self, *a, **k):
        calls["begin"] += 1
        return real_begin(self, *a, **k)

    def spy_complete(self, *a, **k):
        calls["complete"] += 1
        return real_complete(self, *a, **k)

    monkeypatch.setattr(mgr_mod.DatasetManager, "begin_ingestion", spy_begin)
    monkeypatch.setattr(mgr_mod.DatasetManager, "complete_ingestion", spy_complete)

    def reset():
        calls["begin"] = 0
        calls["complete"] = 0
        calls["ingest_one"] = 0

    calls["reset"] = reset
    return calls


# ---------------------------------------------------------------------------
# D1: dry-run is strictly read-only
# ---------------------------------------------------------------------------

class TestDryRunReadsOnly:
    def test_dry_run_absent_records_no_sqlite_write(self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        before = _sqlite_snapshot(path)
        out = rb.register(mgr, dry_run=True)
        after = _sqlite_snapshot(path)
        assert before == after
        assert out == {"Data_Finance_6_Bulan.csv": None,
                       "Financ - Transactions.csv": None}

    def test_dry_run_existing_validated_records_no_sqlite_write(
            self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        ds = mgr.create_dataset(name="B", source_filename="Data_Finance_6_Bulan.csv",
                                allow_subunit=True)
        mgr.mark_validated(ds.dataset_id)
        before = _sqlite_snapshot(path)
        out = rb.register(mgr, dry_run=True)
        after = _sqlite_snapshot(path)
        assert before == after
        assert out["Data_Finance_6_Bulan.csv"].dataset_id == ds.dataset_id

    def test_dry_run_active_record_no_sqlite_write(self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        _active_dataset(mgr, "Data_Finance_6_Bulan.csv", B_MAPPING)
        before = _sqlite_snapshot(path)
        out = rb.register(mgr, dry_run=True)
        after = _sqlite_snapshot(path)
        assert before == after
        assert out["Data_Finance_6_Bulan.csv"] is None

    def test_dry_run_failed_record_no_sqlite_write(self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        ds = mgr.create_dataset(name="B", source_filename="Data_Finance_6_Bulan.csv")
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "Data_Finance_6_Bulan.csv",
                                  "h", "", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, False, error="boom")
        patch_ingest["reset"]()
        before = _sqlite_snapshot(path)
        out = rb.register(mgr, dry_run=True)
        after = _sqlite_snapshot(path)
        assert before == after
        # FAILED record is returned (would be resumed on a real run)
        assert out["Data_Finance_6_Bulan.csv"].status == DatasetStatus.FAILED

    def test_dry_run_no_history_or_es_functions(self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        _active_dataset(mgr, "Data_Finance_6_Bulan.csv", B_MAPPING)
        patch_ingest["reset"]()
        rb.register(mgr, dry_run=True)
        rb.register(mgr, dry_run=True)
        assert patch_ingest["begin"] == 0
        assert patch_ingest["complete"] == 0


# ---------------------------------------------------------------------------
# D3: ACTIVE datasets are skipped
# ---------------------------------------------------------------------------

class TestActiveSkip:
    def test_both_active_main_no_ingestion(self, tmp_db, rb, patch_ingest,
                                           monkeypatch, capsys):
        mgr, path = tmp_db
        _active_dataset(mgr, "Data_Finance_6_Bulan.csv", B_MAPPING,
                        allow_subunit=True)
        _active_dataset(mgr, "Financ - Transactions.csv", C_MAPPING,
                        doc_count=1365, allow_subunit=False)
        patch_ingest["reset"]()
        monkeypatch.setattr("sys.argv", ["x", "--db-path", path])
        with pytest.raises(rb.IngestSkip):
            rb.main()
        assert patch_ingest["begin"] == 0
        assert patch_ingest["complete"] == 0
        out = capsys.readouterr().out
        assert "skipping ingestion" in out

    def test_b_active_c_failed_resumes_only_c(self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        _active_dataset(mgr, "Data_Finance_6_Bulan.csv", B_MAPPING,
                        allow_subunit=True)
        c = mgr.create_dataset(name="C", source_filename="Financ - Transactions.csv",
                               allow_subunit=False)
        mgr.mark_validated(c.dataset_id)
        ing = mgr.begin_ingestion(c.dataset_id, "Financ - Transactions.csv",
                                  "h", "", None, 0)
        mgr.complete_ingestion(c.dataset_id, ing, False, error="boom")
        patch_ingest["reset"]()
        before = _sqlite_snapshot(path)

        ids = rb.register(mgr, dry_run=False)
        assert ids["Data_Finance_6_Bulan.csv"] is None
        assert ids["Financ - Transactions.csv"].dataset_id == c.dataset_id
        after = _sqlite_snapshot(path)
        b_rows_before = [r for r in before["ingestion_history"]
                         if r["source_filename"] == "Data_Finance_6_Bulan.csv"]
        b_rows_after = [r for r in after["ingestion_history"]
                        if r["source_filename"] == "Data_Finance_6_Bulan.csv"]
        assert b_rows_before == b_rows_after
        assert patch_ingest["begin"] == 0
        assert patch_ingest["complete"] == 0

    def test_b_active_c_validated_ingests_only_c(
            self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        _active_dataset(mgr, "Data_Finance_6_Bulan.csv", B_MAPPING,
                        allow_subunit=True)
        c = mgr.create_dataset(name="C", source_filename="Financ - Transactions.csv",
                               allow_subunit=False)
        mgr.mark_validated(c.dataset_id)
        patch_ingest["reset"]()
        ids = rb.register(mgr, dry_run=False)
        assert ids["Data_Finance_6_Bulan.csv"] is None
        assert ids["Financ - Transactions.csv"].dataset_id == c.dataset_id

    def test_absent_b_active_c_registers_only_b(self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        _active_dataset(mgr, "Financ - Transactions.csv", C_MAPPING,
                        doc_count=1365, allow_subunit=False)
        patch_ingest["reset"]()
        ids = rb.register(mgr, dry_run=False)
        assert ids["Data_Finance_6_Bulan.csv"] is not None
        assert ids["Data_Finance_6_Bulan.csv"].status == DatasetStatus.VALIDATED
        assert ids["Financ - Transactions.csv"] is None

    def test_active_missing_mapping_stops_with_diagnostic(
            self, tmp_db, rb, patch_ingest, monkeypatch):
        mgr, path = tmp_db
        ds = mgr.create_dataset(name="B", source_filename="Data_Finance_6_Bulan.csv",
                                allow_subunit=True)
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "Data_Finance_6_Bulan.csv",
                                  "h", "", None, 0)
        mgr.complete_ingestion(
            ds.dataset_id, ing, True,
            active_index=f"financial-{ds.dataset_id}-20261222-000000",
            active_alias=f"financial-{ds.dataset_id}-active",
            doc_count=1200,
        )
        ds2 = mgr.get_dataset(ds.dataset_id)
        ds2.capability_profile = _cap(ds2.dataset_id)
        mgr.update_dataset(ds2)
        patch_ingest["reset"]()

        monkeypatch.setattr("sys.argv", ["x", "--db-path", path])
        with pytest.raises(RuntimeError, match="ACTIVE but inconsistent"):
            rb.main()
        hist = mgr.ingestion_history(ds.dataset_id)
        assert len(hist) == 1
        assert hist[0].status == "completed"
        assert patch_ingest["begin"] == 0

    def test_active_wrong_allow_subunit_stops(self, tmp_db, rb, patch_ingest,
                                               monkeypatch):
        mgr, path = tmp_db
        _active_dataset(mgr, "Data_Finance_6_Bulan.csv", B_MAPPING,
                        allow_subunit=False)  # spec requires True
        patch_ingest["reset"]()
        monkeypatch.setattr("sys.argv", ["x", "--db-path", path])
        with pytest.raises(RuntimeError, match="allow_subunit"):
            rb.main()
        assert patch_ingest["begin"] == 0

    def test_ingesting_dataset_not_touched(self, tmp_db, rb, patch_ingest):
        """INGESTING follows the existing recovery policy: register()
        must not mark it FAILED or start a duplicate ingestion."""
        mgr, path = tmp_db
        ds = mgr.create_dataset(name="B", source_filename="Data_Finance_6_Bulan.csv",
                                allow_subunit=True)
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "Data_Finance_6_Bulan.csv",
                                  "h", "stg-x", None, 0)
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.INGESTING
        patch_ingest["reset"]()

        ids = rb.register(mgr, dry_run=False)
        assert ids["Data_Finance_6_Bulan.csv"].dataset_id == ds.dataset_id
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.INGESTING
        assert patch_ingest["begin"] == 0


# ---------------------------------------------------------------------------
# Dataset A isolation
# ---------------------------------------------------------------------------

class TestDatasetAIsolation:
    def test_dataset_a_row_unchanged_by_full_register(
            self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        a = mgr.create_dataset(name="Daily Household Transactions",
                               source_filename="Daily Household Transactions.csv",
                               allow_subunit=False)
        mgr.mark_validated(a.dataset_id)
        ing = mgr.begin_ingestion(a.dataset_id,
                                  "Daily Household Transactions.csv", "h",
                                  "stg-a", None, 0)
        mgr.complete_ingestion(
            a.dataset_id, ing, True,
            active_index=f"financial-{a.dataset_id}-20261222-000000",
            active_alias=f"financial-{a.dataset_id}-active",
            doc_count=2414,
        )
        a = mgr.get_dataset(a.dataset_id)
        a.column_mapping = B_MAPPING
        a.capability_profile = _cap(a.dataset_id)
        mgr.update_dataset(a)
        patch_ingest["reset"]()

        before = _sqlite_snapshot(path)
        rb.register(mgr, dry_run=False)
        after = _sqlite_snapshot(path)

        a_before = [r for r in before["datasets"]
                    if r["source_filename"] == "Daily Household Transactions.csv"][0]
        a_after = [r for r in after["datasets"]
                   if r["source_filename"] == "Daily Household Transactions.csv"][0]
        assert a_before == a_after
        a_hist_before = [r for r in before["ingestion_history"]
                         if r["dataset_id"] == a_before["dataset_id"]]
        a_hist_after = [r for r in after["ingestion_history"]
                        if r["dataset_id"] == a_before["dataset_id"]]
        assert a_hist_before == a_hist_after
        assert patch_ingest["begin"] == 0
        assert patch_ingest["complete"] == 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
