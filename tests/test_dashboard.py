"""Local dashboard API integration and runtime observation tests."""

import asyncio
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from financial_mcp.dashboard.__main__ import validate_bind_host
from financial_mcp.dashboard.app import (
    _Operation,
    _OperationStore,
    _UPLOAD_MAX_BYTES,
    _UPLOAD_REQUEST_MAX_BYTES,
    _cleanup_orphan_upload_directories,
    _create_upload_directory,
    _save_upload,
    create_app,
)
from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.runtime import RuntimeHeartbeat, discover_runtime_instances
from tests.test_phase631_recovery_gap_closure import FakeESClient, FakeIndices


class _DashboardIndices(FakeIndices):
    def get_alias(self, name=None, index=None):
        if name is not None:
            return super().get_alias(name=name)
        return {
            target: {
                "aliases": {
                    alias: {}
                    for alias, alias_target in self._c.aliases.items()
                    if alias_target == target
                }
            }
            for target in self._c.index_names
            if index is None or index == "financial-*"
        }


class _DashboardCat:
    def __init__(self, client):
        self.client = client

    def indices(self, index="*", format="json", h=""):
        return type("Response", (), {
            "body": [
                {
                    "health": "green",
                    "status": "open",
                    "index": name,
                    "uuid": f"uuid-{name}",
                    "pri": "1",
                    "rep": "0",
                    "docs.count": str(self.client._indexed_docs),
                    "docs.deleted": "0",
                    "store.size": "1kb",
                    "pri.store.size": "1kb",
                }
                for name in sorted(self.client.index_names)
                if (
                    index == "*"
                    or index == "financial-*" and name.startswith("financial-")
                    or index == name
                )
            ]
        })()


class _DashboardES(FakeESClient):
    def __init__(self, *, fail_bulk=False, bulk_gate=None):
        super().__init__()
        self._indices = _DashboardIndices(self)
        self.cat = _DashboardCat(self)
        self.fail_bulk = fail_bulk
        self.bulk_gate = bulk_gate

    def bulk(self, operations, **kwargs):
        if self.fail_bulk:
            raise RuntimeError("injected bulk failure")
        if self.bulk_gate is not None:
            started, proceed = self.bulk_gate
            started.set()
            if not proceed.wait(timeout=5):
                raise RuntimeError("injected bulk gate timed out")
        return super().bulk(operations, **kwargs)

    class _Cluster:
        def health(self, index=None, request_timeout=None):
            return type("Response", (), {
                "body": {"status": "green", "unassigned_shards": 0}
            })()

    @property
    def cluster(self):
        return self._Cluster()

    def search(self, index=None, body=None, **kwargs):
        docs = self.bulk_documents
        if body and "aggs" in body:
            aggregations = {}
            for transaction_type in ("Income", "Expense", "Transfer"):
                typed_docs = [
                    doc for doc in docs if doc.get("type") == transaction_type
                ]
                aggregations[f"pop_{transaction_type}"] = {
                    "doc_count": len(typed_docs),
                }
                aggregations[f"sc_{transaction_type}"] = {
                    "count": {
                        "value": sum(
                            doc.get("signed_amount") is not None
                            for doc in typed_docs
                        ),
                    },
                }
            return type("Response", (), {
                "body": {"aggregations": aggregations}
            })()
        size = (body or {}).get("size", len(docs))
        return type("Response", (), {
            "body": {
                "hits": {
                    "hits": [{"_source": doc} for doc in docs[:size]],
                },
            }
        })()


CSV_CONTENT = (
    "Date,Title,Amount,Type,Category,Account\n"
    "2026-02-03,Coffee,5000,Expense,Food,Wallet\n"
)


def _create_test_dataset(db_path: Path) -> str:
    manager = DatasetManager(db_path=str(db_path))
    dataset = manager.create_dataset(
        name="Dashboard test dataset",
        source_filename="transactions.csv",
        currency="IDR",
        allow_subunit=True,
    )
    manager.mark_validated(dataset.dataset_id)
    manager.repo.close()
    return dataset.dataset_id


def _poll_operation(client: TestClient, operation_id: str) -> dict:
    for _attempt in range(300):
        response = client.get(f"/api/jobs/{operation_id}")
        assert response.status_code == 200, response.text
        operation = response.json()
        if operation["status"] not in ("queued", "running"):
            return operation
        time.sleep(0.01)
    pytest.fail("dashboard ingestion operation did not complete")


def _dashboard_test_client(
    tmp_path, monkeypatch, *, fail_bulk=False, bulk_gate=None,
):
    db_path = tmp_path / "dashboard.sqlite3"
    dataset_id = _create_test_dataset(db_path)
    es = _DashboardES(fail_bulk=fail_bulk, bulk_gate=bulk_gate)

    import financial_mcp.datasets.manager as manager_module
    import financial_mcp.es_client as es_module
    import financial_mcp.ingest as ingest_module

    monkeypatch.setattr(
        ingest_module,
        "_dataset_manager",
        lambda: manager_module.DatasetManager(db_path=str(db_path)),
    )
    monkeypatch.setattr(ingest_module, "create_es_client", lambda: es)
    monkeypatch.setattr(es_module, "create_es_client", lambda: es)
    app = create_app(
        manager_factory=lambda: DatasetManager(db_path=str(db_path)),
        es_client_factory=lambda: es,
    )
    return (
        TestClient(
            app,
            base_url="http://127.0.0.1",
            headers={"Origin": "http://127.0.0.1"},
            client=("127.0.0.1", 50000),
        ),
        dataset_id,
        db_path,
        es,
    )


