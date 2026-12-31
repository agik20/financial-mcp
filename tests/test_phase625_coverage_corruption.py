"""Phase 6.2.5 — CONFIRMED_EMPTY warning + corrupt profile fail-closed.

AC01 UNKNOWN (coverage_computed=False) → no PERINGATAN
AC02 CONFIRMED_EMPTY (coverage_computed=True, []) → PERINGATAN for any month
AC03 KNOWN, month present → no PERINGATAN
AC04 KNOWN, month absent → PERINGATAN
AC05 invalid month still raises ValueError before coverage lookup
AC06 malformed persisted profile JSON → CorruptCapabilityProfileError, cause
AC07 Pydantic-invalid persisted profile → same error contract, cause preserved
AC08 list_datasets() never silently omits a corrupted row
AC09 monthly prompt does not downgrade corruption to UNKNOWN
AC10 capability guard does not suppress corruption / fallback
AC11 missing dataset stays DatasetNotFound, distinct from corruption
"""
from tests.dataset_fixture import persist_dataset_fixture

import json
import sqlite3

import pytest
from pydantic import ValidationError
from mcp.shared.exceptions import McpError

import financial_mcp.server as srv
import financial_mcp.tools.capability_guard as cg
from financial_mcp.datasets.manager import DatasetManager, DatasetNotFound
from financial_mcp.datasets.models import CapabilityStatus
from financial_mcp.datasets.repository import (
    CorruptCapabilityProfileError,
    CorruptDatasetRowError,
    _row_to_dataset,
)
from financial_mcp.tools.capability_guard import DatasetRequirementError
from tests.profile_factory import make_profile


def _mgr(tmp_path) -> DatasetManager:
    return DatasetManager(db_path=str(tmp_path / "phase625.sqlite3"))


def _active_dataset(tmp_path, *, coverage, coverage_computed, name="p625"):
    """Persist an ACTIVE dataset with a fully supported profile, then
    reload through a fresh manager."""
    mgr = _mgr(tmp_path)
    ds = mgr.create_dataset(name=name, source_filename="x.csv")
    mgr.mark_validated(ds.dataset_id)
    mgr.ingest_start(ds.dataset_id)
    mgr.mark_active(ds.dataset_id, "idx_p625", "ds_p625_alias", 100)
    prof = make_profile(
        ds.dataset_id,
        tools={
            "query_transactions": CapabilityStatus(status="supported"),
            "get_spending_by_category": CapabilityStatus(status="supported"),
            "get_financial_summary": CapabilityStatus(status="supported"),
        },
        prompts={"monthly_report": CapabilityStatus(status="supported")},
        transaction_month_coverage=coverage,
        coverage_computed=coverage_computed,
    )
    fresh = mgr.get_dataset(ds.dataset_id)
    fresh.capability_profile = prof
    persist_dataset_fixture(mgr.repo, fresh)

    mgr2 = _mgr(tmp_path)
    cg._manager._inst = mgr2
    return mgr2, ds.dataset_id


def _corrupt_profile_column(tmp_path, dataset_id: str, raw: str) -> None:
    conn = sqlite3.connect(str(tmp_path / "phase625.sqlite3"))
    try:
        conn.execute(
            "UPDATE datasets SET capability_profile = ? WHERE dataset_id = ?",
            (raw, dataset_id),
        )
        conn.commit()
    finally:
        conn.close()


