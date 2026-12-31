"""Phase 9.2 §5.1 operator-script target classification (cases A–D), plus
Phase 9.2.2 multi-diagnostic and prior-remediation regressions.

Corrupt rows are injected with the same raw UPDATE pattern used by
tests/test_phase82_dataset_locale.py.  No live DB, ES, or production
file is touched.
"""
import asyncio
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from financial_mcp.datasets.manager import DatasetManager

ROOT = Path(__file__).resolve().parent.parent


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def bc():
    return _load("register_bc_only", "scripts/register_bc_only.py")


@pytest.fixture
def root():
    return _load("register_reference_datasets", "register_reference_datasets.py")


@pytest.fixture
def ingest_ref():
    return _load("ingest_reference_datasets", "scripts/ingest_reference_datasets.py")


@pytest.fixture
def mgr(tmp_path):
    m = DatasetManager(db_path=str(tmp_path / "db.sqlite3"))
    yield m
    m.repo.close()


def _corrupt(mgr, dataset_id, value="xx_XX"):
    with mgr.repo.conn:
        mgr.repo.conn.execute(
            "UPDATE datasets SET locale=? WHERE dataset_id=?", (value, dataset_id)
        )


def _row(mgr, *, name="X", source_filename=None):
    ds = mgr.create_dataset(name=name, source_filename=source_filename)
    return ds.dataset_id


def _snapshot(mgr):
    con = sqlite3.connect(str(mgr.repo.db_path))
    con.row_factory = sqlite3.Row
    try:
        return {
            table: [dict(r) for r in con.execute(
                f"SELECT * FROM {table} ORDER BY 1").fetchall()]
            for table in ("datasets", "ingestion_history")
        }
    finally:
        con.close()


class TestDiscoverTargets:
    def test_case_a_corrupt_target_stops(self, mgr, bc):
        ds_id = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        _corrupt(mgr, ds_id)
        healthy, warnings, stops = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        assert any("corrupt metadata for target" in s and ds_id in s for s in stops)
        assert "Data_Finance_6_Bulan.csv" not in healthy

    def test_case_b_corrupt_non_target_warns_only(self, mgr, bc):
        target_id = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        other_id = _row(mgr, source_filename="legacy.csv")
        _corrupt(mgr, other_id)
        healthy, warnings, stops = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        assert stops == []
        assert any(other_id in w and "non-target" in w for w in warnings)
        assert healthy["Data_Finance_6_Bulan.csv"].dataset_id == target_id

    def test_case_c_empty_relevant_key_stops(self, mgr, bc):
        ds_id = _row(mgr, source_filename="")
        _corrupt(mgr, ds_id)
        _, _, stops = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        assert any("cannot classify corrupt row" in s and "NULL/empty" in s
                   for s in stops)
        assert ds_id in stops[0]

    def test_case_d_duplicate_target_stops_naming_all_ids(self, mgr, bc):
        a = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        b = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        _, _, stops = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        dup = [s for s in stops if "duplicate target identity" in s]
        assert len(dup) == 1 and a in dup[0] and b in dup[0]

    def test_irrelevant_empty_column_does_not_make_row_unclassifiable(self, mgr, bc):
        ds_id = _row(mgr, name="Data Finance 6 Bulan", source_filename="")
        _corrupt(mgr, ds_id)
        _, _, stops = bc.discover_targets(
            mgr, ["Data Finance 6 Bulan"], key="dataset_name"
        )
        assert any("corrupt metadata for target" in s for s in stops)
        assert not any("cannot classify" in s for s in stops)

    def test_corrupt_row_is_not_constructed_as_dataset(self, mgr, bc, monkeypatch):
        import financial_mcp.datasets.repository as repo_mod
        ds_id = _row(mgr, source_filename="legacy.csv")
        _corrupt(mgr, ds_id)
        seen = []
        real = repo_mod._row_to_dataset

        def spy(row):
            seen.append(row["dataset_id"])
            return real(row)

        monkeypatch.setattr(repo_mod, "_row_to_dataset", spy)
        bc.discover_targets(mgr, bc.DATASETS.keys(), key="source_filename")
        assert seen.count(ds_id) == 1  # only the isolated listing pass