def test_dashboard_upload_runs_one_real_ingestion_and_recomputes_capabilities(
    tmp_path, monkeypatch,
):
    client, dataset_id, db_path, es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    with client:
        response = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        assert response.status_code == 202, response.text
        operation = _poll_operation(client, response.json()["operation_id"])

        assert operation["status"] == "completed"
        assert operation["document_count"] == 1
        assert len(es.bulk_documents) == 1
        document = es.bulk_documents[0]
        assert document["transaction_date"] == "2026-02-03"
        assert document["description"] == "Coffee"
        assert document["amount"] == 5000
        assert document["category"] == "Food"
        assert document["source_account"] == "Wallet"

        dataset_response = client.get(f"/api/datasets/{dataset_id}")
        assert dataset_response.status_code == 200
        dataset = dataset_response.json()
        assert dataset["status"] == "active"
        assert dataset["document_count"] == 1
        assert dataset["active_alias"] == f"financial-{dataset_id}-active"
        assert dataset["capability_profile"]["coverage_computed"] is True
        assert "transaction_date" in dataset["capability_profile"]["available_fields"]

        history_response = client.get(
            f"/api/datasets/{dataset_id}/ingestions",
        )
        assert history_response.status_code == 200
        history = history_response.json()["records"]
        assert len(history) == 1
        assert history[0]["status"] == "completed"
        assert history[0]["capability_status"] == "completed"
        assert history[0]["source_filename"] == "transactions.csv"
        assert history[0]["file_hash"] == hashlib.sha256(
            CSV_CONTENT.encode("utf-8")
        ).hexdigest()
        upload_directory = client.app.state.upload_directory

        registry = DatasetManager(db_path=str(db_path))
        try:
            persisted = registry.get_dataset(dataset_id)
            assert persisted.column_mapping is not None
            assert persisted.column_mapping["canonical_to_source"]["amount"] == "Amount"
            assert persisted.capability_profile is not None
            assert persisted.capability_profile.has_field("amount")
        finally:
            registry.repo.close()
    assert not upload_directory.exists()


def test_failed_dashboard_upload_is_recorded_without_open_attempt(
    tmp_path, monkeypatch,
):
    client, dataset_id, db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch, fail_bulk=True,
    )
    with client:
        response = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        assert response.status_code == 202, response.text
        operation = _poll_operation(client, response.json()["operation_id"])
        assert operation["status"] == "failed"
        assert operation["error_code"] == "ingestion_failed"

        history = client.get(
            f"/api/datasets/{dataset_id}/ingestions",
        ).json()["records"]
        assert len(history) == 1
        assert history[0]["status"] == "failed"
        assert history[0]["failure_summary"]

    registry = DatasetManager(db_path=str(db_path))
    try:
        assert registry.get_dataset(dataset_id).status == "failed"
        assert all(
            record.status != "in_progress"
            for record in registry.ingestion_history(dataset_id)
        )
        upload_directory = client.app.state.upload_directory
    finally:
        registry.repo.close()
    assert not upload_directory.exists()


def test_dashboard_mapping_resolution_retries_with_authoritative_mapping(
    tmp_path, monkeypatch,
):
    client, dataset_id, _db_path, es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    unknown_csv = (
        "when,what,value,kind,account\n"
        "2026-02-03,Coffee,5,Expense,Wallet\n"
    )
    with client:
        response = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", unknown_csv, "text/csv")},
        )
        assert response.status_code == 202, response.text
        operation = _poll_operation(client, response.json()["operation_id"])
        assert operation["status"] == "mapping_required"
        assert operation["mapping_resolution"]["source_columns"] == [
            "when", "what", "value", "kind", "account",
        ]
        assert not es.bulk_calls
        assert client.get(
            f"/api/datasets/{dataset_id}/ingestions",
        ).json()["count"] == 0

        retry = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            data={
                "mapping_choices": json.dumps({
                    "when": "transaction_date",
                    "what": "description",
                    "value": "amount",
                    "kind": "transaction_type",
                    "account": "source_account",
                }),
            },
            files={"file": ("transactions.csv", unknown_csv, "text/csv")},
        )
        assert retry.status_code == 202, retry.text
        completed = _poll_operation(client, retry.json()["operation_id"])
        assert completed["status"] == "completed"
        assert len(es.bulk_documents) == 1
        assert es.bulk_documents[0]["transaction_date"] == "2026-02-03"
        assert es.bulk_documents[0]["description"] == "Coffee"
        assert es.bulk_documents[0]["amount"] == 5
        assert es.bulk_documents[0]["type"] == "Expense"
        assert es.bulk_documents[0]["source_account"] == "Wallet"

        dataset = client.get(f"/api/datasets/{dataset_id}").json()
        assert dataset["status"] == "active"
        assert "transaction_date" in dataset["capability_profile"]["available_fields"]
        history = client.get(
            f"/api/datasets/{dataset_id}/ingestions",
        ).json()["records"]
        assert len(history) == 1
        assert history[0]["status"] == "completed"

    registry = DatasetManager(db_path=str(_db_path))
    try:
        mapping = registry.get_dataset(dataset_id).column_mapping
        assert mapping["auto"] is False
        assert mapping["canonical_to_source"]["transaction_type"] == "kind"
    finally:
        registry.repo.close()


