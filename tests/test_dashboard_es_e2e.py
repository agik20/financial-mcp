"""Real Elasticsearch end-to-end acceptance tests for the dashboard.

These tests are opt-in and run only in the dedicated disposable CI job.
Cleanup deletes only exact physical indices this test explicitly recorded
as owned; concurrent or pre-existing indices are left untouched.
"""

import logging
import time
from pathlib import Path

import pytest
from elasticsearch import Elasticsearch
from fastapi.testclient import TestClient

from financial_mcp.config import dataset_alias_name
from financial_mcp.dashboard.app import create_app
from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.es_integration import (
    ElasticsearchIntegrationConfigError,
    require_integration_environment,
    verify_cluster_identity,
)
from financial_mcp.es_client import create_es_client

CSV_CONTENT = (
    "Date,Title,Amount,Type,Category,Account\n"
    "2026-02-03,Coffee,5000,Expense,Food,Wallet\n"
    "2026-02-04,Salary,20000000,Income,Salary,Bank\n"
)

AMBIGUOUS_CSV = (
    "Date,Title,Amount,Category\n"
    "2026-02-03,Coffee,5000,Food\n"
)

logger = logging.getLogger(__name__)


def _poll_operation(client: TestClient, operation_id: str) -> dict:
    for _attempt in range(600):
        response = client.get(f"/api/jobs/{operation_id}")
        assert response.status_code == 200, response.text
        operation = response.json()
        if operation["status"] not in ("queued", "running"):
            return operation
        time.sleep(0.05)
    pytest.fail("dashboard ingestion operation did not complete")


def _delete_owned_indices(client, owned: set[str]) -> None:
    """Delete only indices this test recorded as its own."""
    for name in sorted(owned):
        if not name or name.startswith("_") or any(c in name for c in "*?[]"):
            raise ElasticsearchIntegrationConfigError(
                f"refusing to delete invalid physical index name {name!r}",
            )
        if not name.startswith("financial-"):
            raise ElasticsearchIntegrationConfigError(
                f"refusing to delete unowned index name {name!r}",
            )
        try:
            exists = bool(client.indices.exists(index=name))
        except Exception as exc:
            raise RuntimeError(
                f"failed to verify ownership before deleting {name}",
            ) from exc
        if not exists:
            continue
        try:
            client.indices.delete(index=name, ignore_unavailable=False)
        except Exception as exc:
            raise RuntimeError(f"failed to delete owned index {name}") from exc


def _cleanup_and_close_es_client(client) -> None:
    cleanup_error = None
    try:
        _delete_owned_indices(client, getattr(client, "owned_indices", set()))
    except BaseException as exc:
        cleanup_error = exc
        raise
    finally:
        try:
            client.close()
        except Exception:
            if cleanup_error is None:
                raise
            logger.exception(
                "Failed to close Elasticsearch client after index cleanup failed",
            )


@pytest.fixture
def es_client():
    endpoint, cluster_name, cluster_uuid, server_version = (
        require_integration_environment()
    )
    client = Elasticsearch(
        hosts=[endpoint],
        request_timeout=10,
        max_retries=0,
        retry_on_timeout=False,
    )
    try:
        info = verify_cluster_identity(
            client.info(),
            expected_cluster_name=cluster_name,
            expected_cluster_uuid=cluster_uuid,
            expected_version=server_version,
        )
    except BaseException as verification_error:
        try:
            client.close()
        except BaseException as close_error:
            logger.exception(
                "Failed to close Elasticsearch client after identity verification failed",
            )
            raise verification_error from close_error
        raise
    print(
        "Elasticsearch integration identity:",
        f"cluster_name={info['cluster_name']}",
        f"cluster_uuid={info['cluster_uuid']}",
        f"server_version={info['server_version']}",
    )
    # Ownership is tracked explicitly per test via ``es_client.owned_indices``.
    # We never derive "what to delete" from a before/after cluster snapshot:
    # another process may create financial-* indices concurrently, and a
    # snapshot diff would delete those unrelated indices too.
    client.owned_indices: set[str] = set()
    try:
        yield client
    finally:
        _cleanup_and_close_es_client(client)


