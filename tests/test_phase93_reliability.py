from datetime import datetime, timezone
from types import SimpleNamespace

from elasticsearch.exceptions import NotFoundError

from financial_mcp.dashboard.app import _Operation, _OperationStore
from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import DatasetStatus
from scripts.reconcile_ingestions import AliasState, inspect_alias
from scripts.copy_registry_snapshot import copy_registry


def _operation(index: int, status: str = "completed") -> _Operation:
    now = datetime.now(timezone.utc).isoformat()
    return _Operation(
        operation_id=f"op-{index}",
        dataset_id=f"ds_{index:03d}",
        source_filename="source.csv",
        status=status,
        created_at=now,
        updated_at=now,
    )


def test_operation_store_prunes_old_terminal_entries_but_keeps_active():
    from financial_mcp.dashboard import app as dashboard

    store = _OperationStore()
    dashboard._MAX_RETAINED_OPERATIONS = 5
    try:
        for index in range(5):
            op = _operation(index)
            store._operations[op.operation_id] = op
        active = _operation(5, "running")
        store._operations[active.operation_id] = active
        newest = _operation(6)
        store._operations[newest.operation_id] = newest

        with store._lock:
            store._prune_terminal_operations()

        assert "op-0" not in store._operations
        assert "op-1" not in store._operations
        assert "op-5" in store._operations
        assert "op-6" in store._operations
        assert len(store._operations) == 5
    finally:
        dashboard._MAX_RETAINED_OPERATIONS = 1000


def test_reconcile_inspection_returns_prediction_without_source_writes(tmp_path):
    manager = DatasetManager(db_path=str(tmp_path / "registry.sqlite3"))
    try:
        dataset = manager.create_dataset("stuck")
        manager.repo.conn.execute(
            "UPDATE datasets SET status='ingesting' WHERE dataset_id=?",
            (dataset.dataset_id,),
        )
        manager.repo.conn.commit()
        result = manager.reconcile_stuck_ingestions(
            lambda _alias: None, apply=False,
        )

        assert result[0]["dataset_id"] == dataset.dataset_id
        assert result[0]["predicted"] is True
        assert result[0]["predicted_action"] == "recovered"
        assert manager.get_dataset(dataset.dataset_id).status == DatasetStatus.INGESTING
    finally:
        manager.repo.close()


def test_force_fail_closes_dataset_and_open_ingestion_atomically(tmp_path):
    manager = DatasetManager(db_path=str(tmp_path / "registry.sqlite3"))
    try:
        dataset = manager.create_dataset("stuck")
        ingestion_id, error = manager.start_ingestion(dataset.dataset_id)
        assert ingestion_id is not None and error is None

        changed, _ = manager.force_fail_stuck_ingestion(dataset.dataset_id, "operator reason")

        assert changed is True
        assert manager.get_dataset(dataset.dataset_id).status == DatasetStatus.FAILED
        assert manager.repo.get_ingestion(ingestion_id).status == "failed"
        assert manager.force_fail_stuck_ingestion(dataset.dataset_id, "again")[0] is False
    finally:
        manager.repo.close()


def test_registry_snapshot_copy_is_verified_and_refuses_overwrite(tmp_path):
    source_path = tmp_path / "source.sqlite3"
    target_path = tmp_path / "snapshot.sqlite3"
    manager = DatasetManager(db_path=str(source_path))
    manager.create_dataset("snapshot source")
    manager.repo.close()

    assert copy_registry(source_path, target_path) == 1
    restored = DatasetManager(db_path=str(target_path), read_only=True)
    try:
        assert [ds.dataset_name for ds in restored.list_datasets()] == ["snapshot source"]
    finally:
        restored.repo.close()

    try:
        copy_registry(source_path, target_path)
    except FileExistsError:
        pass
    else:
        raise AssertionError("snapshot copy unexpectedly overwrote its target")


def test_subunit_json_round_trip_keeps_decimal_exact_for_elasticsearch():
    from decimal import Decimal

    from financial_mcp.es_client import (
        ExactDecimalJsonSerializer,
        ExactDecimalNdjsonSerializer,
        build_actions,
    )
    from financial_mcp.ingest import (
        _load_dataset_documents_from_payload,
        _serialize_payload_docs,
    )

    amount = "900719925474099.11"
    payload = _serialize_payload_docs([{
        "transaction_id": "precision-1",
        "transaction_date": "2026-01-01",
        "category": "Salary",
        "type": "Income",
        "parent_category": "Income",
        "source_account": "Bank",
        "destination_account": None,
        "amount": Decimal(amount),
        "signed_amount": Decimal(amount),
        "currency": "USD",
        "description": "exact amount",
        "pay_cycle": None,
    }])
    assert '"amount": "900719925474099.11"' in payload

    documents = _load_dataset_documents_from_payload(
        payload, "ds_precision", currency="USD", allow_subunit=True,
    )
    assert documents[0]["amount"] == Decimal(amount)
    assert isinstance(documents[0]["amount"], Decimal)
    source = next(build_actions(documents, "staging"))["_source"]
    wire = ExactDecimalJsonSerializer().dumps(source)
    ndjson = ExactDecimalNdjsonSerializer().dumps([source])
    assert b'"amount":900719925474099.11' in wire
    assert b'"signed_amount":900719925474099.11' in wire
    assert b'"amount":900719925474099.11' in ndjson