def test_dashboard_health_and_runtime_endpoints_are_local_observations(
    tmp_path, monkeypatch,
):
    client, _dataset_id, _db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    with client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["sqlite"]["status"] == "ok"
        assert health.json()["elasticsearch"]["status"] == "ok"
        indices = client.get("/api/elasticsearch/indices")
        assert indices.status_code == 200
        assert indices.json()["physical_index_count"] == 0
        runtime = client.get("/api/mcp/runtime")
        assert runtime.status_code == 200
        assert runtime.json()["status"] in ("active", "stale", "not_observed")
        assert "does not verify" in runtime.json()["note"]
        page = client.get("/")
        assert page.status_code == 200
        assert "Ringkasan operasional" in page.text
        assert "setTimeout(" not in page.text
        assert "<script>" not in page.text
        assert "script-src 'self'; style-src 'self'" in page.headers[
            "content-security-policy"
        ]
        assert "access-control-allow-origin" not in page.headers
        assert client.get("/static/app.js").status_code == 200
        assert "setTimeout(" not in client.get("/static/app.js").text
        assert client.get("/static/app.css").status_code == 200


@pytest.mark.parametrize(
    ("column", "raw"),
    [
        ("capability_profile", "{broken"),
        ("locale", "xx_XX"),
        ("column_mapping", "{broken"),
        ("value_type_hints", "{broken"),
    ],
)
def test_dashboard_metadata_degradation_does_not_fail_readiness(
    tmp_path, monkeypatch, column, raw,
):
    import sqlite3

    client, dataset_id, db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            f"UPDATE datasets SET {column} = ? WHERE dataset_id = ?",
            (raw, dataset_id),
        )
        conn.commit()
    finally:
        conn.close()

    with client:
        health = client.get("/api/health")
        assert health.status_code == 200
        body = health.json()
        assert body["sqlite"]["status"] == "ok"
        assert body["elasticsearch"]["status"] == "ok"
        assert body["metadata"]["status"] == "degraded"
        assert body["corrupt_dataset_count"] == 1
        assert client.get("/api/ready").status_code == 200

        listed = client.get("/api/datasets").json()
        assert listed["count"] == 0
        assert listed["metadata_errors"][0]["dataset_id"] == dataset_id
        assert listed["metadata_errors"][0]["metadata_field"] == column


def test_dashboard_readiness_fails_when_elasticsearch_unavailable(tmp_path):
    db_path = tmp_path / "unavailable.sqlite3"
    manager = DatasetManager(db_path=str(db_path))
    manager.repo.close()
    app = create_app(
        manager_factory=lambda: DatasetManager(db_path=str(db_path)),
        es_client_factory=lambda: None,
    )
    with TestClient(
        app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
    ) as client:
        assert client.get("/api/ready").status_code == 503


def test_dashboard_can_register_a_dataset_in_the_sqlite_registry(
    tmp_path, monkeypatch,
):
    client, _dataset_id, _db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    with client:
        response = client.post(
            "/api/datasets",
            json={
                "name": "Created from dashboard",
                "description": "Synthetic test dataset",
                "currency": "USD",
                "allow_subunit": True,
            },
        )
        assert response.status_code == 201, response.text
        dataset = response.json()
        assert dataset["dataset_name"] == "Created from dashboard"
        assert dataset["status"] == "created"
        assert dataset["currency"] == "USD"
        assert dataset["allow_subunit"] is True

        registry = client.get("/api/datasets")
        assert registry.status_code == 200
        assert registry.json()["count"] == 2


def test_dashboard_rejects_cross_origin_mutations(tmp_path, monkeypatch):
    client, _dataset_id, _db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    with client:
        response = client.post(
            "/api/datasets",
            headers={"Origin": "https://example.invalid"},
            json={"name": "Not allowed"},
        )
    assert response.status_code == 403
    assert response.json()["code"] == "cross_origin_request"


def test_dashboard_rejects_non_loopback_host_headers(tmp_path, monkeypatch):
    client, _dataset_id, _db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    with client:
        response = client.get(
            "/api/datasets",
            headers={"Host": "attacker.example"},
        )
    assert response.status_code == 403
    assert response.json()["code"] == "local_host_required"


def _upload_scope(dataset_id, *, headers=(), client_host="127.0.0.1", server_host="127.0.0.1"):
    request_headers = [
        (b"host", b"127.0.0.1"),
        (b"origin", b"http://127.0.0.1"),
        (b"content-type", b"multipart/form-data; boundary=test"),
        *headers,
    ]
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"/api/datasets/{dataset_id}/ingestions",
        "raw_path": f"/api/datasets/{dataset_id}/ingestions".encode(),
        "query_string": b"",
        "headers": request_headers,
        "client": (client_host, 50000),
        "server": (server_host, 8765),
    }


async def _run_asgi_request(app, scope, receive):
    messages = []

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)
    return messages


def _response_status(messages):
    return next(
        message["status"]
        for message in messages
        if message["type"] == "http.response.start"
    )


def _response_json(messages):
    body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    return json.loads(body)


def test_upload_content_length_limit_rejects_before_reading_body():
    app = create_app()
    receive_calls = 0

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = _upload_scope(
        "dataset",
        headers=[
            (b"content-length", str(_UPLOAD_REQUEST_MAX_BYTES + 1).encode()),
        ],
    )
    messages = asyncio.run(_run_asgi_request(app, scope, receive))

    assert _response_status(messages) == 413
    assert _response_json(messages)["code"] == "upload_too_large"
    assert receive_calls == 0


