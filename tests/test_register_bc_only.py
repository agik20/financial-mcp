"""Tests for scripts/register_bc_only.py — dry-run read-only guarantee
(D1) and ACTIVE-skip idempotency (D3), plus Dataset A isolation.

All tests use temporary SQLite databases and fake ES functions; nothing
ever connects to a live Elasticsearch cluster.
"""
from tests.dataset_fixture import persist_dataset_fixture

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
    from tests.profile_factory import make_profile
    return make_profile(
        dataset_id,
        available_fields=["transaction_date", "amount"],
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
    persist_dataset_fixture(mgr.repo, ds)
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
        # Must be a *non-empty* mapping so ingest_one's guard passes —
        # an empty auto-mapping is the exact incident this test suite covers.
        return mapper.ColumnMapping.from_dict(B_MAPPING)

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
        persist_dataset_fixture(mgr.repo, ds2)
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
        persist_dataset_fixture(mgr.repo, a)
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


# ---------------------------------------------------------------------------
# F-064: metadata persistence survives mark_validated reload (incident fix)
# ---------------------------------------------------------------------------

class TestMetadataPersistence:
    """The 2026-12-22 incident: _refresh_metadata called mark_validated()
    then get_dataset(), which re-read the SQLite row *without* the
    in-memory mapping/profile just assigned, and update_dataset() then
    persisted the empty objects.  These tests verify the fixed path."""

    def test_new_dataset_gets_non_empty_mapping_and_capability(
            self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        ids = rb.register(mgr, dry_run=False)
        for fname in ("Data_Finance_6_Bulan.csv", "Financ - Transactions.csv"):
            ds = ids[fname]
            assert ds is not None
            db = mgr.get_dataset(ds.dataset_id)
            assert db.column_mapping, f"{fname}: column_mapping must not be empty"
            assert db.capability_profile is not None, (
                f"{fname}: capability_profile must not be null"
            )

    def test_metadata_survives_mark_validated_reload(
            self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        ds = mgr.create_dataset(name="B", source_filename="Data_Finance_6_Bulan.csv",
                                allow_subunit=True)
        rb._refresh_metadata(ds, "Data_Finance_6_Bulan.csv",
                              rb.DATASETS["Data_Finance_6_Bulan.csv"],
                              dry_run=False, mgr=mgr)
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.column_mapping, "column_mapping lost after VALIDATED update"
        assert reloaded.capability_profile is not None, "capability_profile lost"
        assert reloaded.status == DatasetStatus.VALIDATED

    def test_failed_dataset_recovery_preserves_metadata(
            self, tmp_db, rb, patch_ingest):
        mgr, path = tmp_db
        ds = mgr.create_dataset(name="B", source_filename="Data_Finance_6_Bulan.csv",
                                allow_subunit=True)
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(ds.dataset_id, "Data_Finance_6_Bulan.csv",
                                  "h", "", None, 0)
        mgr.complete_ingestion(ds.dataset_id, ing, False, error="simulated")
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.FAILED

        ds_failed = mgr.get_dataset(ds.dataset_id)
        rb._refresh_metadata(ds_failed, "Data_Finance_6_Bulan.csv",
                              rb.DATASETS["Data_Finance_6_Bulan.csv"],
                              dry_run=False, mgr=mgr)
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.status == DatasetStatus.VALIDATED
        assert reloaded.column_mapping, "mapping lost on FAILED->VALIDATED"
        assert reloaded.capability_profile is not None


# ---------------------------------------------------------------------------
# F-064: empty ColumnMapping must not produce 0-converted rows
# ---------------------------------------------------------------------------

class TestEmptyMapping:
    def test_ingest_one_refuses_empty_mapping(
            self, tmp_db, rb, monkeypatch):
        """ingest_one must stop with a clear error, not hand an empty
        mapping to ingest_dataset_csv (which converted 0/1200 rows).

        No ``patch_ingest`` fixture: the real ``ingest_one`` guard is under
        test here — the stub in that fixture would swallow the exception.
        """
        import financial_mcp.ingest as fm_ingest
        mgr, path = tmp_db
        ds = mgr.create_dataset(name="B", source_filename="Data_Finance_6_Bulan.csv",
                                allow_subunit=True)
        mgr.mark_validated(ds.dataset_id)
        assert not mgr.get_dataset(ds.dataset_id).column_mapping
        called = {"n": 0}
        def fake_ingest(*a, **kw):
            called["n"] += 1
            raise AssertionError("ingest_dataset_csv must not be called")
        monkeypatch.setattr(fm_ingest, "ingest_dataset_csv", fake_ingest)
        spec = rb.DATASETS["Data_Finance_6_Bulan.csv"]
        with pytest.raises(RuntimeError, match="no persisted column_mapping"):
            rb.ingest_one(mgr, "Data_Finance_6_Bulan.csv",
                          mgr.get_dataset(ds.dataset_id), spec)
        assert called["n"] == 0

    def test_ingest_dataset_csv_empty_mapping_auto_maps(
            self, monkeypatch, tmp_db, reference_csv_paths):
        """The boundary: an empty ColumnMapping must trigger auto_map,
        never fall through to convert_csv with an empty mapping."""
        import financial_mcp.ingest as fm_ingest
        import financial_mcp.schema.mapper as mapper
        from financial_mcp.schema.mapper import ColumnMapping

        mgr, _path = tmp_db
        monkeypatch.setattr(fm_ingest, "_dataset_manager", lambda: mgr)

        real_auto_map = mapper.auto_map
        called = {"count": 0}
        def spy_auto_map(profile):
            called["count"] += 1
            return real_auto_map(profile)
        monkeypatch.setattr(mapper, "auto_map", spy_auto_map)

        result = fm_ingest.ingest_dataset_csv(
            str(reference_csv_paths["finance_b"]),
            "ds_test_empty_map",
            mapping=ColumnMapping(),
            currency="IDR",
            allow_subunit=True,
        )
        assert called["count"] >= 1, "auto_map was not called for empty mapping"
        assert result.error is not None and "not found" in result.error

    def test_valid_explicit_mapping_is_not_overridden(
            self, monkeypatch, tmp_db, reference_csv_paths):
        """A non-empty explicit mapping must reach convert_csv unchanged."""
        import financial_mcp.ingest as fm_ingest
        import financial_mcp.schema.mapper as mapper
        from financial_mcp.schema.mapper import ColumnMapping

        mgr, _path = tmp_db
        monkeypatch.setattr(fm_ingest, "_dataset_manager", lambda: mgr)
        called = {"auto_map": 0}
        real_auto_map = mapper.auto_map
        def spy_auto_map(profile):
            called["auto_map"] += 1
            return real_auto_map(profile)
        monkeypatch.setattr(mapper, "auto_map", spy_auto_map)

        explicit = ColumnMapping.from_dict(B_MAPPING)
        result = fm_ingest.ingest_dataset_csv(
            str(reference_csv_paths["finance_b"]),
            "ds_test_explicit_map",
            mapping=explicit,
            currency="IDR",
            allow_subunit=True,
        )
        assert called["auto_map"] == 0, "explicit mapping must not be auto-mapped"
        assert result.error is not None and "not found" in result.error


# ---------------------------------------------------------------------------
# Registration no longer owns an ingestion lifecycle around the CSV pipeline.
# ---------------------------------------------------------------------------

class TestFailureLifecycle:
    def _b_validated(self, mgr, rb, csv_path):
        spec = rb._Spec(
            str(csv_path), "B", "synthetic lifecycle test", "IDR", True,
        )
        ds = mgr.create_dataset(name="B", source_filename="Data_Finance_6_Bulan.csv",
                                allow_subunit=True)
        mgr.mark_validated(ds.dataset_id)
        rb._refresh_metadata(ds, "Data_Finance_6_Bulan.csv",
                              spec,
                              dry_run=False, mgr=mgr)
        return mgr.get_dataset(ds.dataset_id), spec

    def test_pipeline_exception_propagates_without_outer_attempt(
            self, tmp_db, rb, monkeypatch, reference_csv_paths):
        """No ``patch_ingest`` stub: a failure before the CSV pipeline
        starts must not create an outer registration-owned attempt.
        _b_validated uses ``rb._refresh_metadata`` which imports
        ``profile_file``/``auto_map`` at call time — those real functions
        read the actual CSV, so monkeypatch them first."""
        import financial_mcp.ingest as fm_ingest
        import financial_mcp.schema.profiler as prof
        import financial_mcp.schema.mapper as mapper
        import financial_mcp.schema.capability as capab
        mgr, path = tmp_db

        # Minimal fakes so _refresh_metadata can run without a live CSV
        monkeypatch.setattr(prof, "profile_file", lambda *a, **kw: object())
        monkeypatch.setattr(
            mapper, "auto_map",
            lambda profile: mapper.ColumnMapping.from_dict(B_MAPPING),
        )
        monkeypatch.setattr(
            capab, "compute_profile",
            lambda ds_id, profile, mapping, **kw: _cap(ds_id),
        )

        ds, spec = self._b_validated(
            mgr, rb, reference_csv_paths["finance_b"],
        )

        class FakeError(Exception):
            pass
        def raise_fake_error(*a, **kw):
            raise FakeError("Transaction dataset is empty")
        monkeypatch.setattr(fm_ingest, "ingest_dataset_csv", raise_fake_error)

        with pytest.raises(FakeError, match="Transaction dataset is empty"):
            rb.ingest_one(mgr, "Data_Finance_6_Bulan.csv", ds, spec)

        assert mgr.ingestion_history(ds.dataset_id) == []
        after = mgr.get_dataset(ds.dataset_id)
        assert after.status == DatasetStatus.VALIDATED
        assert after.active_index is None
        assert after.active_alias is None
        assert after.document_count == 0

    def _fakes(self, monkeypatch):
        """Patch the schema functions so _refresh_metadata runs without
        a live CSV — same fakes as patch_ingest but applied manually."""
        import financial_mcp.schema.profiler as prof
        import financial_mcp.schema.mapper as mapper
        import financial_mcp.schema.capability as capab
        monkeypatch.setattr(prof, "profile_file", lambda *a, **kw: object())
        monkeypatch.setattr(
            mapper, "auto_map",
            lambda profile: mapper.ColumnMapping.from_dict(B_MAPPING),
        )
        monkeypatch.setattr(
            capab, "compute_profile",
            lambda ds_id, profile, mapping, **kw: _cap(ds_id),
        )

    def test_pipeline_exception_is_not_completed_by_registration(
            self, tmp_db, rb, monkeypatch, reference_csv_paths):
        import financial_mcp.ingest as fm_ingest
        mgr, path = tmp_db
        self._fakes(monkeypatch)
        ds, spec = self._b_validated(
            mgr, rb, reference_csv_paths["finance_b"],
        )
        def raise_err(*a, **kw):
            raise ValueError("boom")
        monkeypatch.setattr(fm_ingest, "ingest_dataset_csv", raise_err)

        calls = {"complete": 0}
        real_complete = mgr.complete_ingestion
        def spy_complete(*a, **kw):
            calls["complete"] += 1
            return real_complete(*a, **kw)
        monkeypatch.setattr(mgr, "complete_ingestion", spy_complete)

        with pytest.raises(ValueError, match="boom"):
            rb.ingest_one(mgr, "Data_Finance_6_Bulan.csv", ds, spec)
        assert calls["complete"] == 0
        assert mgr.ingestion_history(ds.dataset_id) == []
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.VALIDATED

    def test_dataset_a_not_touched_by_b_failure(
            self, tmp_db, rb, monkeypatch, reference_csv_paths):
        import financial_mcp.ingest as fm_ingest
        mgr, path = tmp_db
        self._fakes(monkeypatch)
        a = _active_dataset(mgr, "Daily Household Transactions.csv", B_MAPPING,
                            doc_count=2414, allow_subunit=False)
        ds, spec = self._b_validated(
            mgr, rb, reference_csv_paths["finance_b"],
        )
        a_before = mgr.get_dataset(a.dataset_id)

        def raise_err(*a, **kw):
            raise ValueError("boom")
        monkeypatch.setattr(fm_ingest, "ingest_dataset_csv", raise_err)

        with pytest.raises(ValueError, match="boom"):
            rb.ingest_one(mgr, "Data_Finance_6_Bulan.csv", ds, spec)

        a_after = mgr.get_dataset(a_before.dataset_id)
        assert a_after.status == DatasetStatus.ACTIVE
        assert a_after.document_count == 2414
        assert a_after.active_index == a_before.active_index

    def test_c_not_affected_by_b_failure(
            self, tmp_db, rb, monkeypatch, reference_csv_paths):
        import financial_mcp.ingest as fm_ingest
        mgr, path = tmp_db
        self._fakes(monkeypatch)
        ds_b, spec_b = self._b_validated(
            mgr, rb, reference_csv_paths["finance_b"],
        )
        c = mgr.create_dataset(name="C", source_filename="Financ - Transactions.csv",
                               allow_subunit=False)
        mgr.mark_validated(c.dataset_id)
        rb._refresh_metadata(c, "Financ - Transactions.csv",
                              rb._Spec(
                                  str(reference_csv_paths["financ_c"]),
                                  "C", "synthetic lifecycle test", "IDR", False,
                              ),
                              dry_run=False, mgr=mgr)

        def raise_err(*a, **kw):
            raise ValueError("boom")
        monkeypatch.setattr(fm_ingest, "ingest_dataset_csv", raise_err)

        with pytest.raises(ValueError):
            rb.ingest_one(mgr, "Data_Finance_6_Bulan.csv", ds_b, spec_b)

        c_after = mgr.get_dataset(c.dataset_id)
        assert c_after.status == DatasetStatus.VALIDATED
        assert c_after.active_index is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
