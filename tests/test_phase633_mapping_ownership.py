"""Phase 6.3.3 — Auto mapping ownership & refresh semantics tests.

Real temporary SQLite + the Phase 6.3.1 FakeESClient harness.  Ownership is
the stored mapping's ``auto`` flag:

- empty mapping        -> "persisted"
- manual (auto=False)  -> "preserved_manual" (never overwritten)
- auto   (auto=True)   -> "refreshed_auto"   (replaced by a new auto mapping)

Assertions cover persisted mapping contents, persisted capability profile,
result semantics and durable ingestion state.
"""

import json
import sqlite3

from financial_mcp.datasets.manager import DatasetManager
from tests.test_phase631_recovery_gap_closure import (
    FakeESClient,
    _dataset_row,
    _history,
    _make_dataset,
    _patch_run_ingest,
)
from tests.test_phase632_mapping_consistency import (
    _capability_profile,
    _make_csv,
    _manual_mapping,
    _stored_mapping,
)


def _use_real_recompute(mgr, monkeypatch):
    calls = []
    orig = DatasetManager.recompute_capabilities.__get__(mgr, DatasetManager)

    def wrapped(*a, **kw):
        calls.append(kw)
        return orig(*a, **kw)
    monkeypatch.setattr(mgr, "recompute_capabilities", wrapped)
    return calls


def _old_auto_mapping():
    return {
        "source_to_canonical": {
            "date": "transaction_date",
            "type": "type",
            "amount": "amount",
            "category": "category",
            "description": "description",
            "account": "source_account",
        },
        "canonical_to_source": {
            "transaction_date": "date",
            "type": "type",
            "amount": "amount",
            "category": "category",
            "description": "description",
            "source_account": "account",
        },
        "issues": [],
        "auto": True,
    }


def _make_renamed_csv(tmp_path):
    """Same data as _make_csv but the date column is named ``tanggal``."""
    csv_path = tmp_path / "tx_renamed.csv"
    csv_path.write_text(
        "tanggal,kind,amount,category,description,account\n"
        "2026-01-01,Income,100,Salary,wage,Bank\n"
        "2026-01-02,Expense,50,Rent,housing,Checking\n",
        encoding="utf-8",
    )
    return str(csv_path)


def _manual_without_description():
    m = _manual_mapping()
    m["source_to_canonical"].pop("description", None)
    m["canonical_to_source"].pop("description", None)
    return m


def _manual_for_renamed_csv():
    m = _manual_without_description()
    m["source_to_canonical"]["tanggal"] = m["source_to_canonical"].pop("date")
    m["source_to_canonical"]["kind"] = m["source_to_canonical"].pop("type")
    m["canonical_to_source"]["transaction_date"] = "tanggal"
    m["canonical_to_source"]["transaction_type"] = "kind"
    return m