def test_upload_without_content_length_is_bounded_while_streaming():
    app = create_app()
    prefix = (
        b"--test\r\n"
        b'Content-Disposition: form-data; name="file"; filename="large.csv"\r\n'
        b"Content-Type: text/csv\r\n\r\n"
    )
    remaining = _UPLOAD_REQUEST_MAX_BYTES + 1 - len(prefix)
    received = 0
    send_prefix = True

    async def receive():
        nonlocal remaining, received, send_prefix
        if send_prefix:
            send_prefix = False
            received += len(prefix)
            return {
                "type": "http.request",
                "body": prefix,
                "more_body": True,
            }
        if remaining <= 0:
            return {"type": "http.request", "body": b"", "more_body": False}
        chunk_size = min(64 * 1024, remaining)
        remaining -= chunk_size
        received += chunk_size
        return {
            "type": "http.request",
            "body": b"x" * chunk_size,
            "more_body": remaining > 0,
        }

    messages = asyncio.run(
        _run_asgi_request(app, _upload_scope("dataset"), receive)
    )

    assert _response_status(messages) == 413
    assert _response_json(messages)["code"] == "upload_too_large"
    assert _UPLOAD_REQUEST_MAX_BYTES < received <= _UPLOAD_REQUEST_MAX_BYTES + 64 * 1024


def test_upload_admission_limits_concurrency_before_reading_request_bodies():
    async def scenario():
        app = create_app()
        started = [asyncio.Event(), asyncio.Event()]
        never_release = asyncio.Event()
        receive_counts = [0, 0, 0]

        async def blocked_receive(index):
            async def receive():
                receive_counts[index] += 1
                started[index].set()
                await never_release.wait()
                return {"type": "http.request", "body": b"", "more_body": False}
            return receive

        first = asyncio.create_task(
            _run_asgi_request(
                app,
                _upload_scope("dataset-one"),
                await blocked_receive(0),
            )
        )
        second = asyncio.create_task(
            _run_asgi_request(
                app,
                _upload_scope("dataset-two"),
                await blocked_receive(1),
            )
        )
        await asyncio.wait_for(
            asyncio.gather(started[0].wait(), started[1].wait()),
            timeout=2,
        )

        async def rejected_receive():
            receive_counts[2] += 1
            return {"type": "http.request", "body": b"", "more_body": False}

        third_messages = await _run_asgi_request(
            app,
            _upload_scope("dataset-three"),
            rejected_receive,
        )
        assert _response_status(third_messages) == 503
        assert _response_json(third_messages)["code"] == "concurrent_upload_limit"
        assert receive_counts[2] == 0

        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        store = app.state.operation_store
        assert not store._active_uploads
        assert not store._upload_reservations

    asyncio.run(scenario())


def test_ingestion_queue_limit_is_reserved_before_upload_body():
    app = create_app()
    store = app.state.operation_store
    for index in range(8):
        dataset_id = f"queued-{index}"
        reservation_id = f"reservation-{index}"
        assert store.admit_upload(dataset_id, reservation_id) is None
        operation = _Operation(
            operation_id=f"operation-{index}",
            dataset_id=dataset_id,
            source_filename="transactions.csv",
            status="queued",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        store.accept_upload(reservation_id, operation)
        store.release_upload(reservation_id)

    receive_calls = 0

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    messages = asyncio.run(
        _run_asgi_request(
            app,
            _upload_scope("ninth-dataset"),
            receive,
        )
    )
    assert _response_status(messages) == 503
    assert _response_json(messages)["code"] == "ingestion_queue_full"
    assert receive_calls == 0


def test_upload_file_limit_and_server_generated_temp_path(tmp_path, monkeypatch):
    client, dataset_id, _db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    oversized_file = b"x" * (_UPLOAD_MAX_BYTES + 1)
    with client:
        response = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("../../traversal.csv", oversized_file, "text/csv")},
        )
        assert response.status_code == 413
        assert response.json()["detail"]["code"] == "upload_too_large"
        assert client.get(
            f"/api/datasets/{dataset_id}/ingestions",
        ).json()["count"] == 0
        assert list(client.app.state.upload_directory.iterdir()) == []
    assert not client.app.state.upload_directory.exists()
    assert not (tmp_path / "traversal.csv").exists()


def test_upload_filename_traversal_is_display_only_and_temp_files_are_removed(
    tmp_path, monkeypatch,
):
    client, dataset_id, _db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    with client:
        response = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={
                "file": (
                    r"..\..\private\transactions.csv",
                    CSV_CONTENT,
                    "text/csv",
                )
            },
        )
        operation = _poll_operation(client, response.json()["operation_id"])
        assert operation["status"] == "completed"
        record = client.get(
            f"/api/datasets/{dataset_id}/ingestions",
        ).json()["records"][0]
        assert record["source_filename"] == "transactions.csv"
        assert list(client.app.state.upload_directory.iterdir()) == []
    assert not client.app.state.upload_directory.exists()
    assert not (tmp_path / "private").exists()


def test_cancelled_upload_copy_removes_partial_server_temp_file(tmp_path):
    directory = _create_upload_directory(tmp_path)

    class CancelledUpload:
        closed = False

        async def read(self, _size):
            raise asyncio.CancelledError

        async def close(self):
            self.closed = True

    upload = CancelledUpload()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_save_upload(upload, directory))
    assert upload.closed
    assert list(directory.iterdir()) == []
    directory.rmdir()


