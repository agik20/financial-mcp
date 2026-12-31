import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from elasticsearch.exceptions import NotFoundError
import pytest

from financial_mcp.dashboard.app import _Operation, _OperationStore
from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import DatasetStatus
from financial_mcp.datasets.repository import SCHEMA_VERSION
from financial_mcp.datasets import repository as dataset_repository
from scripts import reconcile_ingestions as recovery_cli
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

    client = Elasticsearch("http://127.0.0.1:1")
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


def test_scaled_float_validation_enforces_signed_long_boundaries():
    from copy import deepcopy
    from decimal import Decimal

    import pytest

    from financial_mcp.es_client import (
        INDEX_MAPPING_SUBUNIT,
        _validate_scaled_amount,
        validate_flexible_doc,
    )

    assert (
        INDEX_MAPPING_SUBUNIT["mappings"]["properties"]["amount"]["scaling_factor"]
        == 100
    )
    _validate_scaled_amount(
        Decimal("92233720368547758.07"), "amount", "max-positive: ",
    )
    _validate_scaled_amount(
        Decimal("-92233720368547758.08"), "signed_amount", "min-negative: ",
    )
    _validate_scaled_amount(Decimal("-0.00"), "amount", "negative-zero: ")

    for field, value in (
        ("amount", Decimal("92233720368547758.08")),
        ("signed_amount", Decimal("-92233720368547758.09")),
    ):
        with pytest.raises(ValueError, match="signed 64-bit"):
            _validate_scaled_amount(value, field, "out-of-range: ")

    document = {
        "transaction_id": "max-positive",
        "transaction_date": "2026-01-01",
        "category": "Food",
        "type": "Expense",
        "parent_category": "Living",
        "source_account": "Bank",
        "destination_account": None,
        "amount": Decimal("92233720368547758.07"),
        "signed_amount": Decimal("-92233720368547758.07"),
        "currency": "USD",
        "description": "boundary amount",
        "pay_cycle": None,
    }
    validate_flexible_doc(document, currency="USD", allow_subunit=True)

    invalid_document = deepcopy(document)
    invalid_document["amount"] = Decimal("92233720368547758.08")
    invalid_document["signed_amount"] = Decimal("-92233720368547758.08")
    with pytest.raises(ValueError, match="signed 64-bit"):
        validate_flexible_doc(
            invalid_document, currency="USD", allow_subunit=True,
        )

    from financial_mcp.ingest import _load_dataset_documents_from_payload

    payload_document = deepcopy(invalid_document)
    payload_document["transaction_id"] = "payload-out-of-range"
    payload_document["amount"] = str(payload_document["amount"])
    payload_document["signed_amount"] = str(payload_document["signed_amount"])
    with pytest.raises(ValueError, match="signed 64-bit"):
        _load_dataset_documents_from_payload(
            json.dumps([payload_document]),
            "ds_boundary",
            currency="USD",
            allow_subunit=True,
        )

    too_precise = deepcopy(document)
    too_precise["amount"] = Decimal("1.001")
    too_precise["signed_amount"] = Decimal("-1.001")
    with pytest.raises(ValueError, match="more than two decimal places"):
        validate_flexible_doc(too_precise, currency="USD", allow_subunit=True)


