"""Real Elasticsearch end-to-end acceptance test for the dashboard.

Skipped automatically when no Elasticsearch node is reachable at ES_HOST
(default http://localhost:9200). Cleanup deletes only the physical indices
this test explicitly recorded as owned; pre-existing indices and indices
created concurrently by other processes are left untouched.
"""

import time
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from financial_mcp.config import ES_HOST, dataset_alias_name
from financial_mcp.dashboard.app import create_app
from financial_mcp.datasets.manager import DatasetManager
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


def _es_or_skip() -> None:
    try:
        with urllib.request.urlopen(
            f"{ES_HOST.rstrip('/')}/_cluster/health", timeout=3,
        ):
            return
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Elasticsearch not reachable at {ES_HOST}: {exc}")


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
        try:
            client.indices.delete(index=name, ignore_unavailable=True)
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture
def es_client():
    _es_or_skip()
    client = create_es_client()
    if client is None:
        pytest.skip(f"Elasticsearch client unavailable for {ES_HOST}")
    # Ownership is tracked explicitly per test via ``es_client.owned_indices``.
    # We never derive "what to delete" from a before/after cluster snapshot:
    # another process may create financial-* indices concurrently, and a
    # snapshot diff would delete those unrelated indices too.
    client.owned_indices: set[str] = set()
    try:
        yield client
    finally:
        _delete_owned_indices(client, getattr(client, "owned_indices", set()))
        client.close()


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