def _dashboard_client(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "e2e.sqlite3"
    manager = DatasetManager(db_path=str(db_path))
    dataset = manager.create_dataset(
        name="E2E real ES dataset",
        source_filename="transactions.csv",
        currency="IDR",
        allow_subunit=True,
    )
    manager.mark_validated(dataset.dataset_id)
    manager.repo.close()

    # The ingestion worker resolves its own DatasetManager via this
    # indirection; point it at the same isolated SQLite file as the app.
    import financial_mcp.ingest as ingest_module

    monkeypatch.setattr(
        ingest_module,
        "_dataset_manager",
        lambda: DatasetManager(db_path=str(db_path)),
    )

    app = create_app(
        manager_factory=lambda: DatasetManager(db_path=str(db_path)),
        es_client_factory=create_es_client,
    )
    client = TestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"Origin": "http://127.0.0.1"},
        client=("127.0.0.1", 50000),
    )
    return client, dataset.dataset_id, db_path


def _record_owned_index(es, dataset_id: str, target: str) -> None:
    """Record *target* as owned by this test only when it is a genuine
    dataset-scoped physical index created by this run's ingestion."""
    assert target.startswith(f"financial-{dataset_id}"), target
    es.owned_indices.add(target)


@pytest.mark.integration
def test_dashboard_ingests_csv_into_real_elasticsearch(tmp_path, monkeypatch, es_client):
    es = es_client
    client, dataset_id, db_path = _dashboard_client(tmp_path, monkeypatch)
    alias = dataset_alias_name(dataset_id)

    with client:
        health = client.get("/api/health")
        assert health.status_code == 200, health.text
        assert health.json()["elasticsearch"]["status"] == "ok", health.text

        response = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("transactions.csv", CSV_CONTENT, "text/csv")},
        )
        assert response.status_code == 202, response.text
        operation = _poll_operation(client, response.json()["operation_id"])
        assert operation["status"] == "completed", operation
        assert operation["document_count"] == 2

        alias_info = es.indices.get_alias(name=alias)
        assert alias_info, f"alias {alias} not found in real ES"
        targets = list(alias_info.keys())
        assert len(targets) == 1
        target = targets[0]
        assert target.startswith(f"financial-{dataset_id}")

        # This ingestion created *target*; record ownership so teardown
        # deletes only what this test proved it created.
        _record_owned_index(es, dataset_id, target)

        es.indices.refresh(index=target)
        assert es.count(index=target)["count"] == 2

        hits = es.search(
            index=alias,
            body={"query": {"match_all": {}}, "size": 10},
        )
        docs = [hit["_source"] for hit in hits["hits"]["hits"]]
        assert len(docs) == 2
        assert {doc["description"] for doc in docs} == {"Coffee", "Salary"}
        assert {doc["amount"] for doc in docs} == {5000, 20000000}
        aggregated = es.search(
            index=target,
            body={
                "size": 0,
                "aggs": {
                    "amount_total": {"sum": {"field": "amount"}},
                },
            },
        )
        assert aggregated["aggregations"]["amount_total"]["value"] == 20000000 + 5000

        catalog = client.get("/api/elasticsearch/indices")
        assert catalog.status_code == 200, catalog.text
        rows = {row["index"]: row for row in catalog.json()["indices"]}
        assert target in rows
        assert rows[target]["docs_count"] == 2
        assert f"{dataset_id}:{alias}" in rows[target]["active_alias_targets"]

        dataset = client.get(f"/api/datasets/{dataset_id}").json()
        assert dataset["status"] == "active"
        assert dataset["document_count"] == 2
        assert dataset["active_alias"] == alias

    manager = DatasetManager(db_path=str(db_path))
    try:
        assert manager.get_dataset(dataset_id).status == "active"
    finally:
        manager.repo.close()


@pytest.mark.integration
def test_dashboard_reports_mapping_required_for_ambiguous_csv(tmp_path, monkeypatch, es_client):
    es = es_client
    client, dataset_id, _db_path = _dashboard_client(tmp_path, monkeypatch)
    alias = dataset_alias_name(dataset_id)
    with client:
        response = client.post(
            f"/api/datasets/{dataset_id}/ingestions",
            files={"file": ("ambiguous.csv", AMBIGUOUS_CSV, "text/csv")},
        )
        assert response.status_code == 202, response.text
        operation = _poll_operation(client, response.json()["operation_id"])
        assert operation["status"] == "mapping_required", operation
        assert operation["error_code"] == "mapping_required"
        assert operation["mapping_resolution"] is not None
        assert not es.indices.exists_alias(name=alias)


class _FakeIndices:
    def __init__(self):
        self.deleted: list[str] = []
        self.existing = {
            "financial-ds_concurrent-20260101-000000",
            "financial-ds_preexisting-20260101-000000",
        }

    def delete(self, index, ignore_unavailable=False):
        self.deleted.append(index)
        self.existing.discard(index)

    def exists(self, index):
        return index in self.existing


