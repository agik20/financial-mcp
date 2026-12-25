"""Phase 6.3.2 — Mapping persistence consistency closure tests.

Deterministic fault-injection tests over real temporary SQLite + the
FakeESClient harness from the Phase 6.3.1 suite.  Assertions are made
against durable state (datasets row, ingestion_history, alias target),
not call spies.

Scenarios:
 1. Auto mapping persistence succeeds -> mapping stored, recompute runs,
    metadata consistent.
 2. Auto mapping persistence fails -> ES success preserved, recompute
    skipped, metadata inconsistent, stored mapping not treated as current.
 3. Manual mapping exists -> not overwritten, recompute uses it, result
    reports preserved_manual + consistent.
 4. Persistence failure then retry -> retry recovers, no false success
    state recorded on the failed attempt, final consistency correct.
"""

import json

from financial_mcp.datasets.manager import DatasetManager
from tests.test_phase631_recovery_gap_closure import (
    FakeESClient,
    _dataset_row,
    _history,
    _make_dataset,
    _patch_run_ingest,
)


def _use_real_recompute(mgr, monkeypatch):
    """Undo _patch_run_ingest's no-op recompute stub so the real
    recompute_capabilities (which rebuilds the profile from the stored
    mapping) runs against the fake ES client."""
    calls = []
    orig = DatasetManager.recompute_capabilities.__get__(mgr, DatasetManager)

    def wrapped(*a, **kw):
        calls.append(kw)
        return orig(*a, **kw)
    monkeypatch.setattr(mgr, "recompute_capabilities", wrapped)
    return calls


def _make_csv(tmp_path):
    csv_path = tmp_path / "tx.csv"
    csv_path.write_text(
        "date,type,amount,category,description,account\n"
        "2026-01-01,Income,100,Salary,wage,Bank\n"
        "2026-01-02,Expense,50,Rent,housing,Checking\n",
        encoding="utf-8",
    )
    return str(csv_path)


def _stored_mapping(row):
    raw = row["column_mapping"]
    return json.loads(raw) if raw else {}


def _capability_profile(row):
    raw = row["capability_profile"]
    return json.loads(raw) if raw else None


def _manual_mapping():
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
        "auto": False,
    }


