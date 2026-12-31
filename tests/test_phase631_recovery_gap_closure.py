"""Phase 6.3.1 — Recovery Gap Closure regression tests.

Every test runs against a temporary SQLite database and a mocked
Elasticsearch client.  Assertions are made against *observable durable
state* — the SQLite ``datasets`` row, the ``ingestion_history`` rows, the
actual alias target in the mocked ES, and the physical index set — never
merely against method-call spies.

Scenarios covered (spec list 1-16):
 1. First ingestion success.
 2. First ingestion failure.
 3. Reingestion success.
 4. Reingestion failure preserves the previous ACTIVE dataset.
 5. Crash during ingestion start (atomic start).
 6. Crash after staging creation.
 7. Crash after staging metadata persistence.
 8. Crash during bulk ingestion.
 9. Crash after alias switch.
10. Crash after ingestion record completion.
11. Crash during dataset activation.
12. Recovery called repeatedly (idempotency).
13. Alias resolver unavailable (fail-safe: no state change).
14. Staging metadata persistence failure aborts before bulk.
15. Concurrent ingestion attempts.
16. CSV mapping persistence and manual mapping preservation.
"""

import json
import sqlite3
from decimal import Decimal

import pytest

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import DatasetStatus
from financial_mcp.datasets.repository import DatasetRepository
from financial_mcp.es_client import ExactDecimalJsonSerializer


# ---------------------------------------------------------------------------
# Fake Elasticsearch client (dataset-scoped, alias-aware)
# ---------------------------------------------------------------------------

class FakeIndices:
    def __init__(self, client):
        self._c = client

    def get(self, index="*"):
        if index == "*":
            return {n: {"aliases": {}} for n in self._c.index_names}
        if index in self._c.index_names:
            return {index: {"aliases": {}}}
        from elasticsearch import exceptions as _es_exc
        raise _es_exc.NotFoundError(
            f"no index {index}",
            meta=type("M", (), {"status_code": 404, "headers": {}})(),
            body={},
        )

    def exists(self, index):
        return index in self._c.index_names

    def create(self, index, settings=None, mappings=None):
        self._c.created_mappings.append(
            {"index": index, "mappings": mappings, "settings": settings}
        )
        self._c.index_names.add(index)
        return None

    def refresh(self, index=None):
        return None

    def delete(self, index=None):
        self._c.index_names.discard(index)
        return None

    def get_alias(self, name=None):
        from elasticsearch import exceptions as _es_exc
        if name not in self._c.aliases:
            raise _es_exc.NotFoundError(
                f"no alias {name}",
                meta=type("M", (), {"status_code": 404, "headers": {}})(),
                body={},
            )
        target = self._c.aliases[name]
        return {target: {"aliases": {name: {}}}}

    def update_aliases(self, actions=None):
        for action in actions:
            for op, spec in action.items():
                if op == "add":
                    self._c.aliases[spec["alias"]] = spec["index"]
                elif op == "remove":
                    self._c.aliases.pop(spec.get("alias"), None)
                else:
                    raise ValueError(f"unknown update_aliases op: {op!r}")
        return None


class _JSONSerializer:
    """Use the same exact Decimal wire serializer as production clients."""

    def __init__(self):
        self._serializer = ExactDecimalJsonSerializer()

    def dumps(self, obj):
        return self._serializer.dumps(obj)


def test_fake_es_json_serializer_preserves_decimal_as_exact_number():
    serialized = _JSONSerializer().dumps({"amount": Decimal("123456789012345.67")})
    assert serialized == b'{"amount":123456789012345.67}'


def test_fake_es_bulk_round_trip_preserves_decimal_precision():
    client = FakeESClient()
    wire = _JSONSerializer().dumps({"transaction_id": "tx-1", "amount": Decimal("0.10")})

    client.bulk([wire])

    assert client.bulk_documents == [
        {"transaction_id": "tx-1", "amount": Decimal("0.10")}
    ]


class _FakeOtelSpan:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeOtel:
    @property
    def helpers_span(self):
        def _span(name=None):
            return _FakeOtelSpan()
        return _span

    @property
    def use_span(self):
        def _span(span=None):
            return _FakeOtelSpan()
        return _span