def test_startup_cleans_only_orphaned_generated_upload_files(tmp_path, monkeypatch):
    import tempfile
    import financial_mcp.dashboard.app as dashboard_app

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    cleanup = dashboard_app._cleanup_orphan_upload_directories
    monkeypatch.setattr(
        dashboard_app,
        "_cleanup_orphan_upload_directories",
        lambda root=None: cleanup(
            root,
            pid_checker=lambda process_id: process_id == os.getpid(),
        ),
    )
    orphan = tmp_path / f"financial-mcp-dashboard-999999-{ 'a' * 32 }"
    orphan.mkdir()
    (orphan / "upload-AbCd1234.csv").write_text("orphan", encoding="utf-8")
    (orphan / "keep.txt").write_text("unrelated", encoding="utf-8")
    active = tmp_path / f"financial-mcp-dashboard-{os.getpid()}-{ 'b' * 32 }"
    active.mkdir()
    (active / "upload-AbCd1234.csv").write_text("active", encoding="utf-8")
    alive = tmp_path / f"financial-mcp-dashboard-{os.getpid()}-{ 'c' * 32 }"
    alive.mkdir()
    (alive / "upload-AbCd1234.csv").write_text("alive", encoding="utf-8")

    app = create_app()

    async def exercise_startup_cleanup():
        async with app.router.lifespan_context(app):
            assert not (orphan / "upload-AbCd1234.csv").exists()
            assert (orphan / "keep.txt").exists()
            assert (active / "upload-AbCd1234.csv").exists()
            assert (alive / "upload-AbCd1234.csv").exists()
            assert app.state.upload_directory.parent == tmp_path

    asyncio.run(exercise_startup_cleanup())
    assert not app.state.upload_directory.exists()


def test_dashboard_requires_origin_and_rejects_spoofed_loopback_host(tmp_path, monkeypatch):
    client, _dataset_id, _db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    originless = TestClient(
        client.app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
    )
    with originless:
        missing_origin = originless.post(
            "/api/datasets",
            json={"name": "Originless"},
        )
    assert missing_origin.status_code == 403
    assert missing_origin.json()["code"] == "cross_origin_request"

    remote_client = TestClient(
        client.app,
        base_url="http://127.0.0.1",
        headers={"Origin": "http://127.0.0.1"},
        client=("203.0.113.9", 50000),
    )
    with remote_client:
        spoofed = remote_client.get(
            "/api/datasets",
            headers={"Host": "localhost"},
        )
    assert spoofed.status_code == 403
    assert spoofed.json()["code"] == "local_host_required"


def test_dashboard_refuses_non_loopback_bind_and_server_scope(tmp_path):
    assert validate_bind_host("127.0.0.1") == "127.0.0.1"
    assert validate_bind_host("::1") == "::1"
    assert validate_bind_host("localhost") == "localhost"
    for host in ("0.0.0.0", "192.0.2.1", "dashboard.example"):
        with pytest.raises(ValueError, match="loopback"):
            validate_bind_host(host)

    app = create_app()
    calls = 0

    async def receive():
        nonlocal calls
        calls += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = _upload_scope("dataset", server_host="0.0.0.0")
    messages = asyncio.run(_run_asgi_request(app, scope, receive))
    assert _response_status(messages) == 403
    assert calls == 0


def test_dashboard_restart_keeps_history_and_does_not_reconcile_open_attempts(
    tmp_path, monkeypatch,
):
    client, dataset_id, db_path, es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    with client:
        response = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        operation = _poll_operation(client, response.json()["operation_id"])
        assert operation["status"] == "completed"
        manager = DatasetManager(db_path=str(db_path))
        open_dataset = manager.create_dataset(
            name="Open attempt after restart",
            currency="USD",
        )
        ingestion_id, error, _snapshot = manager.repo.start_ingestion_atomic(
            open_dataset.dataset_id,
            source_filename="pending.csv",
            file_hash="test-hash",
        )
        assert ingestion_id is not None
        assert error is None
        manager.repo.close()

    restarted_app = create_app(
        manager_factory=lambda: DatasetManager(db_path=str(db_path)),
        es_client_factory=lambda: es,
    )
    restarted = TestClient(
        restarted_app,
        base_url="http://127.0.0.1",
        headers={"Origin": "http://127.0.0.1"},
        client=("127.0.0.1", 50000),
    )
    with restarted:
        lost_job = restarted.get(f"/api/jobs/{operation['operation_id']}")
        assert lost_job.status_code == 404
        history = restarted.get(
            f"/api/datasets/{dataset_id}/ingestions",
        ).json()["records"]
        assert len(history) == 1
        assert history[0]["status"] == "completed"
        open_history = restarted.get(
            f"/api/datasets/{open_dataset.dataset_id}/ingestions",
        ).json()["records"]
        assert len(open_history) == 1
        assert open_history[0]["status"] == "in_progress"
        assert restarted.get(
            f"/api/datasets/{open_dataset.dataset_id}",
        ).json()["status"] == "ingesting"
        assert restarted.get(
            f"/api/jobs/{ingestion_id}",
        ).status_code == 404


def test_successful_es_result_with_inconsistent_metadata_needs_investigation(
    tmp_path, monkeypatch,
):
    client, dataset_id, _db_path, _es = _dashboard_test_client(
        tmp_path,
        monkeypatch,
    )
    app = create_app(
        manager_factory=lambda: DatasetManager(db_path=str(tmp_path / "dashboard.sqlite3")),
        es_client_factory=lambda: _DashboardES(),
        ingestion_callable=lambda *_args, **_kwargs: SimpleNamespace(
            success=True,
            ingestion_id="ing_metadata_mismatch",
            indexed_docs=1,
            metadata_persistence="failed: injected metadata failure",
            capability_recomputation="ok",
            metadata_consistency="inconsistent",
        ),
    )
    inconsistent_client = TestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"Origin": "http://127.0.0.1"},
        client=("127.0.0.1", 50000),
    )
    with inconsistent_client:
        response = inconsistent_client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        operation = _poll_operation(
            inconsistent_client,
            response.json()["operation_id"],
        )
        assert operation["status"] == "needs_investigation"
        assert operation["error_code"] == "metadata_inconsistent"
        assert "not confirmed" in operation["message"]


