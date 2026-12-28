"""Phase 9.2 §5.1 operator-script target classification (cases A–D).

Corrupt rows are injected with the same raw UPDATE pattern used by
tests/test_phase82_dataset_locale.py.  No live DB, ES, or production
file is touched.
"""
import importlib.util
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


def _row(mgr, dataset_id, *, name="X", source_filename=None):
    ds = mgr.create_dataset(name=name, source_filename=source_filename)
    return ds.dataset_id


class TestDiscoverTargets:
    def test_case_a_corrupt_target_stops(self, mgr, bc):
        ds_id = _row(mgr, None, source_filename="Data_Finance_6_Bulan.csv")
        _corrupt(mgr, ds_id)
        healthy, warnings, stop = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        assert stop and "corrupt metadata for target" in stop
        assert ds_id in stop
        assert "Data_Finance_6_Bulan.csv" not in healthy

    def test_case_b_corrupt_non_target_warns_only(self, mgr, bc):
        target_id = _row(mgr, None, source_filename="Data_Finance_6_Bulan.csv")
        other_id = _row(mgr, None, source_filename="legacy.csv")
        _corrupt(mgr, other_id)
        healthy, warnings, stop = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        assert stop is None
        assert any(other_id in w and "non-target" in w for w in warnings)
        assert healthy["Data_Finance_6_Bulan.csv"].dataset_id == target_id

    def test_case_c_empty_relevant_key_stops(self, mgr, bc):
        ds_id = _row(mgr, None, source_filename="")
        _corrupt(mgr, ds_id)
        _, _, stop = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        assert stop and "cannot classify corrupt row" in stop
        assert "NULL/empty" in stop

    def test_case_d_duplicate_target_stops_naming_all_ids(self, mgr, bc):
        a = _row(mgr, None, source_filename="Data_Finance_6_Bulan.csv")
        b = _row(mgr, None, source_filename="Data_Finance_6_Bulan.csv")
        _, _, stop = bc.discover_targets(
            mgr, bc.DATASETS.keys(), key="source_filename"
        )
        assert stop and "duplicate target identity" in stop
        assert a in stop and b in stop

    def test_irrelevant_empty_column_does_not_make_row_unclassifiable(self, mgr, bc):
        # ingest_reference keys on dataset_name; empty source_filename is ignored.
        ds_id = _row(mgr, None, name="Data Finance 6 Bulan", source_filename="")
        _corrupt(mgr, ds_id)
        _, _, stop = bc.discover_targets(
            mgr, ["Data Finance 6 Bulan"], key="dataset_name"
        )
        assert stop and "corrupt metadata for target" in stop
        assert "cannot classify" not in stop

    def test_corrupt_row_is_not_constructed_as_dataset(self, mgr, bc, monkeypatch):
        import financial_mcp.datasets.repository as repo_mod
        ds_id = _row(mgr, None, source_filename="legacy.csv")
        _corrupt(mgr, ds_id)
        seen = []
        real = repo_mod._row_to_dataset

        def spy(row):
            seen.append(row["dataset_id"])
            return real(row)

        monkeypatch.setattr(repo_mod, "_row_to_dataset", spy)
        bc.discover_targets(mgr, bc.DATASETS.keys(), key="source_filename")
        assert seen.count(ds_id) == 1  # only the isolated listing pass


class TestRegisterBcOnlyClassification:
    def test_case_a_stops_with_exit_2_and_no_writes(self, mgr, bc):
        ds_id = _row(mgr, None, source_filename="Data_Finance_6_Bulan.csv")
        _corrupt(mgr, ds_id)
        before = mgr.list_dataset_identities()
        with pytest.raises(SystemExit) as exc:
            bc.register(mgr, dry_run=False)
        assert exc.value.code == 2
        assert mgr.list_dataset_identities() == before

    def test_case_a_dry_run_has_same_exit_code(self, mgr, bc):
        ds_id = _row(mgr, None, source_filename="Data_Finance_6_Bulan.csv")
        _corrupt(mgr, ds_id)
        with pytest.raises(SystemExit) as exc:
            bc.register(mgr, dry_run=True)
        assert exc.value.code == 2

    def test_case_b_targets_still_processed(self, mgr, bc, capsys):
        other_id = _row(mgr, None, source_filename="legacy.csv")
        _corrupt(mgr, other_id)
        ids = bc.register(mgr, dry_run=True)
        assert "Data_Finance_6_Bulan.csv" in ids
        out = capsys.readouterr().out
        assert "corrupt non-target row" in out and other_id in out


class TestRegisterReferenceClassification:
    def test_case_a_stops_before_any_write(self, mgr, root, monkeypatch, capsys):
        ds_id = _row(mgr, None, source_filename="Data_Finance_6_Bulan.csv")
        _corrupt(mgr, ds_id)
        monkeypatch.setattr("sys.argv", ["x", "--db-path", mgr.repo.db_path])
        monkeypatch.setattr(
            "financial_mcp.datasets.manager.DatasetManager",
            lambda **kw: mgr,
        )
        with pytest.raises(SystemExit) as exc:
            root.main()
        assert exc.value.code == 2
        assert "corrupt metadata for target" in capsys.readouterr().out


class TestIngestReferenceClassification:
    def test_case_a_on_dataset_name_key(self, mgr, ingest_ref, monkeypatch, capsys):
        ds_id = _row(mgr, None, name="Data Finance 6 Bulan", source_filename="")
        _corrupt(mgr, ds_id)
        monkeypatch.setattr("sys.argv", ["x"])
        monkeypatch.setattr(ingest_ref, "DatasetManager", lambda: mgr)
        with pytest.raises(SystemExit) as exc:
            ingest_ref.main()
        assert exc.value.code == 2
        out = capsys.readouterr().out
        assert "corrupt metadata for target" in out and ds_id in out