class _FakeCluster:
    def health(self, index=None):
        return type("B", (), {"body": {"status": "green",
                                        "unassigned_shards": 0}})()


class FakeESClient:
    def __init__(self):
        self.index_names = set()
        self.aliases = {}
        self.created_mappings = []
        self.bulk_calls = []
        self.bulk_documents = []
        self._indexed_docs = 0
        self._indices = FakeIndices(self)
        self._cluster = _FakeCluster()
        self._otel = _FakeOtel()

    @property
    def indices(self):
        return self._indices

    @property
    def cluster(self):
        return self._cluster

    def count(self, index):
        return {"count": self._indexed_docs}

    def bulk(self, operations, **kw):
        ops = [
            json.loads(
                a.decode("utf-8") if isinstance(a, (bytes, bytearray)) else a,
                parse_float=Decimal,
            )
            for a in (operations or [])
        ]
        self.bulk_documents.extend(
            op for op in ops
            if isinstance(op, dict) and "transaction_id" in op
        )
        n = sum(
            1 for a in ops
            if isinstance(a, dict)
            and any(k in a for k in ("index", "delete", "update", "create"))
        )
        self.bulk_calls.append(n)
        self._indexed_docs += n
        items = [{"index": {"_id": i, "status": 200}} for i in range(n)]
        return type("B", (), {"body": {"errors": False, "items": items}})()

    @property
    def transport(self):
        class _S:
            @staticmethod
            def get_serializer(_mime):
                return _JSONSerializer()

        return type("T", (), {"serializers": _S()})()

    def options(self, *a, **kw):
        return self

    def search(self, index=None, body=None, **kw):
        return {"body": {"aggregations": {}}}

    def close(self):
        pass


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _mgr(db_path: str) -> DatasetManager:
    return DatasetManager(db_path=db_path)


def _make_dataset(mgr: DatasetManager, name: str = "phase631"):
    return mgr.create_dataset(
        name=name,
        source_filename="src.json",
        currency="IDR",
        allow_subunit=False,
    )


def _set_dataset(mgr: DatasetManager, dataset_id: str, **fields) -> None:
    """Directly force durable columns for crash-state simulation."""
    cols = ", ".join(f"{k}=?" for k in fields)
    with sqlite3.connect(mgr.repo.db_path) as conn:
        conn.execute(
            f"UPDATE datasets SET {cols} WHERE dataset_id=?",
            (*fields.values(), dataset_id),
        )