class TestMultipleDiagnostics:
    def test_multiple_corrupt_target_rows_all_reported(self, mgr, bc):
        b = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        c = _row(mgr, source_filename="Financ - Transactions.csv")
        _corrupt(mgr, b)
        _corrupt(mgr, c)
        _, _, stops = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        corrupt = [s for s in stops if "corrupt metadata for target" in s]
        assert len(corrupt) == 2
        assert any(b in s for s in corrupt) and any(c in s for s in corrupt)

    def test_multiple_unclassifiable_corrupt_rows_all_reported(self, mgr, bc):
        a = _row(mgr, source_filename="")
        b = _row(mgr, source_filename="")
        _corrupt(mgr, a)
        _corrupt(mgr, b)
        _, _, stops = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        unclass = [s for s in stops if "cannot classify corrupt row" in s]
        assert len(unclass) == 2
        assert any(a in s for s in unclass) and any(b in s for s in unclass)

    def test_multiple_duplicate_groups_all_reported(self, mgr, bc):
        b1 = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        b2 = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        c1 = _row(mgr, source_filename="Financ - Transactions.csv")
        c2 = _row(mgr, source_filename="Financ - Transactions.csv")
        _, _, stops = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        dup = [s for s in stops if "duplicate target identity" in s]
        assert len(dup) == 2
        joined = "\n".join(dup)
        for ds_id in (b1, b2, c1, c2):
            assert ds_id in joined

    def test_healthy_plus_corrupt_sharing_target_identity_all_ids_named(
            self, mgr, bc):
        healthy_id = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        corrupt_id = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        _corrupt(mgr, corrupt_id)
        _, _, stops = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        # Both the duplicate group and the corrupt target are reported,
        # neither suppressed by the other.
        dup = [s for s in stops if "duplicate target identity" in s]
        corrupt = [s for s in stops if "corrupt metadata for target" in s]
        assert len(dup) == 1 and healthy_id in dup[0] and corrupt_id in dup[0]
        assert len(corrupt) == 1 and corrupt_id in corrupt[0]

    def test_corrupt_and_duplicate_together_not_suppressed(self, mgr, bc):
        b = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        c1 = _row(mgr, source_filename="Financ - Transactions.csv")
        c2 = _row(mgr, source_filename="Financ - Transactions.csv")
        _corrupt(mgr, b)
        _, _, stops = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        assert any("corrupt metadata for target" in s and b in s for s in stops)
        dup = [s for s in stops if "duplicate target identity" in s]
        assert len(dup) == 1 and c1 in dup[0] and c2 in dup[0]


class TestRegisterBcOnlyClassification:
    def test_case_a_stops_with_exit_2_and_no_writes(self, mgr, bc):
        ds_id = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        _corrupt(mgr, ds_id)
        before = _snapshot(mgr)
        with pytest.raises(SystemExit) as exc:
            bc.register(mgr, dry_run=False)
        assert exc.value.code == 2
        assert _snapshot(mgr) == before

    def test_case_a_dry_run_has_same_exit_code(self, mgr, bc):
        ds_id = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        _corrupt(mgr, ds_id)
        with pytest.raises(SystemExit) as exc:
            bc.register(mgr, dry_run=True)
        assert exc.value.code == 2

    def test_case_c_no_writes(self, mgr, bc):
        ds_id = _row(mgr, source_filename="")
        _corrupt(mgr, ds_id)
        before = _snapshot(mgr)
        with pytest.raises(SystemExit) as exc:
            bc.register(mgr, dry_run=False)
        assert exc.value.code == 2
        assert _snapshot(mgr) == before

    def test_case_d_no_writes(self, mgr, bc):
        _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        before = _snapshot(mgr)
        with pytest.raises(SystemExit) as exc:
            bc.register(mgr, dry_run=False)
        assert exc.value.code == 2
        assert _snapshot(mgr) == before

    def test_case_b_targets_still_processed(self, mgr, bc, capsys):
        other_id = _row(mgr, source_filename="legacy.csv")
        _corrupt(mgr, other_id)
        ids = bc.register(mgr, dry_run=True)
        assert "Data_Finance_6_Bulan.csv" in ids
        out = capsys.readouterr().out
        assert "corrupt non-target row" in out and other_id in out


class TestRegisterReferenceClassification:
    def test_case_a_stops_before_any_write(self, mgr, root, monkeypatch, capsys):
        ds_id = _row(mgr, source_filename="Data_Finance_6_Bulan.csv")
        _corrupt(mgr, ds_id)
        before = _snapshot(mgr)
        monkeypatch.setattr("sys.argv", ["x", "--db-path", mgr.repo.db_path])
        monkeypatch.setattr(
            "financial_mcp.datasets.manager.DatasetManager",
            lambda **kw: mgr,
        )
        with pytest.raises(SystemExit) as exc:
            root.main()
        assert exc.value.code == 2
        assert "corrupt metadata for target" in capsys.readouterr().out
        assert _snapshot(mgr) == before


