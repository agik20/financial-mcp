"""Registration entry points must delegate to the real CSV lifecycle."""

import hashlib
import importlib.util
from pathlib import Path

import pytest

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import DatasetStatus
from tests.test_phase631_recovery_gap_closure import FakeESClient


ROOT_SCRIPT = Path(__file__).resolve().parent.parent / "register_reference_datasets.py"
MAPPING = {
    "source_to_canonical": {
        "Date": "transaction_date",
        "Title": "description",
        "Amount": "amount",
        "Type": "transaction_type",
        "Category": "category",
        "Account": "source_account",
    },
    "canonical_to_source": {
        "transaction_date": "Date",
        "description": "Title",
        "amount": "Amount",
        "transaction_type": "Type",
        "category": "Category",
        "source_account": "Account",
    },
    "issues": [],
    "auto": True,
}


class _ESResponse:
    def __init__(self, body):
        self.body = body


class _RegistrationCat:
    def __init__(self, client):
        self.client = client

    def indices(self, index, format):
        names = self.client.index_names
        if index != "*":
            names = {name for name in names if name == index}
        return _ESResponse([
            {"index": name, "status": "open"} for name in sorted(names)
        ])


class _RegistrationES(FakeESClient):
    def __init__(self, fail_bulk=False):
        super().__init__()
        self.fail_bulk = fail_bulk
        self.cat = _RegistrationCat(self)

    def bulk(self, operations, **kwargs):
        if self.fail_bulk:
            raise RuntimeError("injected bulk failure")
        return super().bulk(operations, **kwargs)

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
            return _ESResponse({"aggregations": aggregations})
        size = (body or {}).get("size", len(docs))
        return _ESResponse({
            "hits": {
                "hits": [{"_source": doc} for doc in docs[:size]],
            },
        })


