"""Phase 6.3.5 — durable capability-completion recovery tests."""

import json
import sqlite3

from financial_mcp.datasets.models import DatasetStatus
from financial_mcp.es_client import dataset_alias
from tests.test_phase631_recovery_gap_closure import (
    FakeESClient,
    _dataset_row,
    _history,
    _make_dataset,
    _mgr,
)


def _manual_mapping():
    return {
        "source_to_canonical": {
            "date": "transaction_date",
            "type": "transaction_type",
            "amount": "amount",
            "category": "category",
        },
        "canonical_to_source": {
            "transaction_date": "date",
            "transaction_type": "type",
            "amount": "amount",
            "category": "category",
        },
        "issues": [],
        "auto": False,
    }


def _prepare_csv_attempt(tmp_path):
    mgr = _mgr(str(tmp_path / "datasets.sqlite3"))
    ds = _make_dataset(mgr, "phase635")
    ingestion_id, error, _, mapping = mgr.start_ingestion_with_mapping(
        ds.dataset_id,
        "transactions.csv",
        _manual_mapping(),
    )
    assert error is None
    assert ingestion_id is not None
    assert mapping == _manual_mapping()
    staging = f"staging-{ingestion_id}"
    assert mgr.note_staging_index(ingestion_id, staging)
    es = FakeESClient()
    es.index_names.add(staging)
    alias = dataset_alias(ds.dataset_id)
    es.aliases[alias] = staging
    return mgr, ds.dataset_id, ingestion_id, staging, alias, es


def _complete_es_phase(mgr, dataset_id, ingestion_id, staging, alias):
    assert mgr.finish_ingestion_success(
        dataset_id,
        ingestion_id,
        active_index=staging,
        active_alias=alias,
        doc_count=2,
        defer_activation=True,
    ) == "ok"


def _reconcile(mgr, es):
    return mgr.reconcile_stuck_ingestions(
        lambda alias: es.aliases.get(alias)
    )


def _assert_incomplete_csv_state(
    mgr, dataset_id, ingestion_id, staging, alias, es, expected_record_status
):
    row = _dataset_row(mgr, dataset_id)
    record = _history(mgr, dataset_id)[0]
    assert es.aliases[alias] == staging
    assert json.loads(row["column_mapping"]) == _manual_mapping()
    assert row["status"] == DatasetStatus.INGESTING
    assert row["active_index"] == staging
    assert record["ingestion_id"] == ingestion_id
    assert record["status"] == expected_record_status
    assert record["capability_status"] in ("pending", "failed")


def test_crash_after_alias_switch_keeps_csv_ingesting(tmp_path):
    mgr, dsid, iid, staging, alias, es = _prepare_csv_attempt(tmp_path)

    result = _reconcile(mgr, es)

    assert result[0]["action"] == "pending"
    assert "operator intervention is required" in result[0]["detail"]
    _assert_incomplete_csv_state(
        mgr, dsid, iid, staging, alias, es, expected_record_status="completed"
    )
    assert _dataset_row(mgr, dsid)["capability_profile"] == "null"


def test_crash_after_ingestion_record_completion_keeps_csv_ingesting(tmp_path):
    mgr, dsid, iid, staging, alias, es = _prepare_csv_attempt(tmp_path)
    _complete_es_phase(mgr, dsid, iid, staging, alias)

    result = _reconcile(mgr, es)

    assert result[0]["action"] == "pending"
    _assert_incomplete_csv_state(
        mgr, dsid, iid, staging, alias, es, expected_record_status="completed"
    )
    assert _dataset_row(mgr, dsid)["capability_profile"] == "null"


def test_interrupted_capability_transaction_rolls_back_and_recovery_stays_pending(
    tmp_path,
):
    mgr, dsid, iid, staging, alias, es = _prepare_csv_attempt(tmp_path)
    _complete_es_phase(mgr, dsid, iid, staging, alias)
    mgr.repo.conn.execute(
        """CREATE TRIGGER interrupt_capability_completion
             BEFORE UPDATE OF capability_status ON ingestion_history
             WHEN NEW.capability_status='completed'
             BEGIN SELECT RAISE(ABORT, 'simulated process interruption'); END"""
    )
    mgr.repo.conn.commit()

    try:
        mgr.recompute_capabilities(dsid, ingestion_id=iid)
        assert False, "the injected SQLite failure should interrupt completion"
    except sqlite3.IntegrityError as exc:
        assert "simulated process interruption" in str(exc)

    _assert_incomplete_csv_state(
        mgr, dsid, iid, staging, alias, es, expected_record_status="completed"
    )
    assert _dataset_row(mgr, dsid)["capability_profile"] == "null"
    assert _reconcile(mgr, es)[0]["action"] == "pending"
    assert _dataset_row(mgr, dsid)["status"] == DatasetStatus.INGESTING


def test_crash_after_capability_commit_recovers_and_is_idempotent(tmp_path):
    mgr, dsid, iid, staging, alias, es = _prepare_csv_attempt(tmp_path)
    _complete_es_phase(mgr, dsid, iid, staging, alias)

    # These are the two durable transitions that precede activation. Returning
    # here models process loss after the profile/state transaction committed.
    profile = mgr.recompute_capabilities(dsid, ingestion_id=iid)
    record = _history(mgr, dsid)[0]
    assert record["capability_status"] == "completed"
    assert json.loads(_dataset_row(mgr, dsid)["capability_profile"]) == (
        profile.model_dump()
    )

    result = _reconcile(mgr, es)

    assert result[0]["action"] == "recovered"
    assert _dataset_row(mgr, dsid)["status"] == DatasetStatus.ACTIVE
    assert _dataset_row(mgr, dsid)["active_index"] == staging
    assert _dataset_row(mgr, dsid)["active_alias"] == alias
    assert _history(mgr, dsid)[0]["capability_status"] == "completed"
    assert _reconcile(mgr, es) == []
    assert _dataset_row(mgr, dsid)["status"] == DatasetStatus.ACTIVE


