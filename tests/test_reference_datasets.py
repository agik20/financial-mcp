"""Integration tests: three reference CSVs end-to-end (SQLite + schema only, no ES).

All tests use a temp SQLite DB so no running Elasticsearch is required.
ES-specific ingestion tests live in test_multi_dataset.py.
"""
from tests.dataset_fixture import persist_dataset_fixture

import os
import sys
import tempfile
from typing import Optional

import pytest

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import CapabilityProfile, Dataset
from financial_mcp.schema.profiler import profile_file
from financial_mcp.schema.mapper import auto_map, ColumnMapping, MappingIssue
from financial_mcp.schema.capability import compute_profile, TOOL_REQUIREMENTS, PROMPT_REQUIREMENTS
from financial_mcp.schema.converter import convert_csv
from financial_mcp.tools.capability_guard import (
    check_tool_capability,
    check_prompt_capability,
    guard_response,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")

# (path, name, currency, allow_subunit, delimiter, expected_rows, expected_doc_count)
REF_DATASETS = [
    dict(
        path=os.path.join(_DATA_DIR, "Daily Household Transactions.csv"),
        name="Daily Household Transactions",
        currency="IDR",
        allow_subunit=False,
        delimiter=";",
        rows=2461,       # total data rows
        docs=2414,       # 47 rows have #VALUE! in Amount and are skipped
    ),
    dict(
        path=os.path.join(_DATA_DIR, "Data_Finance_6_Bulan.csv"),
        name="Data Finance 6 Bulan",
        currency="IDR",
        allow_subunit=True,
        delimiter=",",
        rows=1200,
        docs=1200,
    ),
    dict(
        path=os.path.join(_DATA_DIR, "Financ - Transactions.csv"),
        name="Financ - Transactions (Reference)",
        currency="IDR",
        allow_subunit=False,
        delimiter=",",
        rows=1365,
        docs=1365,
    ),
]

# (name_substring, expected_id_strategy)
EXPECTED_ID_STRATEGY = [
    ("Daily Household", "generated"),
    ("Data Finance", "generated"),
    ("Financ - Transactions", "source"),
]


@pytest.fixture(scope="module")
def ref_files() -> list:
    """Return REF_DATASETS entries whose files exist on disk."""
    return [d for d in REF_DATASETS if os.path.isfile(d["path"])]


@pytest.fixture
def mgr(tmp_path):
    db = tmp_path / "test.sqlite3"
    return DatasetManager(db_path=str(db))


def _profile_and_map(ref: dict) -> tuple:
    return profile_file(ref["path"]), auto_map(profile_file(ref["path"]))


# ---------------------------------------------------------------------------
# Schema: profiling and mapping
# ---------------------------------------------------------------------------

def test_dataset_a_schemas_auto_map(ref_files):
    ref = next(d for d in ref_files if "Daily Household" in d["name"])
    p, m = _profile_and_map(ref)
    assert p.delimiter == ";"
    assert m.auto is True, f"expected auto-mapping, got issues: {m.issues}"
    assert m.canonical_to_source["transaction_date"] == "Date"
    assert m.canonical_to_source["description"] == "Note"
    assert m.canonical_to_source["transaction_type"] == "Income/Expense"
    assert m.canonical_to_source["category"] == "Category"
    assert m.canonical_to_source["source_account"] == "Mode"
    assert m.canonical_to_source["amount"] == "Amount"
    # no source transaction ID column
    assert m.canonical_to_source.get("transaction_id") is None


def test_dataset_b_schemas_auto_map(ref_files):
    ref = next(d for d in ref_files if "Data Finance" in d["name"])
    p, m = _profile_and_map(ref)
    assert m.auto is True
    assert m.canonical_to_source["transaction_date"] == "Date"
    assert m.canonical_to_source["description"] == "Title"
    assert m.canonical_to_source["transaction_type"] == "Type"
    assert m.canonical_to_source["category"] == "Category"
    assert m.canonical_to_source["source_account"] == "Account"
    assert m.canonical_to_source["amount"] == "Amount"


def test_dataset_c_schemas_auto_map(ref_files):
    ref = next(d for d in ref_files if "Financ - Transactions" in d["name"])
    p, m = _profile_and_map(ref)
    assert m.auto is True
    expected = {
        "transaction_date": "Date",
        "transaction_type": "Type",
        "category": "Category",
        "parent_category": "Parent",
        "source_account": "Account",
        "destination_account": "Destination Account",
        "amount": "Amount",
        "signed_amount": "Signed Amount",
        "description": "Detail Transaction",
        "pay_cycle": "Pay Cycle",
        "transaction_id": "ID",
    }
    for canon, src in expected.items():
        assert m.canonical_to_source.get(canon) == src, f"{canon} -> expected {src!r}"


# ---------------------------------------------------------------------------
# Converter: document counts, ID strategy, duplicate detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ref", REF_DATASETS, ids=[d["name"] for d in REF_DATASETS])
def test_convert_csv_doc_counts(ref, tmp_path):
    if not os.path.isfile(ref["path"]):
        pytest.skip("reference CSV not present")
    p = profile_file(ref["path"])
    m = auto_map(p)
    docs, stats = convert_csv(
        ref["path"], "ds_unit_test", m,
        currency=ref["currency"],
        allow_subunit=ref.get("allow_subunit", False),
        delimiter=ref.get("delimiter", ""),
    )
    assert stats["rows_total"] == ref["rows"]
    assert len(docs) == ref["docs"], (
        f"expected {ref['docs']} docs, got {len(docs)}; skipped: {stats['skipped_details'][:5]}"
    )


@pytest.mark.parametrize("ref,name,expected_strategy", [
    (REF_DATASETS[0], "ds_a", "generated"),
    (REF_DATASETS[1], "ds_b", "generated"),
    (REF_DATASETS[2], "ds_c", "source"),
], ids=["dataset-a", "dataset-b", "dataset-c"])
def test_id_strategy(ref, name, expected_strategy, tmp_path):
    if not os.path.isfile(ref["path"]):
        pytest.skip("reference CSV not present")
    p = profile_file(ref["path"])
    m = auto_map(p)
    _, stats = convert_csv(
        ref["path"], name, m,
        currency=ref.get("currency", "IDR"),
        allow_subunit=ref.get("allow_subunit", False),
        delimiter=ref.get("delimiter", ""),
    )
    assert stats["id_strategy"] == expected_strategy


@pytest.mark.parametrize("ref", REF_DATASETS, ids=[d["name"] for d in REF_DATASETS])
def test_no_duplicate_generated_ids(ref, tmp_path):
    if not os.path.isfile(ref["path"]):
        pytest.skip("reference CSV not present")
    p = profile_file(ref["path"])
    m = auto_map(p)
    docs, _ = convert_csv(
        ref["path"], "ds_dup_check", m,
        currency=ref.get("currency", "IDR"),
        allow_subunit=ref.get("allow_subunit", False),
        delimiter=ref.get("delimiter", ""),
    )
    ids = [d["transaction_id"] for d in docs]
    assert len(ids) == len(set(ids)), "duplicate transaction IDs generated"


# ---------------------------------------------------------------------------
# Capability profiles: correct tool/prompt statuses per dataset
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ref", REF_DATASETS, ids=[d["name"] for d in REF_DATASETS])
def test_capability_profile_computed(ref, tmp_path):
    if not os.path.isfile(ref["path"]):
        pytest.skip("reference CSV not present")
    p = profile_file(ref["path"])
    m = auto_map(p)
    cap = compute_profile("ds_test", p, m, allow_subunit=ref.get("allow_subunit", False))
    assert cap.dataset_id == "ds_test"
    # Every tool in the registry is present
    assert set(cap.tools.keys()) == set(TOOL_REQUIREMENTS.keys())
    # Every prompt in the registry is present
    assert set(cap.prompts.keys()) == set(PROMPT_REQUIREMENTS.keys())
    # available_fields + missing_fields partition the known fields
    all_fields = set(cap.available_fields) | set(cap.missing_fields)
    assert "amount" in all_fields
    assert "transaction_date" in all_fields


def test_dataset_c_fully_supported(ref_files):
    ref = next(d for d in ref_files if "Financ - Transactions" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    cap = compute_profile("ds_c", p, m)
    assert cap.tools["get_all_transactions"].status == "supported"
    assert cap.tools["query_transactions"].status == "supported"
    assert cap.tools["get_spending_by_category"].status == "supported"
    assert cap.tools["get_financial_summary"].status == "supported"
    for pname, pstat in cap.prompts.items():
        assert pstat.status == "supported", f"prompt {pname} should be supported for Dataset C"


def test_dataset_a_partial_summary(ref_files):
    ref = next(d for d in ref_files if "Daily Household" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    cap = compute_profile("ds_a", p, m)
    # No signed_amount column -> get_financial_summary is at most partial
    assert cap.tools["get_financial_summary"].status in ("partial", "unsupported")
    assert "signed_amount" not in cap.available_fields


def test_dataset_b_partial_summary(ref_files):
    ref = next(d for d in ref_files if "Data Finance" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    cap = compute_profile("ds_b", p, m, allow_subunit=True)
    assert cap.tools["get_financial_summary"].status in ("partial", "unsupported")
    assert "signed_amount" not in cap.available_fields


# ---------------------------------------------------------------------------
# Registration + persistence
# ---------------------------------------------------------------------------

def test_register_three_datasets_unique_ids(mgr, ref_files):
    if len(ref_files) < 3:
        pytest.skip("reference CSVs not all present")
    ids = []
    for ref in ref_files:
        ds = mgr.create_dataset(
            name=ref["name"],
            source_filename=os.path.basename(ref["path"]),
            currency=ref.get("currency", "IDR"),
        )
        ids.append(ds.dataset_id)
        assert ds.dataset_id.startswith("ds_")
    assert len(set(ids)) == 3, f"dataset IDs must be unique, got {ids}"


def test_register_and_persist_mapping_profile(mgr, ref_files):
    ref = next(d for d in ref_files if "Financ - Transactions" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    cap = compute_profile("placeholder", p, m)

    ds = mgr.create_dataset(
        name=ref["name"],
        source_filename=os.path.basename(ref["path"]),
        currency="IDR",
    )
    ds.capability_profile = cap
    persist_dataset_fixture(mgr.repo, ds)

    # Simulate a fresh process: reload from SQLite
    ds2 = mgr.get_dataset(ds.dataset_id)
    assert ds2.capability_profile is not None
    assert isinstance(ds2.capability_profile, CapabilityProfile)
    assert ds2.capability_profile.dataset_id == "placeholder"  # we computed with placeholder
    # Reload and re-compute with correct dataset_id
    cap2 = compute_profile(ds2.dataset_id, p, m)
    ds2.capability_profile = cap2
    persist_dataset_fixture(mgr.repo, ds2)

    ds3 = mgr.get_dataset(ds2.dataset_id)
    assert ds3.capability_profile is not None
    assert ds3.capability_profile.dataset_id == ds2.dataset_id


def test_capability_profile_roundtrip_persistence(mgr, ref_files):
    ref = next(d for d in ref_files if "Data Finance" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    cap = compute_profile("ds_x", p, m, allow_subunit=True)
    assert cap.tools["query_transactions"].status in ("partial", "supported")

    ds = mgr.create_dataset(name=ref["name"], source_filename=os.path.basename(ref["path"]), currency="IDR")
    ds.capability_profile = cap
    persist_dataset_fixture(mgr.repo, ds)

    ds2 = mgr.get_dataset(ds.dataset_id)
    assert ds2.capability_profile is not None
    assert ds2.capability_profile.tools == cap.tools
    assert ds2.capability_profile.prompts == cap.prompts
    assert ds2.capability_profile.available_fields == cap.available_fields


# ---------------------------------------------------------------------------
# Capability guard: tool and prompt level
# ---------------------------------------------------------------------------

def test_check_tool_capability_unknown_dataset():
    guard = check_tool_capability("ds_does_not_exist", "query_transactions")
    assert guard is not None
    assert guard["status"] == "unsupported"
    assert guard["dataset_id"] == "ds_does_not_exist"


def test_guard_response_none_when_supported():
    assert guard_response(None, "ds_any") is None


def test_guard_response_json_when_unsupported():
    guard = {
        "status": "unsupported",
        "tool": "query_transactions",
        "dataset_id": "ds_x",
        "missing_capabilities": ["amounts_parseable"],
        "message": "test message",
    }
    import json
    result = guard_response(guard, "ds_x")
    parsed = json.loads(result)
    assert parsed["status"] == "unsupported"
    assert parsed["missing_capabilities"] == ["amounts_parseable"]


def test_check_prompt_capability_unknown_dataset():
    """Unknown dataset → canonical dataset_not_found guard (exact shape).

    The L2 status gate (require_dataset) intercepts unknown datasets
    before the capability-profile check.  The guard must have:
    - status: "unsupported"  (triggers the prompt handler rejection text)
    - error:  "dataset_not_found"  (the canonical require_dataset code)
    - message containing the dataset_id
    """
    guard = check_prompt_capability("ds_does_not_exist", "monthly_report")
    assert guard is not None
    assert guard.get("status") == "unsupported", f"got {guard}"
    assert guard.get("error") == "dataset_not_found", f"got {guard}"
    assert "ds_does_not_exist" in guard.get("message", ""), f"got {guard}"


def test_check_prompt_capability_ingesting_status_rejected(mgr, monkeypatch):
    """INGETING status → dataset_not_active guard with exact status_detail."""
    import financial_mcp.tools.capability_guard as cg
    from financial_mcp.datasets.models import DatasetStatus
    monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
    ds = mgr.create_dataset(name="l2-ingesting-test")
    mgr.mark_validated(ds.dataset_id)
    mgr.ingest_start(ds.dataset_id)
    assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.INGESTING
    guard = check_prompt_capability(ds.dataset_id, "monthly_report")
    assert guard is not None
    assert guard.get("status") == "unsupported", f"got {guard}"
    assert guard.get("error") == "dataset_not_active", f"got {guard}"
    assert guard.get("status_detail") == "ingesting", f"got {guard}"


def test_check_prompt_capability_failed_status_rejected(mgr, monkeypatch):
    """FAILED status → dataset_not_active guard."""
    import financial_mcp.tools.capability_guard as cg
    from financial_mcp.datasets.models import DatasetStatus
    monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
    ds = mgr.create_dataset(name="l2-failed-test")
    mgr.mark_validated(ds.dataset_id)
    mgr.ingest_start(ds.dataset_id)
    mgr.mark_failed(ds.dataset_id, reason="test failure")
    assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.FAILED
    guard = check_prompt_capability(ds.dataset_id, "monthly_report")
    assert guard is not None
    assert guard.get("status") == "unsupported", f"got {guard}"
    assert guard.get("error") == "dataset_not_active", f"got {guard}"
    assert guard.get("status_detail") == "failed", f"got {guard}"


def test_check_prompt_capability_deleted_status_rejected(mgr, monkeypatch):
    """DELETED status → dataset_not_found guard."""
    import financial_mcp.tools.capability_guard as cg
    from financial_mcp.datasets.models import DatasetStatus
    monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
    ds = mgr.create_dataset(name="l2-deleted-test")
    mgr.delete_dataset(ds.dataset_id)
    assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.DELETED
    guard = check_prompt_capability(ds.dataset_id, "monthly_report")
    assert guard is not None
    assert guard.get("status") == "unsupported", f"got {guard}"
    assert guard.get("error") == "dataset_not_found", f"got {guard}"


def test_check_prompt_capability_eligible_statuses_pass(mgr, monkeypatch):
    """CREATED and ACTIVE are eligible — the status gate passes through.

    For CREATED: no profile → "No capability profile" unsupported
    (the profile-side result, NOT dataset_not_active).
    For ACTIVE with a full profile → guard is None (supported).
    """
    import financial_mcp.tools.capability_guard as cg
    from financial_mcp.datasets.models import DatasetStatus, CapabilityProfile, CapabilityStatus
    monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
    # CREATED: eligible — no profile, so profile-side unsupported, not dataset_not_active
    ds = mgr.create_dataset(name="l2-created-test")
    assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.CREATED
    guard = check_prompt_capability(ds.dataset_id, "monthly_report")
    # CREATED passes the status gate; profile check returns "No capability profile"
    if guard is not None:
        assert guard.get("status") == "unsupported", f"got {guard}"
        assert "No capability profile" in guard.get("message", ""), f"got {guard}"
        assert guard.get("error") is None, f"status gate should not have fired: {guard}"
    # ACTIVE: eligible — set a full profile, guard should be None
    mgr.mark_validated(ds.dataset_id)
    mgr.ingest_start(ds.dataset_id)
    mgr.mark_active(ds.dataset_id, "idx_t", "alias_t", 10)
    assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.ACTIVE
    from tests.profile_factory import make_profile
    full_prof = make_profile(
        ds.dataset_id,
        tools={
            "query_transactions": CapabilityStatus(status="supported"),
            "get_spending_by_category": CapabilityStatus(status="supported"),
            "get_financial_summary": CapabilityStatus(status="supported"),
        },
        prompts={},
    )
    ds2 = mgr.get_dataset(ds.dataset_id)
    ds2.capability_profile = full_prof
    persist_dataset_fixture(mgr.repo, ds2)
    guard = check_prompt_capability(ds.dataset_id, "monthly_report")
    assert guard is None, f"ACTIVE with full profile should be supported, got {guard}"


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

def test_lifecycle_created_to_validated(mgr):
    ds = mgr.create_dataset(name="lifecycle-test")
    assert ds.status == "created"
    mgr.mark_profiling(ds.dataset_id)
    assert mgr.get_dataset(ds.dataset_id).status == "profiling"
    mgr.mark_validated(ds.dataset_id)
    assert mgr.get_dataset(ds.dataset_id).status == "validated"


def test_lifecycle_invalid_transition_rejected(mgr):
    from financial_mcp.datasets.lifecycle import InvalidTransition
    ds = mgr.create_dataset(name="lifecycle-invalid")
    assert ds.status == "created"
    with pytest.raises(InvalidTransition):
        mgr.mark_failed(ds.dataset_id, "cannot go created -> failed directly")


def test_delete_refused_while_ingesting(mgr):
    from financial_mcp.datasets.models import DatasetStatus
    ds = mgr.create_dataset(name="delete-test")
    mgr.mark_validated(ds.dataset_id)
    mgr.ingest_start(ds.dataset_id)
    assert mgr.get_dataset(ds.dataset_id).status == "ingesting"
    with pytest.raises(Exception):
        mgr.delete_dataset(ds.dataset_id)


# ---------------------------------------------------------------------------
# Normalizer edge cases
# ---------------------------------------------------------------------------

def test_normalize_date_mixed_formats():
    from financial_mcp.schema.normalizer import normalize_date
    assert normalize_date("20/09/2018") == "2018-09-20"
    assert normalize_date("20/09/2018 12:04") == "2018-09-20"
    assert normalize_date("2025-07-01") == "2025-07-01"
    assert normalize_date("2/24/2026") == "2026-02-24"
    assert normalize_date("") is None
    assert normalize_date(None) is None


def test_normalize_amount_idr_formats():
    from financial_mcp.schema.normalizer import normalize_amount
    from decimal import Decimal
    assert normalize_amount("30000") == 30000
    assert normalize_amount("Rp588,000") == 588000
    assert normalize_amount("Rp1.234.567") == 1234567
    assert normalize_amount("15907.28", allow_subunit=True) == Decimal("15907.28")


def test_normalize_amount_value_error_cell():
    from financial_mcp.schema.normalizer import normalize_amount
    assert normalize_amount("#VALUE!") is None  # treated as blank, not crash


def test_normalize_type_all_variants():
    from financial_mcp.schema.normalizer import normalize_type
    assert normalize_type("EXPENSE") == "Expense"
    assert normalize_type("income") == "Income"
    assert normalize_type("transfer-out") == "Transfer"
    assert normalize_type("") is None


def test_generate_transaction_id_deterministic():
    from financial_mcp.schema.normalizer import generate_transaction_id
    row = {"transaction_date": "2018-09-20", "amount": "30000", "type": "Expense"}
    id1 = generate_transaction_id("ds_a", row, 1)
    id2 = generate_transaction_id("ds_a", row, 1)
    id3 = generate_transaction_id("ds_b", row, 1)
    assert id1 == id2
    assert id1 != id3  # different dataset → different ID


# ---------------------------------------------------------------------------
# Audit: capability consistency (item 1)
# ---------------------------------------------------------------------------

def test_transaction_type_in_available_fields_all_datasets(ref_files):
    """Each dataset's capability profile must explicitly list
    transaction_type in available_fields when the source column is mapped."""
    for ref in ref_files:
        p = profile_file(ref["path"])
        m = auto_map(p)
        cap = compute_profile("ds_audit", p, m)
        src = m.canonical_to_source.get("transaction_type")
        if src is not None:
            assert "transaction_type" in cap.available_fields, (
                f"{ref['name']}: transaction_type mapped to {src!r} "
                f"but not in available_fields={cap.available_fields}"
            )
        else:
            assert "transaction_type" in cap.missing_fields


def test_available_and_missing_fields_partition_complete(ref_files):
    """available_fields ∪ missing_fields must equal the full canonical set."""
    ref = next(d for d in ref_files if "Financ - Transactions" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    cap = compute_profile("ds_c", p, m)
    union = set(cap.available_fields) | set(cap.missing_fields)
    expected = {
        "transaction_date", "transaction_type", "amount", "signed_amount",
        "category", "sub_category", "source_account",
        "destination_account", "description", "parent_category",
        "pay_cycle", "transaction_id",
    }
    assert union == expected, (
        f"field partition mismatch: {sorted(union ^ expected)}"
    )


# ---------------------------------------------------------------------------
# Audit: prompt-partial semantics (item 2)
# ---------------------------------------------------------------------------

def test_prompt_partial_when_tool_partial(ref_files):
    """A prompt depending on a partial tool must itself be partial,
    not supported (per spec: 'A prompt that depends on a partially
    supported tool must not automatically be marked fully supported')."""
    ref = next(d for d in ref_files if "Daily Household" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    cap = compute_profile("ds_a", p, m)
    assert cap.tools["get_financial_summary"].status == "partial"
    assert cap.prompts["monthly_report"].status == "partial"
    assert "signed_amount" in cap.prompts["monthly_report"].missing_capabilities


def test_prompt_supported_when_all_tools_supported(ref_files):
    """Dataset C (fully supported) must have all three prompts 'supported'."""
    ref = next(d for d in ref_files if "Financ - Transactions" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    cap = compute_profile("ds_c", p, m)
    assert all(v.status == "supported" for v in cap.tools.values())
    for pname in cap.prompts:
        assert cap.prompts[pname].status == "supported", (
            f"{pname} should be supported for Dataset C"
        )


def test_prompt_unsupported_when_tool_unsupported():
    """A prompt whose tool dependency is unsupported must itself be unsupported."""
    from financial_mcp.schema.profiler import FileProfile
    p = FileProfile(
        delimiter=",", encoding="utf-8",
        header=["Date"], row_count=1,
        columns=[{
            "name": "Date", "distinct_count": 1,
            "samples": ["2024-01-01"], "all_values_blank": False,
            "value_type_hint": "date",
        }],
    )
    m = auto_map(p)
    cap = compute_profile("ds_minimal", p, m)
    # get_all_transactions requires amounts_parseable → unsupported
    assert cap.tools["get_all_transactions"].status == "unsupported"
    for pname in cap.prompts:
        assert cap.prompts[pname].status == "unsupported", (
            f"{pname} should be unsupported when its tool deps are unsupported"
        )


# ---------------------------------------------------------------------------
# Audit: ES subunit mapping (item 3)
# ---------------------------------------------------------------------------

def test_index_mapping_subunit_uses_scaled_float():
    from financial_mcp.es_client import INDEX_MAPPING_SUBUNIT
    props = INDEX_MAPPING_SUBUNIT["mappings"]["properties"]
    assert props["amount"]["type"] == "scaled_float"
    assert props["signed_amount"]["type"] == "scaled_float"
    assert props["amount"]["scaling_factor"] == 100
    assert INDEX_MAPPING_SUBUNIT["mappings"]["dynamic"] == "strict"


def test_index_mapping_default_uses_long():
    from financial_mcp.es_client import INDEX_MAPPING
    props = INDEX_MAPPING["mappings"]["properties"]
    assert props["amount"]["type"] == "long"
    assert props["signed_amount"]["type"] == "long"


def test_create_staging_index_selects_correct_mapping():
    """_create_staging_index must pick INDEX_MAPPING_SUBUNIT when
    allow_subunit=True and INDEX_MAPPING otherwise."""
    from financial_mcp.ingest import _create_staging_index
    from financial_mcp.es_client import INDEX_MAPPING, INDEX_MAPPING_SUBUNIT

    calls: list = []
    class FakeIndices:
        def exists(self, index): return False
        def create(self, index, settings, mappings):
            calls.append(mappings)
    class FakeClient:
        indices = FakeIndices()

    _create_staging_index(FakeClient(), "idx_a")
    assert calls[0] == INDEX_MAPPING["mappings"]

    _create_staging_index(FakeClient(), "idx_b", allow_subunit=True)
    assert calls[1] == INDEX_MAPPING_SUBUNIT["mappings"]


def test_subunit_decimal_precision_preserved():
    """The converter must produce Decimal amounts for subunit datasets,
    not int (which would silently truncate sub-unit values)."""
    from decimal import Decimal
    ref = next(d for d in REF_DATASETS if "Data Finance" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    docs, _ = convert_csv(
        ref["path"], "ds_subunit_test", m,
        currency="IDR", allow_subunit=True, delimiter=ref["delimiter"],
    )
    # Amount field must be Decimal, not int or str
    for doc in docs:
        amt = doc["amount"]
        assert isinstance(amt, Decimal), (
            f"subunit dataset amount must be Decimal, got {type(amt).__name__}: {amt!r}"
        )
    # Verify a known sub-unit value survives without truncation
    # (15907.28 would truncate to 15907 if stored as int)
    decimal_amounts = [d["amount"] for d in docs if isinstance(d["amount"], Decimal)]
    assert any(a != int(a) for a in decimal_amounts), (
        "expected at least one non-integer Decimal amount in Dataset B"
    )


# ---------------------------------------------------------------------------
# Audit: conversion stats on IngestResult (item 4)
# ---------------------------------------------------------------------------

def test_ingest_result_conversion_stats_structure(monkeypatch, mgr):
    """ingest_dataset_csv must attach conversion_stats to IngestResult
    so skipped rows are never silently discarded."""
    from financial_mcp.ingest import IngestResult, ingest_dataset_csv

    def fake_run_ingest(data_path, *, dataset_id=None, allow_subunit=False, **kw):
        return IngestResult(success=True, expected_docs=0, indexed_docs=0)

    monkeypatch.setattr("financial_mcp.ingest.run_ingest", fake_run_ingest)
    monkeypatch.setattr("financial_mcp.ingest._dataset_manager", lambda: mgr)
    ds = mgr.create_dataset(name="stats", currency="IDR", allow_subunit=False)

    ref = next(d for d in REF_DATASETS if "Daily Household" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    result = ingest_dataset_csv(
        ref["path"], ds.dataset_id, mapping=m,
        currency="IDR", allow_subunit=False, delimiter=";",
    )
    assert result.conversion_stats is not None
    cs = result.conversion_stats
    assert cs["rows_total"] == 2461
    assert cs["rows_converted"] == 2414
    assert cs["rows_skipped"] == 47
    assert len(cs["skipped_details"]) > 0
    first_skip = cs["skipped_details"][0]
    assert "row" in first_skip
    assert "reason" in first_skip
    assert "file_hash" in cs
    assert cs["id_strategy"] == "generated"


def test_ingest_result_conversion_stats_no_skips(monkeypatch, mgr):
    """Dataset C has 0 skipped rows → skipped_details must be []."""
    import financial_mcp.ingest as _ing
    from financial_mcp.ingest import IngestResult, ingest_dataset_csv

    def fake_run_ingest(data_path, *, dataset_id=None, allow_subunit=False, **kw):
        return IngestResult(success=True, expected_docs=0, indexed_docs=0)

    monkeypatch.setattr(_ing, "run_ingest", fake_run_ingest)
    monkeypatch.setattr(_ing, "_dataset_manager", lambda: mgr)
    ds = mgr.create_dataset(name="stats", currency="IDR", allow_subunit=False)
    ref = next(d for d in REF_DATASETS if "Financ - Transactions" in d["name"])
    p = profile_file(ref["path"])
    m = auto_map(p)
    result = ingest_dataset_csv(
        ref["path"], ds.dataset_id, mapping=m,
        currency="IDR", allow_subunit=False, delimiter=",",
    )
    assert result.conversion_stats is not None
    assert result.conversion_stats["rows_skipped"] == 0
    assert result.conversion_stats["skipped_details"] == []


# ---------------------------------------------------------------------------
# Audit: multi-dataset isolation (item 5)
# ---------------------------------------------------------------------------

def test_dataset_aliases_are_independent():
    from financial_mcp.es_client import dataset_alias
    a = dataset_alias("ds_aaa111")
    b = dataset_alias("ds_bbb222")
    assert a != b
    assert a.startswith("financial-ds_aaa111")
    assert b.startswith("financial-ds_bbb222")


def test_ingest_dataset_a_does_not_touch_dataset_b(mgr):
    """Ingestion of dataset A must leave dataset B's alias and index untouched."""
    ds_a = mgr.create_dataset(name="A", source_filename="a.csv", currency="IDR")
    ds_b = mgr.create_dataset(name="B", source_filename="b.csv", currency="IDR")

    mgr.mark_validated(ds_a.dataset_id)
    mgr.mark_validated(ds_b.dataset_id)

    # Simulate successful ingestion of A via begin/complete
    ing_id = mgr.begin_ingestion(
        ds_a.dataset_id,
        source_filename="a.csv",
        file_hash="abc123",
        staging_index="financial-ds_a-20250101",
        previous_index=None,
        document_count=100,
    )
    mgr.complete_ingestion(
        ds_a.dataset_id, ing_id, success=True,
        active_index="financial-ds_a-20250101",
        active_alias="financial-ds_a-active",
        doc_count=100,
    )

    # Dataset A is active
    ds_a_after = mgr.get_dataset(ds_a.dataset_id)
    assert ds_a_after.status == "active"
    assert ds_a_after.active_alias == "financial-ds_a-active"

    # Dataset B must be completely unchanged
    ds_b_after = mgr.get_dataset(ds_b.dataset_id)
    assert ds_b_after.status == "validated"
    assert ds_b_after.active_alias is None
    assert ds_b_after.active_index is None
    assert ds_b_after.document_count == 0