def _corrupt_dataset_column(
    tmp_path, dataset_id: str, column: str, raw: str,
) -> None:
    allowed = {"allow_subunit", "column_mapping", "value_type_hints"}
    if column not in allowed:
        raise ValueError(f"unsupported test column: {column}")
    conn = sqlite3.connect(str(tmp_path / "phase625.sqlite3"))
    try:
        conn.execute(
            f"UPDATE datasets SET {column} = ? WHERE dataset_id = ?",
            (raw, dataset_id),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("column", "raw"),
    [
        ("column_mapping", "{broken"),
        ("value_type_hints", "{broken"),
        ("column_mapping", "[]"),
        ("value_type_hints", "[]"),
        ("allow_subunit", "invalid"),
    ],
)
def test_corrupt_json_dataset_metadata_isolated_from_healthy_rows(
    tmp_path, column, raw,
):
    mgr = _mgr(tmp_path)
    good = mgr.create_dataset(name="healthy-metadata")
    other_good = mgr.create_dataset(name="other-healthy-metadata")
    bad = mgr.create_dataset(name="corrupt-metadata")
    _corrupt_dataset_column(tmp_path, bad.dataset_id, column, raw)

    healthy, errors = mgr.repo.list_datasets_with_errors()

    assert {dataset.dataset_id for dataset in healthy} == {
        good.dataset_id,
        other_good.dataset_id,
    }
    assert len(errors) == 1
    assert errors[0].dataset_id == bad.dataset_id
    assert errors[0].metadata_field == column
    with pytest.raises(CorruptDatasetRowError) as exc_info:
        mgr.get_dataset(bad.dataset_id)
    assert exc_info.value.metadata_field == column


@pytest.mark.parametrize(
    ("column_mapping", "value_type_hints"),
    [
        ("{}", "{}"),
        ("null", "null"),
        ("", ""),
    ],
)
def test_empty_optional_json_metadata_keeps_legacy_empty_semantics(
    tmp_path, column_mapping, value_type_hints,
):
    mgr = _mgr(tmp_path)
    ds = mgr.create_dataset(name="empty-metadata")
    conn = sqlite3.connect(str(tmp_path / "phase625.sqlite3"))
    try:
        conn.execute(
            "UPDATE datasets SET column_mapping = ?, value_type_hints = ? "
            "WHERE dataset_id = ?",
            (column_mapping, value_type_hints, ds.dataset_id),
        )
        conn.commit()
    finally:
        conn.close()

    loaded = mgr.get_dataset(ds.dataset_id)

    assert loaded.column_mapping == {}
    assert loaded.value_type_hints == {}


def test_missing_value_type_hints_column_remains_a_valid_legacy_record():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """SELECT
                   'ds_legacy1' AS dataset_id,
                   'legacy' AS dataset_name,
                   '' AS description,
                   'created' AS status,
                   NULL AS source_filename,
                   NULL AS file_path,
                   '' AS currency,
                   '{}' AS column_mapping,
                   'null' AS capability_profile,
                   NULL AS active_index,
                   NULL AS active_alias,
                   0 AS document_count,
                   0 AS allow_subunit,
                   NULL AS locale,
                   '' AS created_at,
                   '' AS updated_at,
                   NULL AS last_ingested_at"""
        ).fetchone()
        dataset = _row_to_dataset(row)
    finally:
        conn.close()

    assert dataset.dataset_id == "ds_legacy1"
    assert dataset.column_mapping == {}
    assert dataset.value_type_hints == {}


class TestMonthlyWarningStates:
    """AC01–AC05: warning behaviour of the real monthly_report()."""

    def test_unknown_emits_no_warning(self, tmp_path):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=False, name="unknown",
        )
        result = srv.monthly_report("2099-12", dataset_id=ds_id)
        assert "PERINGATAN" not in result

    def test_confirmed_empty_emits_warning(self, tmp_path):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=True, name="empty",
        )
        result = srv.monthly_report("2099-12", dataset_id=ds_id)
        assert "PERINGATAN" in result
        assert "2099-12" in result
        assert "tidak memiliki data" in result

    def test_known_present_no_warning(self, tmp_path):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=["2025-01"], coverage_computed=True,
            name="known-present",
        )
        result = srv.monthly_report("2025-01", dataset_id=ds_id)
        assert "PERINGATAN" not in result

    def test_known_absent_emits_warning(self, tmp_path):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=["2025-01"], coverage_computed=True,
            name="known-absent",
        )
        result = srv.monthly_report("2025-02", dataset_id=ds_id)
        assert "PERINGATAN" in result
        assert "2025-02" in result

    def test_invalid_month_raises_before_coverage_lookup(self, tmp_path, monkeypatch):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=True, name="invalid-month",
        )

        def _boom(dataset_id):
            raise AssertionError("coverage lookup must not run for invalid month")

        monkeypatch.setattr(srv, "_coverage_months", _boom)
        with pytest.raises(ValueError, match="YYYY-MM"):
            srv.monthly_report("2026-13", dataset_id=ds_id)