def _rows(mgr: DatasetManager, sql: str, params=()):
    conn = sqlite3.connect(mgr.repo.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _dataset_row(mgr: DatasetManager, dataset_id: str) -> dict:
    return _rows(
        mgr, "SELECT * FROM datasets WHERE dataset_id=?", (dataset_id,)
    )[0]


def _history(mgr: DatasetManager, dataset_id: str):
    return _rows(
        mgr,
        "SELECT * FROM ingestion_history WHERE dataset_id=? "
        "ORDER BY created_at DESC, rowid DESC",
        (dataset_id,),
    )


def _docs(currency: str = "IDR"):
    return [
        {"transaction_id": "x1", "currency": currency, "type": "Income",
         "amount": 100, "signed_amount": 100,
         "transaction_date": "2026-01-01", "category": "Salary",
         "description": "wage", "destination_account": None,
         "parent_category": "Income", "pay_cycle": "2026-01-31",
         "source_account": "Bank"},
        {"transaction_id": "x2", "currency": currency, "type": "Expense",
         "amount": 50, "signed_amount": -50,
         "transaction_date": "2026-01-01", "category": "Rent",
         "description": "housing", "destination_account": None,
         "parent_category": "Housing", "pay_cycle": None,
         "source_account": "Checking"},
    ]


def _patch_run_ingest(monkeypatch, tmp_path, db_path, es):
    """Point run_ingest + capability recomputation at temp DB + fake ES."""
    import financial_mcp.ingest as mod
    import financial_mcp.es_client as ec

    mgr = _mgr(db_path)
    monkeypatch.setattr(ec, "create_es_client", lambda: es)
    monkeypatch.setattr(mod, "create_es_client", lambda: es)
    monkeypatch.setattr(mod, "_final_verify", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_verify_staging", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_dataset_manager", lambda: mgr)
    monkeypatch.setattr(mgr, "recompute_capabilities",
                        lambda *a, **kw: {"ok": True})
    return mgr, mod


def _write_docs(tmp_path, docs=None, name="data.json"):
    path = str(tmp_path / name)
    with open(path, "w") as f:
        json.dump(docs if docs is not None else _docs(), f)
    return path


def _alias_target(mgr: DatasetManager, dataset_id: str):
    from financial_mcp.es_client import dataset_alias
    return dataset_alias(dataset_id)


# ---------------------------------------------------------------------------
# 1-4. Baseline success / failure / reingestion
# ---------------------------------------------------------------------------

class TestBaselineLifecycle:
    def test_01_first_ingestion_success(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        path = _write_docs(tmp_path)

        res = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert res.success, res.error

        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "active"
        assert row["active_index"]
        assert es.aliases[_alias_target(mgr, ds.dataset_id)] == row["active_index"]
        hist = _history(mgr, ds.dataset_id)
        assert len(hist) == 1
        assert hist[0]["status"] == "completed"
        assert hist[0]["staging_index"] == row["active_index"]
        assert row["active_index"] in es.index_names

    def test_02_first_ingestion_failure(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        path = _write_docs(tmp_path)

        def boom(*a, **kw):
            raise RuntimeError("bulk exploded")
        monkeypatch.setattr(es, "bulk", boom)

        res = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert not res.success

        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "failed"
        hist = _history(mgr, ds.dataset_id)
        assert hist[0]["status"] == "failed"
        # No alias was created for the failed first ingest.
        assert _alias_target(mgr, ds.dataset_id) not in es.aliases

    def test_03_reingestion_success(self, tmp_path, monkeypatch):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        path = _write_docs(tmp_path)

        r1 = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert r1.success
        first_index = _dataset_row(mgr, ds.dataset_id)["active_index"]

        r2 = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert r2.success
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "active"
        assert row["active_index"] != first_index
        assert es.aliases[_alias_target(mgr, ds.dataset_id)] == row["active_index"]
        # Both physical indices still exist (never deleted).
        assert first_index in es.index_names
        assert row["active_index"] in es.index_names
        hist = _history(mgr, ds.dataset_id)
        assert len(hist) == 2
        assert all(h["status"] == "completed" for h in hist)

    def test_04_reingestion_failure_preserves_previous_active(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        path = _write_docs(tmp_path)

        r1 = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert r1.success
        before = _dataset_row(mgr, ds.dataset_id)

        def boom(*a, **kw):
            raise RuntimeError("bulk exploded on reingest")
        monkeypatch.setattr(es, "bulk", boom)
        r2 = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert not r2.success

        after = _dataset_row(mgr, ds.dataset_id)
        assert after["status"] == "active"
        assert after["active_index"] == before["active_index"]
        assert es.aliases[_alias_target(mgr, ds.dataset_id)] == before["active_index"]
        assert before["active_index"] in es.index_names
        hist = _history(mgr, ds.dataset_id)
        assert hist[0]["status"] == "failed"


# ---------------------------------------------------------------------------
# 5. Crash during ingestion start (atomic start)
# ---------------------------------------------------------------------------

class TestAtomicStart:
    def test_05a_start_rolls_back_when_history_insert_fails(
        self, tmp_path, monkeypatch
    ):
        """Deterministic failure injection: a crash at the INSERT must
        leave the dataset in its original status, NOT INGESTING without a
        record."""
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        repo = mgr.repo

        real_conn = repo.conn

        class _CrashingConn:
            """Proxy that raises on the ingestion_history INSERT."""
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                if "INSERT INTO ingestion_history" in sql:
                    raise sqlite3.OperationalError(
                        "injected crash during ingestion start"
                    )
                return self._inner.execute(sql, params)

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        repo._conn = _CrashingConn(real_conn)
        ingestion_id, err = mgr.start_ingestion(ds.dataset_id)
        repo._conn = real_conn

        assert ingestion_id is None
        assert err and "failed to record ingestion attempt" in err
        # The dataset must NOT be left INGESTING.
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "created"
        assert _history(mgr, ds.dataset_id) == []

    def test_05b_start_is_atomic_both_writes_present(self, tmp_path):
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)

        ingestion_id, err = mgr.start_ingestion(ds.dataset_id)
        assert err is None and ingestion_id
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "ingesting"
        hist = _history(mgr, ds.dataset_id)
        assert len(hist) == 1
        assert hist[0]["ingestion_id"] == ingestion_id
        assert hist[0]["status"] == "in_progress"


# ---------------------------------------------------------------------------
# 6-11. Crash boundaries in the success path
# ---------------------------------------------------------------------------

class TestCrashBoundaries:
    def _start_ingesting(self, mgr, ds, staging):
        ingestion_id, err = mgr.start_ingestion(ds.dataset_id)
        assert err is None
        assert mgr.note_staging_index(ingestion_id, staging) is True
        return ingestion_id

    def test_06_crash_after_staging_creation(self, tmp_path):
        """Staging index exists + record has staging metadata, dataset is
        INGESTING, no bulk/alias yet.  Reconcile with alias unresolved (no
        alias yet) must leave it INGESTING (fail-safe) — then a supervised
        force-fail resolves it to FAILED."""
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        staging = "financial-x-20260101-000000"
        es.index_names.add(staging)
        ing = self._start_ingesting(mgr, ds, staging)

        res = mgr.reconcile_stuck_ingestions(lambda alias: None)
        assert res and res[0]["action"] == "ambiguous"
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "ingesting"
        hist = _history(mgr, ds.dataset_id)
        assert hist[0]["status"] == "in_progress"
        assert hist[0]["staging_index"] == staging

        # Operator escape hatch resolves it.
        ok, _ = mgr.force_fail_stuck_ingestion(ds.dataset_id)
        assert ok
        assert _dataset_row(mgr, ds.dataset_id)["status"] == "failed"
        assert _history(mgr, ds.dataset_id)[0]["status"] == "failed"

    def test_07_crash_after_staging_metadata_persisted(self, tmp_path):
        """Same durable state as 6 but reconcile sees alias still on the
        previous index (reingest) → restores ACTIVE."""
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        prev = "financial-x-prev"
        staging = "financial-x-staging"
        _set_dataset(
            mgr, ds.dataset_id, status="active", active_index=prev,
            active_alias=_alias_target(mgr, ds.dataset_id), document_count=3,
        )
        ing = self._start_ingesting(mgr, ds, staging)

        alias = _alias_target(mgr, ds.dataset_id)
        res = mgr.reconcile_stuck_ingestions(
            lambda a: prev if a == alias else None
        )
        assert res[0]["action"] == "recovered"
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "active"
        assert row["active_index"] == prev
        hist = _history(mgr, ds.dataset_id)
        assert hist[0]["status"] == "failed"

    def test_08_crash_during_bulk_ingestion(self, tmp_path, monkeypatch):
        """A crash mid-bulk: the attempt fails and previous ACTIVE (if any)
        is preserved; no alias switch happened."""
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        path = _write_docs(tmp_path)
        assert mod.run_ingest(path, dataset_id=ds.dataset_id).success
        before = _dataset_row(mgr, ds.dataset_id)

        def crash_mid_bulk(operations, **kw):
            raise RuntimeError("crash during bulk")

        monkeypatch.setattr(es, "bulk", crash_mid_bulk)
        res = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert not res.success
        after = _dataset_row(mgr, ds.dataset_id)
        assert after["status"] == "active"
        assert after["active_index"] == before["active_index"]
        assert es.aliases[_alias_target(mgr, ds.dataset_id)] == before["active_index"]
        assert _history(mgr, ds.dataset_id)[0]["status"] == "failed"

    def test_09_crash_after_alias_switch(self, tmp_path):
        """Alias already points at staging; record in_progress; dataset
        INGESTING.  Reconcile completes record FIRST then activates."""
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        prev = "financial-x-prev"
        staging = "financial-x-staging"
        alias = _alias_target(mgr, ds.dataset_id)
        _set_dataset(
            mgr, ds.dataset_id, status="active", active_index=prev,
            active_alias=alias, document_count=3,
        )
        ing, err = mgr.start_ingestion(ds.dataset_id)
        assert err is None
        mgr.note_staging_index(ing, staging)
        _set_dataset(mgr, ds.dataset_id, status="ingesting")

        res = mgr.reconcile_stuck_ingestions(
            lambda a: staging if a == alias else None
        )
        assert res[0]["action"] == "recovered"
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "active"
        assert row["active_index"] == staging
        hist = _history(mgr, ds.dataset_id)
        assert hist[0]["status"] == "completed"
        assert hist[0]["staging_index"] == staging

    def test_10_crash_after_record_completion(self, tmp_path):
        """Record already completed; dataset still INGESTING (crash before
        activation).  Reconcile activates it."""
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        prev = "financial-x-prev"
        staging = "financial-x-staging"
        alias = _alias_target(mgr, ds.dataset_id)
        _set_dataset(
            mgr, ds.dataset_id, status="active", active_index=prev,
            active_alias=alias, document_count=3,
        )
        ing, err = mgr.start_ingestion(ds.dataset_id)
        assert err is None
        mgr.note_staging_index(ing, staging)
        mgr.repo.complete_ingestion(
            ing, "completed", staging_index=staging, document_count=2,
        )
        _set_dataset(mgr, ds.dataset_id, status="ingesting")

        res = mgr.reconcile_stuck_ingestions(
            lambda a: staging if a == alias else None
        )
        assert res[0]["action"] == "recovered"
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "active"
        assert row["active_index"] == staging

    def test_11_crash_during_dataset_activation(self, tmp_path, monkeypatch):
        """Crash between record completion and activation: the next
        reconcile call must still recover (record completed → activate)."""
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        prev = "financial-x-prev"
        staging = "financial-x-staging"
        alias = _alias_target(mgr, ds.dataset_id)
        _set_dataset(
            mgr, ds.dataset_id, status="active", active_index=prev,
            active_alias=alias, document_count=3,
        )
        ing, err = mgr.start_ingestion(ds.dataset_id)
        assert err is None
        mgr.note_staging_index(ing, staging)
        _set_dataset(mgr, ds.dataset_id, status="ingesting")

        # First reconcile: record completes, but conditional_activate raises
        # (simulated crash during activation).
        orig_activate = mgr.repo.conditional_activate
        state = {"raised": False}

        def flaky_activate(*a, **kw):
            if not state["raised"]:
                state["raised"] = True
                raise RuntimeError("crash during dataset activation")
            return orig_activate(*a, **kw)

        monkeypatch.setattr(mgr.repo, "conditional_activate", flaky_activate)
        with pytest.raises(RuntimeError):
            mgr.reconcile_stuck_ingestions(
                lambda a: staging if a == alias else None
            )

        # Durable state after the simulated crash: record completed, dataset
        # still INGESTING.
        hist = _history(mgr, ds.dataset_id)
        assert hist[0]["status"] == "completed"
        assert _dataset_row(mgr, ds.dataset_id)["status"] == "ingesting"

        # Second reconcile recovers to ACTIVE.
        res = mgr.reconcile_stuck_ingestions(
            lambda a: staging if a == alias else None
        )
        assert res[0]["action"] == "recovered"
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "active"
        assert row["active_index"] == staging


# ---------------------------------------------------------------------------
# 12. Repeated reconciliation (idempotency)
# ---------------------------------------------------------------------------

class TestRepeatedReconcile:
    def test_12_repeated_reconcile_is_idempotent(self, tmp_path):
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        prev = "financial-x-prev"
        staging = "financial-x-staging"
        alias = _alias_target(mgr, ds.dataset_id)
        _set_dataset(
            mgr, ds.dataset_id, status="active", active_index=prev,
            active_alias=alias, document_count=3,
        )
        ing, err = mgr.start_ingestion(ds.dataset_id)
        assert err is None
        mgr.note_staging_index(ing, staging)
        _set_dataset(mgr, ds.dataset_id, status="ingesting")

        resolver = lambda a: staging if a == alias else None
        first = mgr.reconcile_stuck_ingestions(resolver)
        assert first and first[0]["action"] == "recovered"
        snapshot_row = _dataset_row(mgr, ds.dataset_id)
        snapshot_hist = _history(mgr, ds.dataset_id)

        # Second and third calls are no-ops.
        for _ in range(2):
            again = mgr.reconcile_stuck_ingestions(resolver)
            assert again == []
            assert _dataset_row(mgr, ds.dataset_id) == snapshot_row
            assert _history(mgr, ds.dataset_id) == snapshot_hist

    def test_12b_legacy_active_plus_in_progress_is_repaired(self, tmp_path):
        """The pre-6.3.1 legacy intermediate state (ACTIVE + open record)
        must now be repaired by reconcile."""
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        staging = "financial-x-staging"
        alias = _alias_target(mgr, ds.dataset_id)
        # Force the legacy state: dataset ACTIVE on staging, record open.
        _set_dataset(
            mgr, ds.dataset_id, status="active", active_index=staging,
            active_alias=alias, document_count=2,
        )
        with sqlite3.connect(mgr.repo.db_path) as conn:
            conn.execute(
                """INSERT INTO ingestion_history
                   (ingestion_id, dataset_id, source_filename, file_hash,
                    staging_index, previous_index, document_count, status,
                    error_message, created_at, completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                ("ing_legacy", ds.dataset_id, "f.json", "", staging,
                 None, 2, "in_progress", None, "2026-01-01T00:00:00Z", None),
            )

        res = mgr.reconcile_stuck_ingestions(
            lambda a: staging if a == alias else None
        )
        assert res and res[0]["action"] == "recovered"
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "active"
        assert row["active_index"] == staging
        hist = _history(mgr, ds.dataset_id)
        assert hist[0]["status"] == "completed"

        # Idempotent afterwards.
        assert mgr.reconcile_stuck_ingestions(
            lambda a: staging if a == alias else None
        ) == []


# ---------------------------------------------------------------------------
# 13. Alias resolver unavailable
# ---------------------------------------------------------------------------

class TestAliasResolverUnavailable:
    def test_13_unresolvable_alias_never_changes_state(self, tmp_path):
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        prev = "financial-x-prev"
        staging = "financial-x-staging"
        alias = _alias_target(mgr, ds.dataset_id)
        _set_dataset(
            mgr, ds.dataset_id, status="active", active_index=prev,
            active_alias=alias, document_count=3,
        )
        ing, err = mgr.start_ingestion(ds.dataset_id)
        assert err is None
        mgr.note_staging_index(ing, staging)
        _set_dataset(mgr, ds.dataset_id, status="ingesting")

        res = mgr.reconcile_stuck_ingestions(lambda a: None)
        assert res and res[0]["action"] == "ambiguous"
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] == "ingesting"
        assert row["active_index"] == prev
        hist = _history(mgr, ds.dataset_id)
        assert hist[0]["status"] == "in_progress"

    def test_13b_resolver_raises_is_treated_as_unavailable(self, tmp_path):
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        staging = "financial-x-staging"
        alias = _alias_target(mgr, ds.dataset_id)
        _set_dataset(
            mgr, ds.dataset_id, status="active", active_index=staging,
            active_alias=alias, document_count=2,
        )
        with sqlite3.connect(mgr.repo.db_path) as conn:
            conn.execute(
                """INSERT INTO ingestion_history
                   (ingestion_id, dataset_id, source_filename, file_hash,
                    staging_index, previous_index, document_count, status,
                    error_message, created_at, completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                ("ing_legacy2", ds.dataset_id, "f.json", "", staging,
                 None, 2, "in_progress", None, "2026-01-01T00:00:00Z", None),
            )

        def raising_resolver(alias):
            raise ConnectionError("ES down")

        res = mgr.reconcile_stuck_ingestions(raising_resolver)
        assert res and res[0]["action"] == "ambiguous"
        # Record remains open, dataset unchanged.
        assert _history(mgr, ds.dataset_id)[0]["status"] == "in_progress"
        assert _dataset_row(mgr, ds.dataset_id)["status"] == "active"


# ---------------------------------------------------------------------------
# 14. Staging metadata persistence failure aborts before bulk
# ---------------------------------------------------------------------------

class TestStagingMetadataDurability:
    def test_14a_false_return_prevents_bulk_and_alias(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        path = _write_docs(tmp_path)

        monkeypatch.setattr(mgr, "note_staging_index", lambda *a, **kw: False)
        res = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert not res.success
        assert "staging metadata persistence failed" in (res.error or "")
        assert es.bulk_calls == []
        assert _alias_target(mgr, ds.dataset_id) not in es.aliases

    def test_14b_repository_exception_prevents_bulk_and_alias(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        path = _write_docs(tmp_path)

        def boom(*a, **kw):
            raise sqlite3.OperationalError("disk I/O error")
        monkeypatch.setattr(mgr, "note_staging_index", boom)
        res = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert not res.success
        assert "staging metadata persistence failed" in (res.error or "")
        assert es.bulk_calls == []
        assert _alias_target(mgr, ds.dataset_id) not in es.aliases

    def test_14c_abort_leaves_no_active_dataset_or_alias(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        path = _write_docs(tmp_path)
        monkeypatch.setattr(mgr, "note_staging_index", lambda *a, **kw: False)

        res = mod.run_ingest(path, dataset_id=ds.dataset_id)
        assert not res.success
        row = _dataset_row(mgr, ds.dataset_id)
        assert row["status"] != "active"
        assert row["active_index"] in (None, "")
        hist = _history(mgr, ds.dataset_id)
        assert hist and hist[0]["status"] == "failed"


# ---------------------------------------------------------------------------
# 15. Concurrent ingestion attempts
# ---------------------------------------------------------------------------

class TestConcurrentAttempts:
    def test_15_second_start_rejected_while_ingesting(self, tmp_path):
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)
        ing1, err1 = mgr.start_ingestion(ds.dataset_id)
        assert err1 is None and ing1

        ing2, err2 = mgr.start_ingestion(ds.dataset_id)
        assert ing2 is None
        assert err2 and "concurrent ingestion attempt" in err2
        hist = _history(mgr, ds.dataset_id)
        assert len(hist) == 1
        assert hist[0]["ingestion_id"] == ing1

    def test_15b_concurrent_start_via_stale_status(self, tmp_path, monkeypatch):
        """Two callers read CREATED before either writes; the loser of the
        guarded UPDATE must get no record and no state change."""
        db = str(tmp_path / "ds.sqlite3")
        mgr = _mgr(db)
        ds = _make_dataset(mgr)

        # Pre-advance the row behind the first caller's back.
        with sqlite3.connect(mgr.repo.db_path) as conn:
            conn.execute(
                "UPDATE datasets SET status='ingesting' WHERE dataset_id=?",
                (ds.dataset_id,),
            )
        ing, err = mgr.start_ingestion(ds.dataset_id)
        assert ing is None
        assert "concurrent ingestion attempt" in (err or "")
        assert _history(mgr, ds.dataset_id) == []


# ---------------------------------------------------------------------------
# 16. CSV mapping persistence and manual preservation
# ---------------------------------------------------------------------------

class TestMappingPersistence:
    def _make_csv(self, tmp_path):
        csv_path = tmp_path / "tx.csv"
        csv_path.write_text(
            "date,type,amount,category,description,account\n"
            "2026-01-01,Income,100,Salary,wage,Bank\n"
            "2026-01-02,Expense,50,Rent,housing,Checking\n",
            encoding="utf-8",
        )
        return str(csv_path)

    def test_16a_repository_round_trip(self, tmp_path):
        db = str(tmp_path / "ds.sqlite3")
        repo = DatasetRepository(db)
        ds = repo.create_dataset(
            dataset_name="map", currency="IDR", allow_subunit=False,
        )
        mapping = {
            "source_to_canonical": {"date": "transaction_date"},
            "canonical_to_source": {"transaction_date": "date"},
            "issues": [],
            "auto": True,
        }
        policy = repo.persist_resolved_mapping(
            ds.dataset_id, mapping, {"amount": "decimal"},
        )
        assert policy == "persisted"
        stored = repo.get_dataset(ds.dataset_id)
        assert stored.column_mapping
        assert stored.column_mapping["canonical_to_source"]["transaction_date"] == "date"
        assert stored.value_type_hints.get("amount") == "decimal"

    def test_16b_manual_mapping_preserved(self, tmp_path):
        db = str(tmp_path / "ds.sqlite3")
        repo = DatasetRepository(db)
        manual = {
            "source_to_canonical": {"manual_date": "transaction_date"},
            "canonical_to_source": {"transaction_date": "manual_date"},
            "issues": [],
            "auto": False,
        }
        ds = repo.create_dataset(
            dataset_name="manual", currency="IDR", allow_subunit=False,
            column_mapping=manual,
        )
        auto = {
            "source_to_canonical": {"date": "transaction_date"},
            "canonical_to_source": {"transaction_date": "date"},
            "issues": [],
            "auto": True,
        }
        policy = repo.persist_resolved_mapping(
            ds.dataset_id, auto, {"amount": "decimal"},
        )
        assert policy == "preserved_manual"
        stored = repo.get_dataset(ds.dataset_id)
        # Manual mapping untouched.
        assert stored.column_mapping["canonical_to_source"]["transaction_date"] == "manual_date"
        # Hints still filled independently.
        assert stored.value_type_hints.get("amount") == "decimal"

    def test_16c_ingest_dataset_csv_persists_auto_mapping(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        csv_path = self._make_csv(tmp_path)

        res = mod.ingest_dataset_csv(csv_path, ds.dataset_id)
        assert res.success, res.error
        assert res.mapping_persistence == "persisted"
        row = _dataset_row(mgr, ds.dataset_id)
        stored_mapping = json.loads(row["column_mapping"])
        assert stored_mapping["canonical_to_source"]
        hints = json.loads(row["value_type_hints"])
        assert hints.get("amount")

    def test_16d_ingest_dataset_csv_preserves_manual_mapping(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        manual = {
            "source_to_canonical": {
                "date": "transaction_date",
                "type": "transaction_type",
                "amount": "amount",
                "category": "category",
                "description": "description",
                "account": "source_account",
            },
            "canonical_to_source": {
                "transaction_date": "date",
                "transaction_type": "type",
                "amount": "amount",
                "category": "category",
                "description": "description",
                "source_account": "account",
            },
            "issues": [],
            "auto": False,
        }
        ds = mgr.create_dataset(
            name="manualcsv", currency="IDR", allow_subunit=False,
            column_mapping=manual,
        )
        csv_path = self._make_csv(tmp_path)

        res = mod.ingest_dataset_csv(csv_path, ds.dataset_id)
        assert res.success, res.error
        assert res.mapping_persistence == "preserved_manual"
        row = _dataset_row(mgr, ds.dataset_id)
        stored = json.loads(row["column_mapping"])
        assert stored["canonical_to_source"]["transaction_date"] == "date"
        assert stored["auto"] is False

    def test_16e_capability_recompute_sees_persisted_mapping(
        self, tmp_path, monkeypatch
    ):
        """After ingest_dataset_csv the stored mapping must be readable by
        the capability recomputation path (synthetic profile rebuild)."""
        db = str(tmp_path / "ds.sqlite3")
        es = FakeESClient()
        mgr, mod = _patch_run_ingest(monkeypatch, tmp_path, db, es)
        ds = _make_dataset(mgr)
        csv_path = self._make_csv(tmp_path)

        res = mod.ingest_dataset_csv(csv_path, ds.dataset_id)
        assert res.success, res.error
        row = _dataset_row(mgr, ds.dataset_id)
        assert json.loads(row["column_mapping"])["canonical_to_source"]
        # The persisted profile reflects a recomputation that could read it.
        assert row["capability_profile"] not in (None, "", "{}")