def test_es_sync_client_installs_exact_decimal_serializers():
    from elasticsearch import Elasticsearch

    from financial_mcp.es_client import (
        ExactDecimalJsonSerializer,
        ExactDecimalNdjsonSerializer,
        _install_exact_decimal_serializers,
    )

    client = Elasticsearch("http://localhost:9200")
    try:
        _install_exact_decimal_serializers(client)
        serializers = client.transport.serializers.serializers
        assert isinstance(serializers["application/json"], ExactDecimalJsonSerializer)
        assert isinstance(
            serializers["application/x-ndjson"], ExactDecimalNdjsonSerializer,
        )
    finally:
        client.close()


def test_expected_dataset_failure_returns_structured_mcp_error_result():
    import json

    from financial_mcp.tools.capability_guard import (
        DatasetRequirementError,
        dataset_error_result,
    )
    from mcp.types import CallToolResult

    result = dataset_error_result(DatasetRequirementError(
        "dataset_not_found",
        "get_dataset_info",
        "dataset 'ds_missing' not found",
        dataset_id="ds_missing",
    ))

    assert isinstance(result, CallToolResult)
    assert result.isError is True
    assert result.structuredContent == {
        "error": "dataset_not_found",
        "tool": "get_dataset_info",
        "message": "dataset 'ds_missing' not found",
        "dataset_id": "ds_missing",
    }
    assert json.loads(result.content[0].text) == result.structuredContent


def test_scaled_float_validation_rejects_unrepresentable_financial_values():
    from copy import deepcopy
    from decimal import Decimal

    import pytest

    from financial_mcp.es_client import validate_flexible_doc

    document = {
        "transaction_id": "precision-2",
        "transaction_date": "2026-01-01",
        "category": "Food",
        "type": "Expense",
        "parent_category": "Living",
        "source_account": "Bank",
        "destination_account": None,
        "amount": Decimal("1.23"),
        "signed_amount": Decimal("-1.23"),
        "currency": "USD",
        "description": "test",
        "pay_cycle": None,
    }
    validate_flexible_doc(document, currency="USD", allow_subunit=True)

    too_precise = deepcopy(document)
    too_precise["amount"] = Decimal("1.231")
    too_precise["signed_amount"] = Decimal("-1.231")
    with pytest.raises(ValueError, match="more than two decimal places"):
        validate_flexible_doc(too_precise, currency="USD", allow_subunit=True)

    non_finite = deepcopy(document)
    non_finite["amount"] = Decimal("NaN")
    with pytest.raises(ValueError, match="finite amount"):
        validate_flexible_doc(non_finite, currency="USD", allow_subunit=True)


def test_query_helpers_encode_inclusive_calendar_dates_and_case_exact_filters():
    from financial_mcp.tools.query_helpers import (
        date_range_clause,
        exact_case_insensitive_term,
    )

    assert date_range_clause("2026-01-01", "2026-01-31") == {
        "range": {"transaction_date": {
            "gte": "2026-01-01", "lt": "2026-02-01",
        }},
    }
    assert exact_case_insensitive_term("category", "Food") == {
        "term": {"category": {"value": "Food", "case_insensitive": True}},
    }


class _AliasIndices:
    def __init__(self, value=None, error=None):
        self.value = value
        self.error = error

    def get_alias(self, **_kwargs):
        if self.error:
            raise self.error
        return self.value


def test_alias_inspection_distinguishes_resolved_absent_unavailable_and_error():
    resolved = inspect_alias(
        SimpleNamespace(indices=_AliasIndices({"index-a": {"aliases": {"alias": {}}}})),
        "alias",
    )
    absent = inspect_alias(
        SimpleNamespace(indices=_AliasIndices(error=NotFoundError(
            "not found",
            meta=SimpleNamespace(status=404, status_code=404, headers={}),
            body={},
        ))),
        "alias",
    )
    unavailable = inspect_alias(
        SimpleNamespace(indices=_AliasIndices(error=ConnectionError("offline"))),
        "alias",
    )
    error = inspect_alias(
        SimpleNamespace(indices=_AliasIndices(error=ValueError("bad response"))),
        "alias",
    )

    assert resolved.state == AliasState.RESOLVED and resolved.target == "index-a"
    assert absent.state == AliasState.ABSENT
    assert unavailable.state == AliasState.UNAVAILABLE
    assert error.state == AliasState.ERROR
