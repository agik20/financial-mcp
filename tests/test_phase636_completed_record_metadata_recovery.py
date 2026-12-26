"""Phase 6.3.6 — completed-record active-metadata recovery tests."""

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


def _open_csv_attempt(tmp_path):
    mgr = _mgr(str(tmp_path / "datasets.sqlite3"))
    ds = _make_dataset(mgr, "phase636")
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


def _complete_record_without_metadata(mgr, ingestion_id, staging):
    mgr.repo.complete_ingestion(
        ingestion_id,
        "completed",
        staging_index=staging,
        document_count=2,
    )


def _reconcile(mgr, es, resolver=None):
    return mgr.reconcile_stuck_ingestions(
        resolver or (lambda alias: es.aliases.get(alias))
    )


def _assert_recovered_metadata(
    mgr, dataset_id, ingestion_id, staging, alias, es, capability_status
):
    row = _dataset_row(mgr, dataset_id)
    record = _history(mgr, dataset_id)[0]
    assert es.aliases[alias] == staging
    assert row["status"] == DatasetStatus.INGESTING
    assert row["active_index"] == staging
    assert row["active_alias"] == alias
    assert row["document_count"] == 2
    assert row["last_ingested_at"] == record["completed_at"]
    assert json.loads(row["column_mapping"]) == _manual_mapping()
    assert row["capability_profile"] == "null"
    assert record["ingestion_id"] == ingestion_id
    assert record["status"] == "completed"
    assert record["capability_status"] == capability_status
    if capability_status == "pending":
        assert record["capability_error"] is None
    return row, record


def test_first_ingestion_crash_between_record_and_metadata_persists_verified_state(
    tmp_path,
):
    mgr, dsid, iid, staging, alias, es = _open_csv_attempt(tmp_path)
    _complete_record_without_metadata(mgr, iid, staging)

    before = _dataset_row(mgr, dsid)
    assert before["active_index"] is None
    assert before["active_alias"] is None

    result = _reconcile(mgr, es)

    assert result[0]["action"] == "pending"
    assert "active index, alias, document count, and timestamp were persisted" in (
        result[0]["detail"]
    )
    _assert_recovered_metadata(
        mgr, dsid, iid, staging, alias, es, capability_status="pending"
    )
    assert _history(mgr, dsid)[0]["capability_error"] is None


def test_reingestion_replaces_old_metadata_only_after_alias_confirmation(tmp_path):
    mgr = _mgr(str(tmp_path / "datasets.sqlite3"))
    ds = _make_dataset(mgr, "phase636-reingest")
    alias = dataset_alias(ds.dataset_id)
    old_index = "old-active-index"
    assert mgr.repo.conditional_activate(
        ds.dataset_id,
        from_status=DatasetStatus.CREATED,
        active_index=old_index,
        active_alias=alias,
        document_count=1,
        last_ingested_at="2026-01-01T00:00:00Z",
    )
    ingestion_id, error, _, _ = mgr.start_ingestion_with_mapping(
        ds.dataset_id,
        "transactions.csv",
        _manual_mapping(),
    )
    assert error is None
    assert ingestion_id is not None
    staging = f"staging-{ingestion_id}"
    assert mgr.note_staging_index(ingestion_id, staging)
    _complete_record_without_metadata(mgr, ingestion_id, staging)
    es = FakeESClient()
    es.index_names.update((old_index, staging))
    es.aliases[alias] = old_index

    ambiguous_result = _reconcile(mgr, es)
    old_state = _dataset_row(mgr, ds.dataset_id)

    assert ambiguous_result[0]["action"] == "ambiguous"
    assert old_state["status"] == DatasetStatus.INGESTING
    assert old_state["active_index"] == old_index
    assert old_state["active_alias"] == alias
    assert old_state["document_count"] == 1

    es.aliases[alias] = staging
    verified_result = _reconcile(mgr, es)

    assert verified_result[0]["action"] == "pending"
    row, record = _assert_recovered_metadata(
        mgr,
        ds.dataset_id,
        ingestion_id,
        staging,
        alias,
        es,
        capability_status="pending",
    )
    assert row["last_ingested_at"] == record["completed_at"]


def test_failed_capability_state_and_diagnostic_survive_metadata_recovery(tmp_path):
    mgr, dsid, iid, staging, alias, es = _open_csv_attempt(tmp_path)
    _complete_record_without_metadata(mgr, iid, staging)
    assert mgr.fail_capability_recomputation(iid, "capability failure")

    result = _reconcile(mgr, es)

    assert result[0]["action"] == "pending"
    assert "failed: capability failure" in result[0]["detail"]
    _, record = _assert_recovered_metadata(
        mgr, dsid, iid, staging, alias, es, capability_status="failed"
    )
    assert record["capability_error"] == "capability failure"


def test_metadata_write_failure_keeps_dataset_and_record_unchanged(tmp_path):
    mgr, dsid, iid, staging, alias, es = _open_csv_attempt(tmp_path)
    _complete_record_without_metadata(mgr, iid, staging)
    mgr.repo.conn.execute(
        f"""CREATE TRIGGER reject_phase636_metadata
               BEFORE UPDATE OF active_index ON datasets
               WHEN NEW.dataset_id='{dsid}'
               BEGIN SELECT RAISE(ABORT, 'metadata write interrupted'); END"""
    )
    mgr.repo.conn.commit()

    result = _reconcile(mgr, es)

    assert result[0]["action"] == "pending"
    assert "metadata write interrupted" in result[0]["detail"]
    row = _dataset_row(mgr, dsid)
    record = _history(mgr, dsid)[0]
    assert es.aliases[alias] == staging
    assert row["status"] == DatasetStatus.INGESTING
    assert row["active_index"] is None
    assert row["active_alias"] is None
    assert row["document_count"] == 0
    assert row["column_mapping"] == json.dumps(_manual_mapping())
    assert row["capability_profile"] == "null"
    assert record["status"] == "completed"
    assert record["capability_status"] == "pending"
    assert record["capability_error"] is None