class TestAutoMappingPersistence:
    def test_persist_succeeds_consistent(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        calls = _use_real_recompute(mgr, monkeypatch)
        ds = _make_dataset(mgr)
        csv_path = _make_csv(tmp_path)

        res = mod.ingest_dataset_csv(csv_path, ds.dataset_id)

        assert res.success, res.error
        assert res.indexed_docs == 2
        assert res.mapping_persistence == "persisted"
        assert res.capability_recomputation == "ok"
        assert res.metadata_consistency == "consistent"
        assert len(calls) == 1

        row = _dataset_row(mgr, ds.dataset_id)
        stored = _stored_mapping(row)
        assert stored["canonical_to_source"]["transaction_date"] == "date"
        assert stored["auto"] is True
        assert json.loads(row["value_type_hints"]).get("amount")
        assert _capability_profile(row) not in (None, {})
        hist = _history(mgr, ds.dataset_id)
        assert hist[0]["status"] == "completed"


class TestMappingPersistenceFailure:
    def test_persist_failure_gates_recomputation(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        calls = []
        monkeypatch.setattr(
            mgr, "recompute_capabilities",
            lambda *a, **kw: calls.append(kw) or {"ok": True},
        )

        def boom(*a, **kw):
            raise RuntimeError("sqlite is locked")
        monkeypatch.setattr(mgr.repo, "persist_resolved_mapping", boom)

        ds = _make_dataset(mgr)
        csv_path = _make_csv(tmp_path)

        res = mod.ingest_dataset_csv(csv_path, ds.dataset_id)

        # ES ingestion outcome stays accurately represented.
        assert res.success, res.error
        assert res.indexed_docs == 2
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "active"
        assert row["document_count"] == 2
        assert _history(mgr, ds.dataset_id)[0]["status"] == "completed"
        # Mapping persistence failure is explicit and not treated as success.
        assert res.mapping_persistence.startswith("failed:")
        assert "sqlite is locked" in res.mapping_persistence
        # Capability recomputation did NOT run against empty/stale mapping.
        assert calls == []
        assert res.capability_recomputation.startswith("skipped:")
        assert res.metadata_consistency == "inconsistent"
        # Stored mapping is still empty — not silently treated as current.
        assert _stored_mapping(row) == {}
        assert _capability_profile(row) in (None, {})

    def test_stale_mapping_not_used_on_persist_failure(
        self, tmp_path, monkeypatch
    ):
        """A prior auto mapping exists; the new persist fails.  The old
        mapping must NOT be used as if it were current."""
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        calls = []
        monkeypatch.setattr(
            mgr, "recompute_capabilities",
            lambda *a, **kw: calls.append(kw) or {"ok": True},
        )
        stale = {
            "source_to_canonical": {"old_date": "transaction_date"},
            "canonical_to_source": {"transaction_date": "old_date"},
            "issues": [],
            "auto": True,
        }
        ds = mgr.create_dataset(
            name="stale", currency="IDR", allow_subunit=False,
            column_mapping=stale,
        )

        def boom(*a, **kw):
            raise RuntimeError("disk full")
        monkeypatch.setattr(mgr.repo, "persist_resolved_mapping", boom)

        csv_path = _make_csv(tmp_path)
        res = mod.ingest_dataset_csv(csv_path, ds.dataset_id)

        assert res.success, res.error
        assert res.mapping_persistence.startswith("failed:")
        assert calls == []
        assert res.capability_recomputation.startswith("skipped:")
        assert res.metadata_consistency == "inconsistent"
        # Stored mapping is untouched (still the stale one).
        assert _stored_mapping(_dataset_row(mgr, ds.dataset_id)) == stale


class TestManualMappingPreserved:
    def test_manual_mapping_used_for_recompute(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        calls = _use_real_recompute(mgr, monkeypatch)
        ds = mgr.create_dataset(
            name="manual", currency="IDR", allow_subunit=False,
            column_mapping=_manual_mapping(),
        )
        csv_path = _make_csv(tmp_path)

        res = mod.ingest_dataset_csv(csv_path, ds.dataset_id)

        assert res.success, res.error
        assert res.mapping_persistence == "preserved_manual"
        assert res.capability_recomputation == "ok"
        assert res.metadata_consistency == "consistent"
        assert len(calls) == 1
        row = _dataset_row(mgr, ds.dataset_id)
        stored = _stored_mapping(row)
        assert stored["auto"] is False
        assert stored["canonical_to_source"]["transaction_date"] == "date"


class TestRetryRecovery:
    def test_failure_then_retry_recovers(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        calls = _use_real_recompute(mgr, monkeypatch)
        ds = _make_dataset(mgr)
        csv_path = _make_csv(tmp_path)

        orig = mgr.repo.persist_resolved_mapping
        state = {"fail": True}

        def flaky(*a, **kw):
            if state["fail"]:
                raise RuntimeError("transient write error")
            return orig(*a, **kw)
        monkeypatch.setattr(mgr.repo, "persist_resolved_mapping", flaky)

        r1 = mod.ingest_dataset_csv(csv_path, ds.dataset_id)
        assert r1.success, r1.error
        assert r1.mapping_persistence.startswith("failed:")
        assert r1.capability_recomputation.startswith("skipped:")
        assert r1.metadata_consistency == "inconsistent"
        assert calls == []
        assert _stored_mapping(_dataset_row(mgr, ds.dataset_id)) == {}
        assert _capability_profile(_dataset_row(mgr, ds.dataset_id)) in (
            None, {}
        )

        state["fail"] = False
        r2 = mod.ingest_dataset_csv(csv_path, ds.dataset_id)
        assert r2.success, r2.error
        assert r2.mapping_persistence == "persisted"
        assert r2.capability_recomputation == "ok"
        assert r2.metadata_consistency == "consistent"
        assert len(calls) == 1
        row = _dataset_row(mgr, ds.dataset_id)
        assert (
            _stored_mapping(row)["canonical_to_source"]["transaction_date"]
            == "date"
        )
        assert _capability_profile(row) not in (None, {})

        hist = _history(mgr, ds.dataset_id)
        assert [h["status"] for h in hist] == ["completed", "completed"]