def _load_root():
    spec = importlib.util.spec_from_file_location(
        "register_reference_datasets_phase638", ROOT_SCRIPT,
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def registration_modules():
    import scripts.register_bc_only as bc

    return _load_root(), bc


def _setup_case(tmp_path, monkeypatch, fail_bulk=False, persist_mapping=True):
    import financial_mcp.datasets.manager as manager_module
    import financial_mcp.es_client as es_module
    import financial_mcp.ingest as ingest_module

    csv_path = tmp_path / "synthetic.csv"
    csv_path.write_text(
        "Date,Title,Amount,Type,Category,Account\n"
        "2026-02-03,Coffee,5000,Expense,Food,Wallet\n",
        encoding="utf-8",
    )
    mgr = DatasetManager(db_path=str(tmp_path / "registration.sqlite3"))
    ds = mgr.create_dataset(
        name="Synthetic reference",
        source_filename="synthetic.csv",
        currency="IDR",
        allow_subunit=True,
    )
    if persist_mapping:
        mgr.update_dataset(
            ds.dataset_id,
            column_mapping=MAPPING,
            value_type_hints={"Amount": "integer"},
        )
    mgr.mark_validated(ds.dataset_id)
    ds = mgr.get_dataset(ds.dataset_id)

    es = _RegistrationES(fail_bulk=fail_bulk)
    monkeypatch.setattr(ingest_module, "_dataset_manager", lambda: mgr)
    monkeypatch.setattr(ingest_module, "create_es_client", lambda: es)
    monkeypatch.setattr(es_module, "create_es_client", lambda: es)

    starts = []
    original_start = mgr.start_ingestion_with_mapping

    def count_start(*args, **kwargs):
        starts.append((args, kwargs))
        return original_start(*args, **kwargs)

    monkeypatch.setattr(mgr, "start_ingestion_with_mapping", count_start)
    return mgr, ds, csv_path, es, starts, ingest_module


def _run_registration(entry_point, modules, mgr, ds, csv_path):
    root, bc = modules
    if entry_point == "reference":
        spec = root._Spec(
            str(csv_path), "Synthetic reference", "test",
            "IDR", True,
        )
        return root._ingest_one(mgr, ds, spec, dry_run=False)
    spec = bc._Spec(
        str(csv_path), "Synthetic reference", "test", "IDR", True,
    )
    return bc.ingest_one(mgr, csv_path.name, ds, spec)


@pytest.mark.parametrize("entry_point", ["reference", "bc"])
def test_registration_success_uses_one_real_csv_lifecycle(
    tmp_path, monkeypatch, registration_modules, entry_point,
):
    mgr, ds, csv_path, es, starts, ingest_module = _setup_case(
        tmp_path, monkeypatch,
    )
    pipeline_calls = []
    pipeline_results = []
    real_pipeline = ingest_module.ingest_dataset_csv

    def observe_pipeline(*args, **kwargs):
        pipeline_calls.append((args, kwargs))
        result = real_pipeline(*args, **kwargs)
        pipeline_results.append(result)
        return result

    monkeypatch.setattr(ingest_module, "ingest_dataset_csv", observe_pipeline)

    assert _run_registration(
        entry_point, registration_modules, mgr, ds, csv_path,
    ) is True

    assert len(pipeline_calls) == 1
    assert pipeline_results[0].success is True
    assert pipeline_results[0].metadata_consistency == "consistent"
    assert len(starts) == 1
    history = mgr.ingestion_history(ds.dataset_id)
    assert len(history) == 1
    assert history[0].status == "completed"
    assert history[0].capability_status == "completed"
    assert history[0].file_hash == hashlib.sha256(csv_path.read_bytes()).hexdigest()

    after = mgr.get_dataset(ds.dataset_id)
    assert after.status == DatasetStatus.ACTIVE
    assert after.column_mapping == MAPPING
    assert after.active_alias == f"financial-{ds.dataset_id}-active"
    assert es.aliases[after.active_alias] == after.active_index
    assert after.capability_profile is not None
    assert after.capability_profile.has_field("transaction_date")
    assert after.capability_profile.has_field("amount")
    assert after.capability_profile.coverage_computed is True
    assert after.capability_profile.transaction_month_coverage == ["2026-02"]

    assert len(es.bulk_documents) == 1
    document = es.bulk_documents[0]
    assert document["transaction_date"] == "2026-02-03"
    assert document["description"] == "Coffee"
    assert document["amount"] == 5000
    assert document["category"] == "Food"
    assert document["source_account"] == "Wallet"
    mgr.repo.close()


@pytest.mark.parametrize("entry_point", ["reference", "bc"])
def test_registration_failure_is_recorded_once_by_csv_lifecycle(
    tmp_path, monkeypatch, registration_modules, entry_point, capsys,
):
    mgr, ds, csv_path, es, starts, ingest_module = _setup_case(
        tmp_path, monkeypatch, fail_bulk=True,
    )

    assert _run_registration(
        entry_point, registration_modules, mgr, ds, csv_path,
    ) is False

    assert "injected bulk failure" in capsys.readouterr().out
    assert len(starts) == 1
    history = mgr.ingestion_history(ds.dataset_id)
    assert len(history) == 1
    assert history[0].status == "failed"
    assert "injected bulk failure" in (history[0].error_message or "")
    after = mgr.get_dataset(ds.dataset_id)
    assert after.status == DatasetStatus.FAILED
    assert after.active_index is None
    assert after.active_alias is None
    assert es.aliases == {}
    assert es.bulk_documents == []
    mgr.repo.close()


def test_empty_mapping_auto_maps_and_ingests_with_resolved_mapping(
    tmp_path, monkeypatch,
):
    import financial_mcp.schema.mapper as mapper_module
    from financial_mcp.schema.mapper import ColumnMapping

    mgr, ds, csv_path, es, starts, ingest_module = _setup_case(
        tmp_path, monkeypatch, persist_mapping=False,
    )
    auto_map_calls = []
    real_auto_map = mapper_module.auto_map

    def observe_auto_map(profile):
        mapping = real_auto_map(profile)
        auto_map_calls.append(mapping)
        return mapping

    monkeypatch.setattr(mapper_module, "auto_map", observe_auto_map)
    result = ingest_module.ingest_dataset_csv(
        str(csv_path),
        ds.dataset_id,
        mapping=ColumnMapping(),
        currency="IDR",
        allow_subunit=True,
    )

    assert len(auto_map_calls) == 1
    assert auto_map_calls[0].auto is True
    assert result.success is True
    assert result.metadata_consistency == "consistent"
    assert len(starts) == 1
    history = mgr.ingestion_history(ds.dataset_id)
    assert len(history) == 1
    assert history[0].status == "completed"
    after = mgr.get_dataset(ds.dataset_id)
    assert after.status == DatasetStatus.ACTIVE
    stored_mapping = after.column_mapping["canonical_to_source"]
    for canonical, source in MAPPING["canonical_to_source"].items():
        assert stored_mapping[canonical] == source
    assert len(es.bulk_documents) == 1
    assert es.bulk_documents[0]["transaction_date"] == "2026-02-03"
    assert es.bulk_documents[0]["description"] == "Coffee"
    assert es.bulk_documents[0]["amount"] == 5000
    mgr.repo.close()