class _FakeES:
    def __init__(self):
        self.indices = _FakeIndices()
        self.closed = False

    def close(self):
        self.closed = True


def test_cleanup_deletes_only_owned_indices_not_concurrent_ones():
    """Regression: teardown must not delete financial-* indices that appeared
    during the run but were not created by this test (e.g. another process
    ingesting concurrently)."""
    es = _FakeES()
    owned = {"financial-ds_owned-20260101-000000"}
    es.indices.existing = {
        "financial-ds_owned-20260101-000000",
        "financial-ds_concurrent-20260101-000000",
    }

    _delete_owned_indices(es, owned)

    assert es.indices.deleted == ["financial-ds_owned-20260101-000000"]
    assert "financial-ds_concurrent-20260101-000000" in es.indices.existing


@pytest.mark.parametrize(
    "owned",
    [
        {"financial-*"},
        {"unowned-index"},
    ],
)
def test_cleanup_rejects_wildcards_and_unowned_names(owned):
    es = _FakeES()
    with pytest.raises(ElasticsearchIntegrationConfigError):
        _delete_owned_indices(es, owned)


def test_cleanup_surfaces_delete_errors():
    class DeleteFailureIndices(_FakeIndices):
        def delete(self, index, ignore_unavailable=False):
            raise RuntimeError("delete failed")

    es = _FakeES()
    es.indices = DeleteFailureIndices()
    es.indices.existing = {"financial-ds_owned-20260101-000000"}

    with pytest.raises(RuntimeError, match="failed to delete owned index"):
        _delete_owned_indices(
            es,
            {"financial-ds_owned-20260101-000000"},
        )


def test_cleanup_surfaces_ownership_verification_errors():
    class ExistsFailureIndices(_FakeIndices):
        def exists(self, index):
            raise RuntimeError("exists failed")

    es = _FakeES()
    es.indices = ExistsFailureIndices()
    with pytest.raises(RuntimeError, match="failed to verify ownership"):
        _delete_owned_indices(
            es,
            {"financial-ds_owned-20260101-000000"},
        )
    assert es.indices.deleted == []


def test_cleanup_failure_still_closes_client(monkeypatch):
    es = _FakeES()

    def fail_cleanup(_client, _owned):
        raise RuntimeError("cleanup failed")

    monkeypatch.setitem(
        _cleanup_and_close_es_client.__globals__,
        "_delete_owned_indices",
        fail_cleanup,
    )

    with pytest.raises(RuntimeError, match="cleanup failed"):
        _cleanup_and_close_es_client(es)
    assert es.closed


def test_cleanup_failure_remains_primary_if_client_close_also_fails(
    monkeypatch,
    caplog,
):
    es = _FakeES()
    close_attempted = []

    def fail_cleanup(_client, _owned):
        raise RuntimeError("cleanup failed")

    def fail_close():
        close_attempted.append(True)
        raise OSError("close failed")

    monkeypatch.setitem(
        _cleanup_and_close_es_client.__globals__,
        "_delete_owned_indices",
        fail_cleanup,
    )
    monkeypatch.setattr(es, "close", fail_close)

    with pytest.raises(RuntimeError, match="cleanup failed"):
        _cleanup_and_close_es_client(es)
    assert close_attempted
    assert "Failed to close Elasticsearch client after index cleanup failed" in caplog.text
    assert "close failed" in caplog.text


def test_fixture_preserves_identity_failure_if_client_close_fails(monkeypatch):
    class CloseFailure(RuntimeError):
        pass

    class FakeClient:
        closed = False

        def info(self):
            return {
                "cluster_name": "wrong-cluster",
                "cluster_uuid": "uuid-1",
                "version": {"number": "8.17.0"},
            }

        def close(self):
            self.closed = True
            raise CloseFailure("close failed")

    client = FakeClient()
    fixture_globals = es_client.__wrapped__.__globals__
    monkeypatch.setitem(
        fixture_globals,
        "require_integration_environment",
        lambda: ("http://127.0.0.1:9200", "ci-cluster", "uuid-1", "8.17.0"),
    )
    monkeypatch.setitem(fixture_globals, "Elasticsearch", lambda **_kwargs: client)

    with pytest.raises(
        ElasticsearchIntegrationConfigError,
        match="cluster name mismatch",
    ) as raised:
        next(es_client.__wrapped__())

    assert client.closed
    assert isinstance(raised.value.__cause__, CloseFailure)
