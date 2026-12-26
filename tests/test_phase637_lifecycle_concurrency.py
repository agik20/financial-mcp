"""Regression tests for Phase 6.3.7 lifecycle concurrency guarantees."""

import sqlite3

import pytest

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.es_client import dataset_alias
from tests.test_phase631_recovery_gap_closure import FakeESClient


def _manager(path):
    return DatasetManager(db_path=str(path))


def _make_active(manager, name="concurrency"):
    dataset = manager.create_dataset(name=name, source_filename="data.csv")
    manager.mark_active(
        dataset.dataset_id,
        active_index="index-a",
        active_alias=dataset_alias(dataset.dataset_id),
        doc_count=11,
    )
    return manager.get_dataset(dataset.dataset_id)


def _complete_intervening_ingestion(manager, dataset_id):
    alias = dataset_alias(dataset_id)
    ingestion_id, error, snapshot = manager.start_ingestion(
        dataset_id, source_filename="intervening.json", with_snapshot=True,
    )
    assert error is None
    assert ingestion_id is not None
    assert snapshot is not None
    assert snapshot.active_index == "index-a"
    manager.repo.complete_ingestion(
        ingestion_id,
        "completed",
        staging_index="index-b",
        document_count=22,
    )
    assert manager.repo.conditional_activate(
        dataset_id,
        from_status="ingesting",
        active_index="index-b",
        active_alias=alias,
        document_count=22,
        last_ingested_at="2026-01-01T00:00:00Z",
    )


@pytest.mark.parametrize("mapping_start", [False, True])
def test_start_and_failure_recovery_use_authoritative_previous_snapshot(
    tmp_path, mapping_start,
):
    db_path = tmp_path / "shared.sqlite3"
    first = _manager(db_path)
    second = _manager(db_path)
    stale_dataset = _make_active(first)
    fake_es = FakeESClient()
    fake_es.aliases[stale_dataset.active_alias] = "index-a"
    _complete_intervening_ingestion(second, stale_dataset.dataset_id)
    fake_es.aliases[stale_dataset.active_alias] = "index-b"

    if mapping_start:
        mapping = {
            "source_to_canonical": {"Date": "transaction_date"},
            "canonical_to_source": {"transaction_date": "Date"},
            "auto": True,
        }
        (
            ingestion_id,
            error,
            _policy,
            _mapping,
            snapshot,
        ) = first.start_ingestion_with_mapping(
            stale_dataset.dataset_id,
            "next.csv",
            mapping,
            with_snapshot=True,
        )
    else:
        ingestion_id, error, snapshot = first.start_ingestion(
            stale_dataset.dataset_id,
            source_filename="next.json",
            with_snapshot=True,
        )

    assert error is None
    assert ingestion_id is not None
    assert snapshot is not None
    assert snapshot.active_index == "index-b"
    assert snapshot.active_alias == stale_dataset.active_alias
    assert snapshot.document_count == 22

    record = first.repo.get_ingestion(ingestion_id)
    assert record is not None
    assert record.previous_index == "index-b"
    assert record.previous_alias == stale_dataset.active_alias
    assert record.previous_document_count == 22

    assert first.finish_ingestion_failure(
        stale_dataset.dataset_id,
        ingestion_id,
        "injected pre-switch failure",
        previous_state=snapshot,
    ) == "ok"
    recovered = second.get_dataset(stale_dataset.dataset_id)
    assert recovered.status == "active"
    assert recovered.active_index == "index-b"
    assert recovered.active_alias == stale_dataset.active_alias
    assert recovered.document_count == 22
    assert fake_es.aliases[recovered.active_alias] == recovered.active_index
    history = second.ingestion_history(stale_dataset.dataset_id)
    assert [item.status for item in history].count("failed") == 1
    assert any(
        item.status == "completed" and item.staging_index == "index-b"
        for item in history
    )
    first.repo.close()
    second.repo.close()


def test_stale_dataset_metadata_update_cannot_revert_lifecycle_or_active_state(
    tmp_path,
):
    db_path = tmp_path / "shared.sqlite3"
    first = _manager(db_path)
    second = _manager(db_path)
    initial = _make_active(first)
    first.update_dataset(initial.dataset_id, description="preserved description")
    stale = first.get_dataset(initial.dataset_id)
    ingestion_id, error = second.start_ingestion(
        stale.dataset_id, source_filename="next.json",
    )
    assert error is None
    assert ingestion_id is not None

    save_stale_snapshot = getattr(first, "update_dataset")
    with pytest.raises(TypeError, match="Dataset snapshots cannot be saved"):
        save_stale_snapshot(stale)
    with pytest.raises(ValueError, match="cannot update lifecycle"):
        first.update_dataset(
            stale.dataset_id,
            status=stale.status,
            active_index=stale.active_index,
        )
    updated = first.update_dataset(
        stale.dataset_id, dataset_name="renamed during ingestion",
    )
    assert updated.status == "ingesting"
    assert updated.active_index == "index-a"
    assert updated.active_alias == stale.active_alias
    assert updated.description == "preserved description"
    assert updated.dataset_name == "renamed during ingestion"
    with pytest.raises(ValueError, match="configuration cannot change"):
        first.update_dataset(stale.dataset_id, currency="USD")
    with pytest.raises(ValueError, match="cannot update lifecycle"):
        first.update_dataset(stale.dataset_id, status="active")

    durable = second.get_dataset(stale.dataset_id)
    assert durable.status == "ingesting"
    assert durable.active_index == "index-a"
    assert durable.document_count == 11
    first.repo.close()
    second.repo.close()