def test_repeated_metadata_recovery_is_idempotent(tmp_path):
    mgr, dsid, iid, staging, alias, es = _open_csv_attempt(tmp_path)
    _complete_record_without_metadata(mgr, iid, staging)

    first = _reconcile(mgr, es)
    first_row = _dataset_row(mgr, dsid)
    first_record = _history(mgr, dsid)[0]
    second = _reconcile(mgr, es)
    second_row = _dataset_row(mgr, dsid)
    second_record = _history(mgr, dsid)[0]

    assert first[0]["action"] == second[0]["action"] == "pending"
    assert (
        second_row["active_index"],
        second_row["active_alias"],
        second_row["document_count"],
        second_row["last_ingested_at"],
        second_row["updated_at"],
    ) == (
        first_row["active_index"],
        first_row["active_alias"],
        first_row["document_count"],
        first_row["last_ingested_at"],
        first_row["updated_at"],
    )
    assert second_row["status"] == DatasetStatus.INGESTING
    assert second_row["capability_profile"] == "null"
    assert second_record["capability_status"] == "pending"
    assert second_record["capability_error"] is None
    assert second_record["completed_at"] == first_record["completed_at"]
    assert es.aliases[alias] == staging


def test_unresolvable_alias_does_not_persist_recovery_metadata(tmp_path):
    mgr, dsid, iid, staging, alias, es = _open_csv_attempt(tmp_path)
    _complete_record_without_metadata(mgr, iid, staging)

    result = _reconcile(mgr, es, resolver=lambda _: None)

    assert result[0]["action"] == "ambiguous"
    row = _dataset_row(mgr, dsid)
    record = _history(mgr, dsid)[0]
    assert es.aliases[alias] == staging
    assert row["status"] == DatasetStatus.INGESTING
    assert row["active_index"] is None
    assert row["active_alias"] is None
    assert row["document_count"] == 0
    assert row["column_mapping"] == json.dumps(_manual_mapping())
    assert row["capability_profile"] == "null"
    assert record["status"] == "completed"
    assert record["capability_status"] == "pending"
    assert record["capability_error"] is None


def test_concurrent_dataset_transition_prevents_metadata_overwrite(tmp_path):
    mgr, dsid, iid, staging, alias, es = _open_csv_attempt(tmp_path)
    _complete_record_without_metadata(mgr, iid, staging)

    def resolver(_alias):
        with sqlite3.connect(mgr.repo.db_path) as conn:
            conn.execute(
                """UPDATE datasets
                     SET status='active', active_index='concurrent-index',
                         active_alias='concurrent-alias', document_count=99
                   WHERE dataset_id=?""",
                (dsid,),
            )
        return staging

    result = _reconcile(mgr, es, resolver=resolver)

    assert result[0]["action"] == "ambiguous"
    row = _dataset_row(mgr, dsid)
    record = _history(mgr, dsid)[0]
    assert es.aliases[alias] == staging
    assert row["status"] == DatasetStatus.ACTIVE
    assert row["active_index"] == "concurrent-index"
    assert row["active_alias"] == "concurrent-alias"
    assert row["document_count"] == 99
    assert row["column_mapping"] == json.dumps(_manual_mapping())
    assert row["capability_profile"] == "null"
    assert record["ingestion_id"] == iid
    assert record["status"] == "completed"
    assert record["capability_status"] == "pending"
    assert record["capability_error"] is None


def test_operator_recomputation_uses_recovered_alias_and_authoritative_mapping(
    tmp_path, monkeypatch
):
    import financial_mcp.es_client as es_client_module
    import financial_mcp.ingest as ingest_module

    mgr, dsid, iid, staging, alias, es = _open_csv_attempt(tmp_path)
    _complete_record_without_metadata(mgr, iid, staging)
    assert _reconcile(mgr, es)[0]["action"] == "pending"
    searched_indices = []
    original_search = es.search

    def tracking_search(index=None, body=None, **kwargs):
        searched_indices.append(index)
        return original_search(index=index, body=body, **kwargs)

    monkeypatch.setattr(es, "search", tracking_search)
    monkeypatch.setattr(es_client_module, "create_es_client", lambda: es)
    monkeypatch.setattr(ingest_module, "_dataset_manager", lambda: mgr)

    outcome = ingest_module._run_capability_recomputation(
        dsid, ingestion_id=iid,
    )

    row = _dataset_row(mgr, dsid)
    record = _history(mgr, dsid)[0]
    assert outcome == "ok"
    assert searched_indices == [alias]
    assert es.aliases[alias] == staging
    assert row["status"] == DatasetStatus.INGESTING
    assert row["active_index"] == staging
    assert row["active_alias"] == alias
    assert json.loads(row["column_mapping"]) == _manual_mapping()
    assert json.loads(row["capability_profile"]) is not None
    assert record["capability_status"] == "completed"
    assert record["capability_error"] is None