def test_integer_monetary_validation_rejects_values_outside_es_long():
    import pytest

    from financial_mcp.es_client import validate_flexible_doc

    document = {
        "transaction_id": "long-boundary",
        "transaction_date": "2026-01-01",
        "category": "Income",
        "type": "Income",
        "parent_category": None,
        "source_account": None,
        "destination_account": None,
        "amount": 9223372036854775807,
        "signed_amount": 9223372036854775807,
        "currency": "IDR",
        "description": "boundary amount",
        "pay_cycle": None,
    }
    validate_flexible_doc(document, currency="IDR")

    document["amount"] += 1
    document["signed_amount"] += 1
    with pytest.raises(ValueError, match="signed 64-bit"):
        validate_flexible_doc(document, currency="IDR")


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
        self.calls = 0

    def get_alias(self, **_kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return self.value


class _CliESClient:
    def __init__(self, error=None):
        self.indices = _AliasIndices(error=error)
        self.closed = False

    def close(self):
        self.closed = True


def _create_stuck_cli_registry(db_path):
    manager = DatasetManager(db_path=str(db_path))
    dataset = manager.create_dataset("CLI recovery")
    ingestion_id, error = manager.start_ingestion(dataset.dataset_id)
    assert ingestion_id is not None and error is None
    manager.repo.close()
    return dataset.dataset_id


def _create_wal_registry(db_path):
    connection = sqlite3.connect(db_path)
    mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    assert mode.lower() == "wal"
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute("CREATE TABLE wal_probe (value TEXT NOT NULL)")
    connection.execute("INSERT INTO wal_probe VALUES ('committed')")
    connection.commit()
    return connection


def _not_found_error():
    return NotFoundError(
        "not found",
        meta=SimpleNamespace(status=404, status_code=404, headers={}),
        body={},
    )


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


def test_cli_inspection_missing_database_does_not_create_parent_or_database(
    tmp_path,
):
    db_path = tmp_path / "missing-parent" / "registry.sqlite3"
    script = Path(__file__).resolve().parents[1] / "scripts" / "reconcile_ingestions.py"
    env = os.environ.copy()
    env["FINANCIAL_MCP_DB_PATH"] = str(db_path)
    env["ES_HOST"] = "http://127.0.0.1:1"
    env["ES_API_KEY"] = ""
    env["FINANCIAL_MCP_ES_INTEGRATION"] = "0"
    process = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(script.parents[1]),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert process.returncode == 1
    assert "registry database does not exist" in process.stderr
    assert "will not create it" in process.stderr
    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_cli_inspection_valid_registry_is_read_only_without_journal_files(
    monkeypatch, tmp_path, capsys,
):
    db_path = tmp_path / "registry.sqlite3"
    manager = DatasetManager(db_path=str(db_path))
    manager.create_dataset("read-only inspection")
    manager.repo.close()
    original_bytes = db_path.read_bytes()
    original_files = {path.name for path in tmp_path.iterdir()}
    client = _CliESClient()
    monkeypatch.setenv("FINANCIAL_MCP_DB_PATH", str(db_path))
    monkeypatch.setattr(recovery_cli, "create_es_client", lambda: client)

    assert recovery_cli.main([]) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "inspect"
    assert result["results"] == []
    assert client.closed
    assert db_path.read_bytes() == original_bytes
    assert {path.name for path in tmp_path.iterdir()} == original_files
    assert not Path(str(db_path) + "-journal").exists()
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()


def test_cli_inspection_refuses_wal_registry_without_sidecars_or_connection(
    monkeypatch, tmp_path, capsys,
):
    source_path = tmp_path / "source-wal.sqlite3"
    connection = _create_wal_registry(str(source_path))
    connection.close()
    assert source_path.read_bytes()[18:20] == b"\x02\x02"
    assert not Path(str(source_path) + "-wal").exists()
    assert not Path(str(source_path) + "-shm").exists()

    db_path = tmp_path / "wal-without-sidecars.sqlite3"
    db_path.write_bytes(source_path.read_bytes())
    original_bytes = db_path.read_bytes()
    attempts = []

    def reject_sqlite_connection(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("SQLite connection attempted before WAL rejection")

    monkeypatch.setattr(dataset_repository.sqlite3, "connect", reject_sqlite_connection)
    monkeypatch.setenv("FINANCIAL_MCP_DB_PATH", str(db_path))
    monkeypatch.setattr(
        recovery_cli,
        "create_es_client",
        lambda: pytest.fail("Elasticsearch client created for WAL registry"),
    )

    assert recovery_cli.main([]) == 1

    error = capsys.readouterr().err
    assert "uses SQLite WAL journal mode" in error
    assert "refuses to open it" in error
    assert attempts == []
    assert db_path.read_bytes() == original_bytes
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()


def test_cli_inspection_refuses_wal_registry_without_changing_existing_sidecars(
    monkeypatch, tmp_path, capsys,
):
    db_path = tmp_path / "wal-with-sidecars.sqlite3"
    connection = _create_wal_registry(str(db_path))
    wal_path = Path(str(db_path) + "-wal")
    shm_path = Path(str(db_path) + "-shm")
    assert db_path.read_bytes()[18:20] == b"\x02\x02"
    assert wal_path.is_file()
    assert shm_path.is_file()
    original_bytes = db_path.read_bytes()
    original_wal = wal_path.read_bytes()
    original_shm = shm_path.read_bytes()
    attempts = []

    def reject_sqlite_connection(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("SQLite connection attempted before WAL rejection")

    monkeypatch.setattr(dataset_repository.sqlite3, "connect", reject_sqlite_connection)
    monkeypatch.setenv("FINANCIAL_MCP_DB_PATH", str(db_path))
    monkeypatch.setattr(
        recovery_cli,
        "create_es_client",
        lambda: pytest.fail("Elasticsearch client created for WAL registry"),
    )
    try:
        assert recovery_cli.main([]) == 1
        error = capsys.readouterr().err
        assert "uses SQLite WAL journal mode" in error
        assert attempts == []
        assert db_path.read_bytes() == original_bytes
        assert wal_path.read_bytes() == original_wal
        assert shm_path.read_bytes() == original_shm
    finally:
        connection.close()


def test_cli_inspection_rejects_invalid_sqlite_header_without_changes(
    monkeypatch, tmp_path, capsys,
):
    db_path = tmp_path / "invalid.sqlite3"
    original_bytes = b"not a SQLite database"
    db_path.write_bytes(original_bytes)
    original_files = {path.name for path in tmp_path.iterdir()}
    attempts = []

    def reject_sqlite_connection(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("SQLite connection attempted for invalid header")

    monkeypatch.setattr(dataset_repository.sqlite3, "connect", reject_sqlite_connection)
    monkeypatch.setenv("FINANCIAL_MCP_DB_PATH", str(db_path))
    monkeypatch.setattr(
        recovery_cli,
        "create_es_client",
        lambda: pytest.fail("Elasticsearch client created for invalid registry"),
    )

    assert recovery_cli.main([]) == 1

    error = capsys.readouterr().err
    assert "not a valid SQLite database file" in error
    assert attempts == []
    assert db_path.read_bytes() == original_bytes
    assert {path.name for path in tmp_path.iterdir()} == original_files
    assert not Path(str(db_path) + "-journal").exists()
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()


def test_cli_inspection_older_schema_does_not_migrate_registry(
    monkeypatch, tmp_path, capsys,
):
    db_path = tmp_path / "older.sqlite3"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "CREATE TABLE _meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO _meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION - 1),),
        )
        connection.execute(
            "CREATE TABLE preserved (value TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO preserved VALUES ('unchanged')")
        connection.commit()
    finally:
        connection.close()
    original_bytes = db_path.read_bytes()
    monkeypatch.setenv("FINANCIAL_MCP_DB_PATH", str(db_path))
    monkeypatch.setattr(
        recovery_cli,
        "create_es_client",
        lambda: pytest.fail("Elasticsearch client created for old schema"),
    )

    assert recovery_cli.main([]) == 1

    error = capsys.readouterr().err
    assert f"schema version {SCHEMA_VERSION - 1} requires migration" in error
    assert "did not migrate it" in error
    assert db_path.read_bytes() == original_bytes
    with sqlite3.connect(db_path) as connection:
        version = connection.execute(
            "SELECT value FROM _meta WHERE key='schema_version'"
        ).fetchone()[0]
        assert int(version) == SCHEMA_VERSION - 1
        assert connection.execute("SELECT value FROM preserved").fetchone() == (
            "unchanged",
        )
    assert not Path(str(db_path) + "-journal").exists()
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()


def test_cli_inspection_readonly_open_failure_has_no_writable_fallback(
    monkeypatch, tmp_path, capsys,
):
    db_path = tmp_path / "protected.sqlite3"
    manager = DatasetManager(db_path=str(db_path))
    manager.create_dataset("protected")
    manager.repo.close()
    original_bytes = db_path.read_bytes()
    attempts = []

    def fail_readonly_open(database, *args, **kwargs):
        attempts.append(kwargs.get("uri") is True)
        if kwargs.get("uri") is True:
            raise sqlite3.OperationalError("read-only open denied")
        raise AssertionError("writable SQLite fallback attempted")

    monkeypatch.setattr(dataset_repository.sqlite3, "connect", fail_readonly_open)
    monkeypatch.setenv("FINANCIAL_MCP_DB_PATH", str(db_path))
    monkeypatch.setattr(
        recovery_cli,
        "create_es_client",
        lambda: pytest.fail("Elasticsearch client created after DB open failure"),
    )

    assert recovery_cli.main([]) == 1

    error = capsys.readouterr().err
    assert "could not open registry read-only" in error
    assert "no writable fallback was attempted" in error
    assert attempts == [True]
    assert db_path.read_bytes() == original_bytes


def test_cli_apply_refuses_unavailable_alias_without_mutating_registry(
    monkeypatch, tmp_path, capsys,
):
    db_path = tmp_path / "apply.sqlite3"
    dataset_id = _create_stuck_cli_registry(db_path)
    client = _CliESClient(error=ConnectionError("offline"))
    monkeypatch.setenv("FINANCIAL_MCP_DB_PATH", str(db_path))
    monkeypatch.setattr(recovery_cli, "create_es_client", lambda: client)

    assert recovery_cli.main(["--apply", "--dataset-id", dataset_id]) == 1

    result = json.loads(capsys.readouterr().out)
    assert result["alias_state"] == AliasState.UNAVAILABLE.value
    assert result["mutation"] == "refused"
    assert client.indices.calls == 1
    assert client.closed
    manager = DatasetManager(db_path=str(db_path), read_only=True)
    try:
        assert manager.get_dataset(dataset_id).status == DatasetStatus.INGESTING
    finally:
        manager.repo.close()


def test_cli_force_fail_requires_confirmation_reason_and_absent_acknowledgment(
    monkeypatch, tmp_path, capsys,
):
    db_path = tmp_path / "force-fail.sqlite3"
    dataset_id = _create_stuck_cli_registry(db_path)
    clients = []
    alias_errors = [
        None,
        None,
        ConnectionError("offline"),
        _not_found_error(),
        _not_found_error(),
    ]

    def create_client():
        client = _CliESClient(error=alias_errors[len(clients)])
        clients.append(client)
        return client

    monkeypatch.setenv("FINANCIAL_MCP_DB_PATH", str(db_path))
    monkeypatch.setattr(recovery_cli, "create_es_client", create_client)
    common = ["--force-fail", "--dataset-id", dataset_id]

    assert recovery_cli.main(common + ["--reason", "operator verified"]) == 1
    assert "confirmation must exactly match" in capsys.readouterr().out
    assert clients[-1].indices.calls == 0

    confirmed = common + [
        "--confirm-dataset-id", dataset_id,
        "--reason", "operator verified",
    ]
    assert recovery_cli.main(confirmed + ["--reason", " "]) == 1
    assert "non-empty reason is required" in capsys.readouterr().out
    assert clients[-1].indices.calls == 0

    assert recovery_cli.main(confirmed) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["alias_state"] == AliasState.UNAVAILABLE.value
    assert result["mutation"] == "refused"
    assert clients[-1].indices.calls == 1

    assert recovery_cli.main(confirmed) == 1
    assert "requires --acknowledge-absent" in capsys.readouterr().out
    assert clients[-1].indices.calls == 1

    assert recovery_cli.main(confirmed + ["--acknowledge-absent"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["changed"] is True
    assert result["alias_state"] == AliasState.ABSENT.value
    assert clients[-1].indices.calls == 2
    assert all(client.closed for client in clients)
    manager = DatasetManager(db_path=str(db_path), read_only=True)
    try:
        assert manager.get_dataset(dataset_id).status == DatasetStatus.FAILED
    finally:
        manager.repo.close()


def test_cli_explicit_mutation_modes_still_accept_wal_registry(
    monkeypatch, tmp_path, capsys,
):
    db_path = tmp_path / "wal-mutations.sqlite3"
    dataset_id = _create_stuck_cli_registry(db_path)
    connection = sqlite3.connect(str(db_path))
    try:
        mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        assert mode.lower() == "wal"
    finally:
        connection.close()
    assert db_path.read_bytes()[18:20] == b"\x02\x02"

    clients = [
        _CliESClient(error=ConnectionError("offline")),
        _CliESClient(error=_not_found_error()),
    ]
    monkeypatch.setenv("FINANCIAL_MCP_DB_PATH", str(db_path))
    monkeypatch.setattr(
        recovery_cli, "create_es_client", lambda: clients.pop(0),
    )

    assert recovery_cli.main(["--apply", "--dataset-id", dataset_id]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["alias_state"] == AliasState.UNAVAILABLE.value
    assert result["mutation"] == "refused"

    assert recovery_cli.main([
        "--force-fail",
        "--dataset-id", dataset_id,
        "--confirm-dataset-id", dataset_id,
        "--reason", "operator verified",
        "--acknowledge-absent",
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["changed"] is True
    connection = sqlite3.connect(str(db_path))
    try:
        status = connection.execute(
            "SELECT status FROM datasets WHERE dataset_id=?",
            (dataset_id,),
        ).fetchone()[0]
        assert status == DatasetStatus.FAILED
    finally:
        connection.close()