class TestOwnershipPersistence:
    def test_empty_mapping_persisted(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        mgr, mod = _patch_run_ingest(
            monkeypatch, tmp_path, db, FakeESClient()
        )
        calls = _use_real_recompute(mgr, monkeypatch)
        ds = _make_dataset(mgr)
        res = mod.ingest_dataset_csv(_make_csv(tmp_path), ds.dataset_id)

        assert res.success, res.error
        assert res.mapping_persistence == "persisted"
        assert res.capability_recomputation == "ok"
        assert res.metadata_consistency == "consistent"
        assert len(calls) == 1
        row = _dataset_row(mgr, ds.dataset_id)
        assert _stored_mapping(row)["auto"] is True
        assert _capability_profile(row) is not None
        assert _history(mgr, ds.dataset_id)[0]["status"] == "completed"

    def test_manual_mapping_never_overwritten(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        calls = _use_real_recompute(mgr, monkeypatch)
        manual = _manual_mapping()
        ds = mgr.create_dataset(
            name="manual", currency="IDR", allow_subunit=False,
            column_mapping=manual,
        )
        res = mod.ingest_dataset_csv(_make_csv(tmp_path), ds.dataset_id)

        assert res.success, res.error
        assert res.mapping_persistence == "preserved_manual"
        assert res.capability_recomputation == "ok"
        assert res.metadata_consistency == "consistent"
        assert len(calls) == 1
        row = _dataset_row(mgr, ds.dataset_id)
        assert _stored_mapping(row) == manual
        assert _stored_mapping(row)["auto"] is False
        assert _capability_profile(row) is not None
        assert len(es.bulk_documents) == 2
        assert es.bulk_documents[0]["transaction_date"] == "2026-01-01"
        assert es.bulk_documents[0]["type"] == "Income"
        assert "date" not in es.bulk_documents[0]


class TestAutoMappingRefresh:
    def test_changed_schema_refreshes_auto_mapping(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        calls = _use_real_recompute(mgr, monkeypatch)
        ds = mgr.create_dataset(
            name="refresh", currency="IDR", allow_subunit=False,
            column_mapping=_old_auto_mapping(),
        )
        res = mod.ingest_dataset_csv(
            _make_renamed_csv(tmp_path), ds.dataset_id
        )

        assert res.success, res.error
        assert res.mapping_persistence == "refreshed_auto"
        assert res.capability_recomputation == "ok"
        assert res.metadata_consistency == "consistent"
        assert len(calls) == 1
        row = _dataset_row(mgr, ds.dataset_id)
        stored = _stored_mapping(row)
        assert stored["canonical_to_source"]["transaction_date"] == "tanggal"
        assert stored["auto"] is True
        assert es.bulk_documents[0]["transaction_date"] == "2026-01-01"
        assert es.bulk_documents[0]["type"] == "Income"
        assert "tanggal" not in es.bulk_documents[0]
        # The recomputation used the refreshed mapping.
        profile = _capability_profile(row)
        assert profile is not None
        assert "transaction_date" in profile["available_fields"]
        assert _history(mgr, ds.dataset_id)[0]["status"] == "completed"

    def test_refresh_failure_aborts_before_elasticsearch(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        calls = _use_real_recompute(mgr, monkeypatch)
        ds = mgr.create_dataset(
            name="refreshfail", currency="IDR", allow_subunit=False,
            column_mapping=_old_auto_mapping(),
        )

        def boom(*a, **kw):
            raise sqlite3.OperationalError("sqlite is locked")
        monkeypatch.setattr(mgr.repo, "_persist_mapping_for_ingestion", boom)

        res = mod.ingest_dataset_csv(
            _make_renamed_csv(tmp_path), ds.dataset_id
        )

        assert not res.success
        assert "authoritative mapping unavailable" in res.error
        assert es.bulk_calls == []
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "created"
        assert _history(mgr, ds.dataset_id) == []
        assert res.mapping_persistence.startswith("failed:")
        assert "sqlite is locked" in res.mapping_persistence
        assert calls == []
        assert res.capability_recomputation is None
        assert res.metadata_consistency is None
        # The stale automatic mapping is untouched and no profile written.
        assert _stored_mapping(row) == _old_auto_mapping()
        assert _capability_profile(row) is None

    def test_refresh_failure_then_retry_recovers(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        mgr, mod = _patch_run_ingest(
            monkeypatch, tmp_path, db, FakeESClient()
        )
        calls = _use_real_recompute(mgr, monkeypatch)
        ds = mgr.create_dataset(
            name="retry", currency="IDR", allow_subunit=False,
            column_mapping=_old_auto_mapping(),
        )
        csv_path = _make_renamed_csv(tmp_path)

        orig = mgr.repo._persist_mapping_for_ingestion
        state = {"fail": True}

        def flaky(*a, **kw):
            if state["fail"]:
                raise sqlite3.OperationalError("transient write error")
            return orig(*a, **kw)
        monkeypatch.setattr(mgr.repo, "_persist_mapping_for_ingestion", flaky)

        r1 = mod.ingest_dataset_csv(csv_path, ds.dataset_id)
        assert not r1.success
        assert r1.mapping_persistence.startswith("failed:")
        assert r1.capability_recomputation is None
        assert r1.metadata_consistency is None
        assert calls == []
        row1 = _dataset_row(mgr, ds.dataset_id)
        assert _stored_mapping(row1) == _old_auto_mapping()
        assert _capability_profile(row1) is None

        state["fail"] = False
        r2 = mod.ingest_dataset_csv(csv_path, ds.dataset_id)
        assert r2.success, r2.error
        assert r2.mapping_persistence == "refreshed_auto"
        assert r2.capability_recomputation == "ok"
        assert r2.metadata_consistency == "consistent"
        assert len(calls) == 1
        row2 = _dataset_row(mgr, ds.dataset_id)
        stored = _stored_mapping(row2)
        assert stored["canonical_to_source"]["transaction_date"] == "tanggal"
        profile = _capability_profile(row2)
        assert profile is not None
        assert "transaction_date" in profile["available_fields"]
        hist = _history(mgr, ds.dataset_id)
        assert [h["status"] for h in hist] == ["completed"]


class TestConcurrentManualUpdate:
    def test_manual_commit_wins_inside_refresh_transaction(
        self, tmp_path, monkeypatch
    ):
        """A manual mapping committed by another connection before the
        refresh UPDATEs execute must survive: the ownership predicate is
        evaluated inside SQLite after the write lock is held."""
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        calls = _use_real_recompute(mgr, monkeypatch)
        ds = mgr.create_dataset(
            name="race", currency="IDR", allow_subunit=False,
            column_mapping=_old_auto_mapping(),
        )
        manual = _manual_for_renamed_csv()
        other = sqlite3.connect(db)

        def racing_trace(stmt):
            if (stmt.strip().upper().startswith("BEGIN")
                    and not racing_trace.fired):
                racing_trace.fired = True
                other.execute(
                    "UPDATE datasets SET column_mapping=? WHERE dataset_id=?",
                    (json.dumps(manual), ds.dataset_id),
                )
                other.commit()
        racing_trace.fired = False

        mgr.repo.conn.set_trace_callback(racing_trace)
        try:
            res = mod.ingest_dataset_csv(
                _make_renamed_csv(tmp_path), ds.dataset_id
            )
        finally:
            mgr.repo.conn.set_trace_callback(None)
            other.close()

        assert res.success, res.error
        assert res.mapping_persistence == "preserved_manual"
        assert res.capability_recomputation == "ok"
        assert res.metadata_consistency == "consistent"
        row = _dataset_row(mgr, ds.dataset_id)
        stored = _stored_mapping(row)
        assert stored == manual
        assert stored["auto"] is False
        assert es.bulk_documents[0]["transaction_date"] == "2026-01-01"
        assert es.bulk_documents[0]["type"] == "Income"
        # Recompute used the manual mapping, not the auto-resolved one.
        profile = _capability_profile(row)
        assert profile is not None
        assert "description" not in profile["available_fields"]
        assert "category" in profile["available_fields"]

    def test_mapping_is_locked_during_capability_recomputation(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        orig_recompute = DatasetManager.recompute_capabilities.__get__(
            mgr, DatasetManager
        )
        manual = _manual_mapping()
        ds = mgr.create_dataset(
            name="locked", currency="IDR", allow_subunit=False,
            column_mapping=manual,
        )
        other = sqlite3.connect(db)
        rejected = []

        def racing_recompute(*args, **kwargs):
            try:
                other.execute(
                    "UPDATE datasets SET column_mapping=? WHERE dataset_id=?",
                    (json.dumps(_manual_without_description()), ds.dataset_id),
                )
                other.commit()
            except sqlite3.IntegrityError as exc:
                rejected.append(str(exc))
                other.rollback()
            return orig_recompute(*args, **kwargs)

        monkeypatch.setattr(mgr, "recompute_capabilities", racing_recompute)
        try:
            res = mod.ingest_dataset_csv(_make_csv(tmp_path), ds.dataset_id)
        finally:
            other.close()

        assert res.success, res.error
        assert rejected and "cannot change during ingestion" in rejected[0]
        assert _stored_mapping(_dataset_row(mgr, ds.dataset_id)) == manual
        assert es.bulk_documents[0]["type"] == "Income"
        assert _capability_profile(_dataset_row(mgr, ds.dataset_id)) is not None
        assert res.metadata_consistency == "consistent"

    def test_unverifiable_mapping_aborts_before_es(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)

        def fail_resolution(*args, **kwargs):
            raise sqlite3.OperationalError("mapping store unavailable")
        monkeypatch.setattr(
            mgr.repo, "_persist_mapping_for_ingestion", fail_resolution
        )

        res = mod.ingest_dataset_csv(_make_csv(tmp_path), ds.dataset_id)

        assert not res.success
        assert "mapping store unavailable" in res.error
        assert es.bulk_calls == []
        assert es.aliases == {}
        assert res.metadata_consistency is None
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "created"
        assert _history(mgr, ds.dataset_id) == []
        assert _stored_mapping(row) == {}