class TestCorruptProfileFailClosed:
    """AC06–AC11: persisted profile corruption must fail closed."""

    def test_malformed_json_raises_corrupt_error(self, tmp_path):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=True, name="bad-json",
        )
        _corrupt_profile_column(tmp_path, ds_id, "{not valid json")

        with pytest.raises(CorruptCapabilityProfileError) as exc_info:
            mgr.get_dataset(ds_id)
        exc = exc_info.value
        assert ds_id in str(exc)
        assert isinstance(exc.__cause__, json.JSONDecodeError)

    def test_invalid_partition_raises_corrupt_error(self, tmp_path):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=True, name="bad-partition",
        )
        bad = {
            "dataset_id": ds_id,
            "available_fields": ["transaction_date", "amount"],
            "missing_fields": ["amount"],  # overlap → partition violation
        }
        _corrupt_profile_column(tmp_path, ds_id, json.dumps(bad))

        with pytest.raises(CorruptCapabilityProfileError) as exc_info:
            mgr.get_dataset(ds_id)
        exc = exc_info.value
        assert ds_id in str(exc)
        assert isinstance(exc.__cause__, ValidationError)

    def test_missing_dataset_remains_dataset_not_found(self, tmp_path):
        mgr = _mgr(tmp_path)
        with pytest.raises(DatasetNotFound):
            mgr.get_dataset("ds_does_not_exist")

    def test_list_datasets_does_not_omit_corrupted_row(self, tmp_path):
        mgr, good_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=True, name="good",
        )
        mgr.create_dataset(name="bad")
        bad_id = [d for d in mgr.list_datasets() if d.dataset_name == "bad"][0].dataset_id
        _corrupt_profile_column(tmp_path, bad_id, "{broken")

        with pytest.raises(CorruptCapabilityProfileError) as exc_info:
            mgr.list_datasets()
        assert bad_id in str(exc_info.value)

    def test_monthly_report_propagates_corruption(self, tmp_path):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=True, name="prompt-corrupt",
        )
        _corrupt_profile_column(tmp_path, ds_id, "{broken")
        with pytest.raises(McpError) as exc_info:
            srv.monthly_report("2099-12", dataset_id=ds_id)
        assert ds_id in str(exc_info.value)
        assert "prompt generation was refused" in str(exc_info.value)

    def test_capability_guard_propagates_corruption(self, tmp_path):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=True, name="guard-corrupt",
        )
        _corrupt_profile_column(tmp_path, ds_id, "{broken")
        with pytest.raises(CorruptCapabilityProfileError):
            cg.require_dataset(ds_id, "query_transactions")
        with pytest.raises(CorruptCapabilityProfileError):
            cg.check_tool_capability(ds_id, "query_transactions")
        with pytest.raises(CorruptCapabilityProfileError):
            cg.check_prompt_capability(ds_id, "monthly_report", month="2099-12")

    def test_require_dataset_returns_dataset_and_raises_typed_gate_errors(self, tmp_path):
        mgr, ds_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=True, name="typed-gate",
        )
        ds = cg.require_dataset(ds_id, "query_transactions")
        assert ds.dataset_id == ds_id
        assert not isinstance(ds, dict)
        with pytest.raises(DatasetRequirementError) as exc_info:
            cg.require_dataset("bad-id", "query_transactions")
        assert exc_info.value.code == "invalid_dataset_id"

    def test_corrupt_profile_listing_isolates_healthy_rows(self, tmp_path):
        mgr, good_id = _active_dataset(
            tmp_path, coverage=[], coverage_computed=True, name="good-list-row",
        )
        bad = mgr.create_dataset(name="bad-list-row")
        _corrupt_profile_column(tmp_path, bad.dataset_id, "{broken")
        healthy, errors = mgr.repo.list_datasets_with_errors()
        assert [dataset.dataset_id for dataset in healthy] == [good_id]
        assert len(errors) == 1
        assert isinstance(errors[0], CorruptDatasetRowError)
        assert errors[0].dataset_id == bad.dataset_id