def test_reconcile_restores_history_snapshot_not_stale_dataset_metadata(tmp_path):
    db_path = tmp_path / "shared.sqlite3"
    first = _manager(db_path)
    second = _manager(db_path)
    dataset = _make_active(first)
    _complete_intervening_ingestion(second, dataset.dataset_id)
    alias = dataset_alias(dataset.dataset_id)
    fake_es = FakeESClient()
    fake_es.aliases[alias] = "index-b"

    ingestion_id, error = first.start_ingestion(
        dataset.dataset_id, source_filename="next.json",
    )
    assert error is None
    assert ingestion_id is not None
    assert first.note_staging_index(ingestion_id, "index-next")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """UPDATE datasets SET active_index='stale-index',
                      active_alias='stale-alias', document_count=999
                 WHERE dataset_id=?""",
            (dataset.dataset_id,),
        )

    results = first.reconcile_stuck_ingestions(
        lambda requested_alias: fake_es.aliases.get(requested_alias)
    )
    assert results[0]["action"] == "recovered"
    recovered = second.get_dataset(dataset.dataset_id)
    assert recovered.status == "active"
    assert recovered.active_index == "index-b"
    assert recovered.active_alias == alias
    assert recovered.document_count == 22
    assert fake_es.aliases[alias] == recovered.active_index
    record = second.repo.get_ingestion(ingestion_id)
    assert record is not None
    assert record.status == "failed"
    assert record.previous_index == "index-b"
    assert record.previous_alias == alias
    first.repo.close()
    second.repo.close()


def test_delete_racing_ingestion_start_is_guarded_in_both_orders(
    tmp_path, monkeypatch,
):
    db_path = tmp_path / "shared.sqlite3"
    first = _manager(db_path)
    second = _manager(db_path)
    dataset = first.create_dataset(name="ingestion-wins")
    first.mark_validated(dataset.dataset_id)

    ingestion_id, error = second.start_ingestion(
        dataset.dataset_id, source_filename="running.csv",
    )
    assert ingestion_id is not None
    assert error is None
    with pytest.raises(ValueError, match="ingestion is in progress"):
        first.delete_dataset(dataset.dataset_id)
    assert first.get_dataset(dataset.dataset_id).status == "ingesting"
    assert len(first.ingestion_history(dataset.dataset_id)) == 1

    deletable = first.create_dataset(name="deletion-wins")
    assert first.delete_dataset(deletable.dataset_id).status == "deleted"
    rejected_id, rejected_error = second.start_ingestion(
        deletable.dataset_id, source_filename="must-not-start.csv",
    )
    assert rejected_id is None
    assert "deleted" in (rejected_error or "")
    assert first.get_dataset(deletable.dataset_id).status == "deleted"
    assert first.ingestion_history(deletable.dataset_id) == []
    assert first.delete_dataset(deletable.dataset_id).status == "deleted"
    import financial_mcp.ingest as ingest_module
    monkeypatch.setattr(ingest_module, "_dataset_manager", lambda: second)
    es_calls = []
    monkeypatch.setattr(
        ingest_module, "create_es_client",
        lambda: es_calls.append("create_es_client"),
    )
    rejected = ingest_module.run_ingest(
        "unused.json", dataset_id=deletable.dataset_id,
    )
    assert "ingestion start rejected" in (rejected.error or "")
    assert es_calls == []

    # The deletion claim also fails closed if an in-progress record exists
    # even if a damaged/legacy row has an otherwise deletable status.
    corrupted = first.create_dataset(name="active-owner")
    active_id = first.repo.record_ingestion(
        corrupted.dataset_id, "x.csv", "hash", "stage", None, 0,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE datasets SET status='active' WHERE dataset_id=?",
            (corrupted.dataset_id,),
        )
    assert first.repo.claim_dataset_deletion(corrupted.dataset_id) == "active"
    active_record = first.repo.get_ingestion(active_id)
    assert active_record is not None
    assert active_record.status == "in_progress"
    first.repo.close()
    second.repo.close()