def test_capability_failure_is_durable_and_recovery_does_not_activate(
    tmp_path, monkeypatch
):
    from financial_mcp.schema import capability

    mgr, dsid, iid, staging, alias, es = _prepare_csv_attempt(tmp_path)
    _complete_es_phase(mgr, dsid, iid, staging, alias)

    def fail_compute(*args, **kwargs):
        raise ValueError("injected capability failure")

    monkeypatch.setattr(capability, "compute_profile", fail_compute)
    try:
        mgr.recompute_capabilities(dsid, ingestion_id=iid)
        assert False, "the injected capability failure should be raised"
    except ValueError as exc:
        assert str(exc) == "injected capability failure"
    assert mgr.fail_capability_recomputation(iid, "injected capability failure")

    result = _reconcile(mgr, es)

    assert result[0]["action"] == "pending"
    assert "failed: injected capability failure" in result[0]["detail"]
    _assert_incomplete_csv_state(
        mgr, dsid, iid, staging, alias, es, expected_record_status="completed"
    )
    assert _history(mgr, dsid)[0]["capability_error"] == (
        "injected capability failure"
    )


def test_non_csv_recovery_retains_legacy_activation_behavior(tmp_path):
    mgr = _mgr(str(tmp_path / "datasets.sqlite3"))
    ds = _make_dataset(mgr, "legacy-json")
    ingestion_id, error = mgr.start_ingestion(
        ds.dataset_id, "legacy.json", "hash",
    )
    assert error is None
    assert ingestion_id is not None
    staging = f"staging-{ingestion_id}"
    assert mgr.note_staging_index(ingestion_id, staging)
    es = FakeESClient()
    es.index_names.add(staging)
    alias = dataset_alias(ds.dataset_id)
    es.aliases[alias] = staging

    result = _reconcile(mgr, es)

    assert result[0]["action"] == "recovered"
    row = _dataset_row(mgr, ds.dataset_id)
    record = _history(mgr, ds.dataset_id)[0]
    assert row["status"] == DatasetStatus.ACTIVE
    assert row["active_index"] == staging
    assert row["active_alias"] == alias
    assert record["status"] == "completed"
    assert record["capability_status"] == "not_required"


def test_schema_v3_migration_blocks_stuck_csv_but_keeps_legacy_recovery(
    tmp_path,
):
    db = str(tmp_path / "schema-v3.sqlite3")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE _meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO _meta (key, value) VALUES ('schema_version', '3');
        CREATE TABLE datasets (
            dataset_id TEXT PRIMARY KEY,
            dataset_name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'created',
            source_filename TEXT,
            file_path TEXT,
            currency TEXT NOT NULL DEFAULT '',
            column_mapping TEXT NOT NULL DEFAULT '{}',
            value_type_hints TEXT NOT NULL DEFAULT '{}',
            capability_profile TEXT NOT NULL DEFAULT 'null',
            active_index TEXT,
            active_alias TEXT,
            document_count INTEGER NOT NULL DEFAULT 0,
            allow_subunit INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_ingested_at TEXT
        );
        CREATE TABLE ingestion_history (
            ingestion_id TEXT PRIMARY KEY,
            dataset_id TEXT NOT NULL REFERENCES datasets(dataset_id),
            source_filename TEXT NOT NULL DEFAULT '',
            file_hash TEXT NOT NULL DEFAULT '',
            staging_index TEXT NOT NULL DEFAULT '',
            previous_index TEXT,
            document_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'in_progress',
            error_message TEXT,
            created_at TEXT NOT NULL,
            completed_at TEXT
        );
        INSERT INTO datasets
            (dataset_id, dataset_name, status, source_filename,
             created_at, updated_at)
        VALUES
            ('ds_old_csv', 'old CSV', 'ingesting', 'transactions.csv',
             '2026-01-01', '2026-01-01'),
            ('ds_old_json', 'old JSON', 'ingesting', 'transactions.json',
             '2026-01-01', '2026-01-01');
        INSERT INTO ingestion_history
            (ingestion_id, dataset_id, source_filename, staging_index,
             status, created_at)
        VALUES
            ('ing_old_csv', 'ds_old_csv', 'transactions.csv',
             'stage-old-csv', 'completed', '2026-01-02'),
            ('ing_old_json', 'ds_old_json', 'transactions.json',
             'stage-old-json', 'completed', '2026-01-02');
        """
    )
    conn.execute(
        "UPDATE ingestion_history SET source_filename='' "
        "WHERE ingestion_id='ing_old_csv'"
    )
    conn.commit()
    conn.close()

    mgr = _mgr(db)
    es = FakeESClient()
    es.aliases[dataset_alias("ds_old_csv")] = "stage-old-csv"
    es.aliases[dataset_alias("ds_old_json")] = "stage-old-json"

    outcomes = {
        item["dataset_id"]: item
        for item in _reconcile(mgr, es)
    }

    assert outcomes["ds_old_csv"]["action"] == "pending"
    assert _dataset_row(mgr, "ds_old_csv")["status"] == "ingesting"
    assert _history(mgr, "ds_old_csv")[0]["capability_status"] == "pending"
    assert outcomes["ds_old_json"]["action"] == "recovered"
    assert _dataset_row(mgr, "ds_old_json")["status"] == "active"
    assert _history(mgr, "ds_old_json")[0]["capability_status"] == "not_required"