class TestIngestReferenceClassification:
    def test_case_a_on_dataset_name_key(self, mgr, ingest_ref, monkeypatch, capsys):
        ds_id = _row(mgr, name="Data Finance 6 Bulan", source_filename="")
        _corrupt(mgr, ds_id)
        monkeypatch.setattr("sys.argv", ["x"])
        monkeypatch.setattr(ingest_ref, "DatasetManager", lambda: mgr)
        with pytest.raises(SystemExit) as exc:
            ingest_ref.main()
        assert exc.value.code == 2
        out = capsys.readouterr().out
        assert "corrupt metadata for target" in out and ds_id in out


class TestReconcileHistoryReadIsolation:
    def _healthy(self, mgr):
        return _row(mgr, name="Healthy", source_filename="h.csv")

    def test_sqlite_error_history_read_isolated(self, mgr, monkeypatch):
        ds_id = self._healthy(mgr)
        before = _snapshot(mgr)

        def fail(dataset_id):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(mgr.repo, "ingestion_history", fail)
        out = mgr.reconcile_stuck_ingestions(lambda alias: None)
        entry = [r for r in out if r["dataset_id"] == ds_id]
        assert len(entry) == 1
        assert entry[0]["action"] == "skipped_corrupt"
        assert "inspection failed" in entry[0]["detail"]
        assert "open-record state is unknown" in entry[0]["detail"]
        assert _snapshot(mgr) == before

    def test_oserror_history_read_isolated(self, mgr, monkeypatch):
        ds_id = self._healthy(mgr)
        before = _snapshot(mgr)

        def fail(dataset_id):
            raise OSError("device unavailable")

        monkeypatch.setattr(mgr.repo, "ingestion_history", fail)
        out = mgr.reconcile_stuck_ingestions(lambda alias: None)
        entry = [r for r in out if r["dataset_id"] == ds_id]
        assert entry[0]["action"] == "skipped_corrupt"
        assert "OSError" in entry[0]["detail"]
        assert _snapshot(mgr) == before

    def test_programming_error_history_read_propagates(self, mgr, monkeypatch):
        self._healthy(mgr)

        def fail(dataset_id):
            raise TypeError("programming bug")

        monkeypatch.setattr(mgr.repo, "ingestion_history", fail)
        with pytest.raises(TypeError, match="programming bug"):
            mgr.reconcile_stuck_ingestions(lambda alias: None)


class TestMcpCorruptLocaleRemediations:
    def _tools(self, mgr, monkeypatch):
        from mcp.server.fastmcp import FastMCP
        from financial_mcp.tools import datasets as ds_tools
        monkeypatch.setattr(ds_tools, "_manager", lambda: mgr)
        mcp = FastMCP("test-phase92")
        ds_tools.register_dataset_tools(mcp)
        return ds_tools, mcp._tool_manager._tools

    def test_recompute_capabilities_returns_metadata_error(self, mgr, monkeypatch):
        ds_id = _row(mgr, name="Bad", source_filename="b.csv")
        _corrupt(mgr, ds_id)
        ds_tools, tools = self._tools(mgr, monkeypatch)
        monkeypatch.setattr(
            ds_tools, "query_elasticsearch",
            lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("Elasticsearch must not be queried for corrupt metadata")
            ),
        )
        payload = json.loads(asyncio.run(
            tools["recompute_capabilities"].fn(ds_id)
        ))
        assert payload["metadata_error"] is True
        assert payload["dataset_id"] == ds_id
        assert "error" in payload

    def test_no_es_query_for_corrupt_metadata(self, mgr, monkeypatch):
        ds_id = _row(mgr, name="Bad", source_filename="b.csv")
        _corrupt(mgr, ds_id)
        ds_tools, tools = self._tools(mgr, monkeypatch)
        calls = []
        monkeypatch.setattr(
            ds_tools, "query_elasticsearch",
            lambda *a, **kw: calls.append(a) or (_ for _ in ()).throw(
                AssertionError("unexpected ES query")
            ),
        )
        payload = json.loads(asyncio.run(
            tools["recompute_capabilities"].fn(ds_id)
        ))
        assert payload["metadata_error"] is True
        assert calls == []