def test_dashboard_rejects_a_second_ingestion_for_a_running_dataset(
    tmp_path, monkeypatch,
):
    started = threading.Event()
    proceed = threading.Event()
    client, dataset_id, _db_path, _es = _dashboard_test_client(
        tmp_path,
        monkeypatch,
        bulk_gate=(started, proceed),
    )
    with client:
        first = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        assert first.status_code == 202, first.text
        assert started.wait(timeout=5)
        second = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        assert second.status_code == 409
        assert second.json()["code"] == "ingestion_already_running"
        proceed.set()
        operation = _poll_operation(client, first.json()["operation_id"])
        assert operation["status"] == "completed"


def test_runtime_heartbeat_is_written_discovered_and_removed(tmp_path):
    heartbeat = RuntimeHeartbeat(
        tmp_path,
        interval_seconds=60,
        process_id=12345,
        instance_id="dashboard-test-instance",
        package_version="test",
    )

    async def exercise_heartbeat():
        async with heartbeat:
            found = discover_runtime_instances(
                tmp_path,
                timeout_seconds=90,
                pid_checker=lambda _pid: True,
            )
            assert len(found) == 1
            assert found[0]["runtime_instance_id"] == "dashboard-test-instance"
            assert found[0]["status"] == "active"
            stale = discover_runtime_instances(
                tmp_path,
                timeout_seconds=30,
                now=datetime.now(timezone.utc) + timedelta(minutes=2),
                pid_checker=lambda _pid: True,
            )
            assert len(stale) == 1
            assert stale[0]["status"] == "stale"

    asyncio.run(exercise_heartbeat())
    assert list(tmp_path.glob("mcp-*.json")) == []


# --- Milestone 7.11: runtime heartbeat fail-open -------------------------

def test_runtime_heartbeat_startup_failure_does_not_block_mcp_lifespan(
    tmp_path, monkeypatch,
):
    import logging
    from financial_mcp.server import _mcp_lifespan
    from financial_mcp import runtime as runtime_module

    unwritable = tmp_path / "not-a-directory"
    unwritable.write_text("file", encoding="utf-8")
    monkeypatch.setenv("FINANCIAL_MCP_RUNTIME_DIR", str(unwritable))
    warnings = []
    monkeypatch.setattr(
        runtime_module.logger, "warning",
        lambda msg, *args: warnings.append(msg % args if args else msg),
    )

    async def run_lifespan():
        async with _mcp_lifespan(None):  # type: ignore[arg-type]
            assert True

    asyncio.run(run_lifespan())
    assert any("heartbeat" in message for message in warnings)


def test_runtime_heartbeat_write_failure_after_startup_keeps_mcp_running(
    tmp_path, monkeypatch,
):
    from financial_mcp.server import _mcp_lifespan
    from financial_mcp import runtime as runtime_module

    monkeypatch.setenv("FINANCIAL_MCP_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("FINANCIAL_MCP_HEARTBEAT_INTERVAL_SECONDS", "0.01")
    monkeypatch.setenv("FINANCIAL_MCP_HEARTBEAT_TIMEOUT_SECONDS", "30")
    original = runtime_module.RuntimeHeartbeat._write_record
    calls = {"count": 0}
    warnings = []

    def flaky_write(self):
        calls["count"] += 1
        if calls["count"] > 1:
            raise OSError("disk full")
        return original(self)

    monkeypatch.setattr(
        runtime_module.RuntimeHeartbeat, "_write_record", flaky_write,
    )
    monkeypatch.setattr(
        runtime_module.logger, "warning",
        lambda msg, *args: warnings.append(msg % args if args else msg),
    )

    async def run_lifespan():
        async with _mcp_lifespan(None):  # type: ignore[arg-type]
            await asyncio.sleep(0.05)
            assert calls["count"] > 1

    asyncio.run(run_lifespan())
    assert any("refresh" in message for message in warnings)


def test_runtime_heartbeat_background_task_failure_shutdown_is_safe(
    tmp_path, monkeypatch,
):
    from financial_mcp.server import _mcp_lifespan
    from financial_mcp import runtime as runtime_module

    monkeypatch.setenv("FINANCIAL_MCP_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("FINANCIAL_MCP_HEARTBEAT_INTERVAL_SECONDS", "0.01")
    monkeypatch.setenv("FINANCIAL_MCP_HEARTBEAT_TIMEOUT_SECONDS", "30")

    async def exploding_loop(self):
        await asyncio.sleep(0.01)
        raise RuntimeError("background task failed")

    monkeypatch.setattr(
        runtime_module.RuntimeHeartbeat, "_heartbeat_loop", exploding_loop,
    )

    async def run_lifespan():
        async with _mcp_lifespan(None):  # type: ignore[arg-type]
            await asyncio.sleep(0.02)

    asyncio.run(run_lifespan())


def test_runtime_heartbeat_cleanup_preserves_other_instance_record(tmp_path):
    first = RuntimeHeartbeat(
        tmp_path,
        interval_seconds=60,
        process_id=12345,
        instance_id="instance-a",
        package_version="test",
    )
    second = RuntimeHeartbeat(
        tmp_path,
        interval_seconds=60,
        process_id=12345,
        instance_id="instance-b",
        package_version="test",
    )

    async def exercise():
        async with first:
            async with second:
                pass
            remaining = list(tmp_path.glob("mcp-*.json"))
            assert [path.name for path in remaining] == [
                f"mcp-12345-instance-a.json",
            ]

    asyncio.run(exercise())
    assert list(tmp_path.glob("mcp-*.json")) == []


# --- Milestone 7.13: ambiguous ingestion classification -----------------

def _ambiguous_ingestion_app(tmp_path, dataset_id, monkeypatch, **kwargs):
    db_path = tmp_path / "dashboard.sqlite3"
    manager = DatasetManager(db_path=str(db_path))
    ingestion_id, error, _snapshot = manager.repo.start_ingestion_atomic(
        dataset_id,
        source_filename="transactions.csv",
        file_hash="hash",
    )
    assert ingestion_id is not None and error is None
    manager.repo.close()
    return ingestion_id, create_app(
        manager_factory=lambda: DatasetManager(db_path=str(db_path)),
        es_client_factory=lambda: _DashboardES(),
        **kwargs,
    )


def test_ambiguous_alias_switch_is_needs_investigation_without_mutation(
    tmp_path, monkeypatch,
):
    client, dataset_id, db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    ingestion_id, app = _ambiguous_ingestion_app(
        tmp_path, dataset_id, monkeypatch,
        ingestion_callable=lambda *_args, **_kwargs: SimpleNamespace(
            success=False,
            ingestion_id=None,
            indexed_docs=0,
            metadata_persistence=(
                "left for recovery: alias switch outcome "
                "'update_outcome_unknown' is ambiguous; run the "
                "reconcile_ingestions tool to resolve"
            ),
            capability_recomputation=None,
            metadata_consistency=None,
        ),
    )
    ambiguous_client = TestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"Origin": "http://127.0.0.1"},
        client=("127.0.0.1", 50000),
    )
    with ambiguous_client:
        response = ambiguous_client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        assert response.status_code == 202, response.text
        operation = _poll_operation(ambiguous_client, response.json()["operation_id"])
        assert operation["status"] == "needs_investigation"
        assert operation["error_code"] == "ingestion_state_ambiguous"
        assert "reconcile" in operation["message"]

        manager = DatasetManager(db_path=str(db_path))
        try:
            record = manager.repo.get_ingestion(ingestion_id)
            assert record is not None and record.status == "in_progress"
            assert manager.get_dataset(dataset_id).status == "ingesting"
        finally:
            manager.repo.close()


def test_pipeline_exception_with_open_attempt_is_needs_investigation(
    tmp_path, monkeypatch,
):
    _client, dataset_id, db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    ingestion_id, app = _ambiguous_ingestion_app(
        tmp_path, dataset_id, monkeypatch,
        ingestion_callable=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("pipeline blew up"),
        ),
    )
    ambiguous_client = TestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"Origin": "http://127.0.0.1"},
        client=("127.0.0.1", 50000),
    )
    with ambiguous_client:
        response = ambiguous_client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        assert response.status_code == 202, response.text
        operation = _poll_operation(ambiguous_client, response.json()["operation_id"])
        assert operation["status"] == "needs_investigation"
        assert operation["error_code"] == "ingestion_state_ambiguous"

        manager = DatasetManager(db_path=str(db_path))
        try:
            record = manager.repo.get_ingestion(ingestion_id)
            assert record is not None and record.status == "in_progress"
            assert manager.get_dataset(dataset_id).status == "ingesting"
        finally:
            manager.repo.close()


def test_definitive_failure_with_closed_record_stays_failed(
    tmp_path, monkeypatch,
):
    client, dataset_id, db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    manager = DatasetManager(db_path=str(db_path))
    ingestion_id, error, _snapshot = manager.repo.start_ingestion_atomic(
        dataset_id,
        source_filename="transactions.csv",
        file_hash="hash",
    )
    assert ingestion_id is not None and error is None
    outcome = manager.finish_ingestion_failure(
        dataset_id, ingestion_id, "boom",
    )
    assert outcome == "ok"
    manager.repo.close()
    app = create_app(
        manager_factory=lambda: DatasetManager(db_path=str(db_path)),
        es_client_factory=lambda: _DashboardES(),
        ingestion_callable=lambda *_args, **_kwargs: SimpleNamespace(
            success=False,
            ingestion_id=ingestion_id,
            indexed_docs=0,
            metadata_persistence="ok",
            capability_recomputation=None,
            metadata_consistency=None,
        ),
    )
    failed_client = TestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"Origin": "http://127.0.0.1"},
        client=("127.0.0.1", 50000),
    )
    with failed_client:
        response = failed_client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        operation = _poll_operation(failed_client, response.json()["operation_id"])
        assert operation["status"] == "failed"
        assert operation["error_code"] == "ingestion_failed"


# --- Milestone 7.14: upload parser memory profile -----------------------

def test_upload_multipart_parser_spools_at_one_mebibyte():
    from financial_mcp.dashboard.app import _DashboardMultipartParser

    assert _DashboardMultipartParser.spool_max_size == 1024 * 1024
    assert _DashboardMultipartParser.spool_max_size < _UPLOAD_REQUEST_MAX_BYTES


def test_runtime_heartbeat_cleanup_ignores_non_dict_json(tmp_path):
    for payload in ('["not", "a", "dict"]', '"scalar"', "42", "null"):
        heartbeat = RuntimeHeartbeat(
            tmp_path,
            interval_seconds=60,
            process_id=12345,
            instance_id="non-dict-instance",
            package_version="test",
        )

        async def exercise(heartbeat=heartbeat, payload=payload):
            async with heartbeat:
                heartbeat.path.write_text(payload, encoding="utf-8")

        asyncio.run(exercise())
        assert heartbeat.path.exists()
        heartbeat.path.unlink()


def test_runtime_heartbeat_cleanup_ignores_malformed_json(tmp_path):
    heartbeat = RuntimeHeartbeat(
        tmp_path,
        interval_seconds=60,
        process_id=12345,
        instance_id="malformed-instance",
        package_version="test",
    )

    async def exercise():
        async with heartbeat:
            heartbeat.path.write_text("{not valid json", encoding="utf-8")

    asyncio.run(exercise())
    assert heartbeat.path.exists()


def test_runtime_heartbeat_cleanup_survives_unlink_failure(tmp_path, monkeypatch):
    heartbeat = RuntimeHeartbeat(
        tmp_path,
        interval_seconds=60,
        process_id=12345,
        instance_id="unlink-failure-instance",
        package_version="test",
    )

    def deny_unlink(self, missing_ok=False):
        raise PermissionError("denied")

    async def exercise():
        async with heartbeat:
            monkeypatch.setattr(Path, "unlink", deny_unlink)

    asyncio.run(exercise())
    assert heartbeat.path.exists()


def test_runtime_heartbeat_cleanup_never_deletes_other_instance_record(tmp_path):
    heartbeat = RuntimeHeartbeat(
        tmp_path,
        interval_seconds=60,
        process_id=12345,
        instance_id="owner-instance",
        package_version="test",
    )
    other_path = tmp_path / "mcp-12345-other-instance.json"
    other_path.write_text(
        json.dumps({
            "pid": 12345,
            "runtime_instance_id": "other-instance",
            "started_at": "2026-01-01T00:00:00Z",
            "heartbeat_at": "2026-01-01T00:00:00Z",
            "version": "test",
        }),
        encoding="utf-8",
    )

    async def exercise():
        async with heartbeat:
            heartbeat.path.write_text(
                json.dumps({
                    "pid": 12345,
                    "runtime_instance_id": "other-instance",
                    "started_at": "2026-01-01T00:00:00Z",
                    "heartbeat_at": "2026-01-01T00:00:00Z",
                    "version": "test",
                }),
                encoding="utf-8",
            )

    asyncio.run(exercise())
    assert other_path.exists()
    assert heartbeat.path.exists()


def test_mcp_lifespan_preserves_lifecycle_exception(tmp_path, monkeypatch):
    from financial_mcp.server import _mcp_lifespan

    monkeypatch.setenv("FINANCIAL_MCP_RUNTIME_DIR", str(tmp_path))

    async def run_lifespan():
        async with _mcp_lifespan(None):  # type: ignore[arg-type]
            raise ValueError("mcp lifecycle failure")

    with pytest.raises(ValueError, match="mcp lifecycle failure"):
        asyncio.run(run_lifespan())
    assert list(tmp_path.glob("mcp-*.json")) == []


def test_latest_ingestion_uses_insertion_order_not_history_ordering(
    tmp_path, monkeypatch,
):
    _client, dataset_id, db_path, _es = _dashboard_test_client(
        tmp_path, monkeypatch,
    )
    manager = DatasetManager(db_path=str(db_path))
    legacy_id, legacy_error, _snapshot = manager.repo.start_ingestion_atomic(
        dataset_id,
        source_filename="legacy.csv",
        file_hash="legacy-hash",
    )
    assert legacy_id is not None and legacy_error is None
    manager.repo.complete_ingestion(legacy_id, "completed")
    manager.repo.conn.execute(
        "UPDATE ingestion_history SET created_at='in_progress' "
        "WHERE ingestion_id=?",
        (legacy_id,),
    )
    manager.repo.conn.commit()

    # Starting a new attempt requires the dataset to leave COMPLETED; reset it
    # to a state that allows a fresh ingestion while keeping the legacy row.
    manager.repo.conn.execute(
        "UPDATE datasets SET status='validated' WHERE dataset_id=?",
        (dataset_id,),
    )
    manager.repo.conn.commit()
    newer_id, newer_error, _snapshot = manager.repo.start_ingestion_atomic(
        dataset_id,
        source_filename="newer.csv",
        file_hash="newer-hash",
    )
    assert newer_id is not None and newer_error is None
    manager.repo.close()

    # History presentation ordering puts the malformed legacy record first.
    history_manager = DatasetManager(db_path=str(db_path))
    try:
        ordered = history_manager.ingestion_history(dataset_id)
        assert [record.ingestion_id for record in ordered] == [
            legacy_id, newer_id,
        ]
        assert history_manager.latest_ingestion(dataset_id).ingestion_id == newer_id
    finally:
        history_manager.repo.close()

    app = create_app(
        manager_factory=lambda: DatasetManager(db_path=str(db_path)),
        es_client_factory=lambda: _DashboardES(),
        ingestion_callable=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("pipeline blew up"),
        ),
    )
    client = TestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"Origin": "http://127.0.0.1"},
        client=("127.0.0.1", 50000),
    )
    with client:
        response = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        assert response.status_code == 202, response.text
        operation = _poll_operation(client, response.json()["operation_id"])
        assert operation["status"] == "needs_investigation"
        assert operation["error_code"] == "ingestion_state_ambiguous"
        assert operation["ingestion_id"] == newer_id
        assert operation["ingestion_id"] != legacy_id
