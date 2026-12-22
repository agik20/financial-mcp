"""Focused tests for scripts/coverage_report.py.

All fixtures are synthetic — no private data/ CSVs, no private DB files.
"""

import json
import os
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

# Allow importing the script as a module (the repo root is on sys.path
# via pytest's rootdir handling).
import scripts.coverage_report as cr


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_db(tmp_path: Path, rows: list, name: str = "ds.sqlite3") -> str:
    """Create a synthetic dataset DB with the given (source_filename,
    column_mapping, currency, updated_at) rows."""
    db_path = str(tmp_path / name)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE datasets (
            dataset_id TEXT PRIMARY KEY,
            source_filename TEXT,
            currency TEXT NOT NULL DEFAULT '',
            column_mapping TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'created',
            updated_at TEXT NOT NULL
        )"""
    )
    for i, (src, mapping, cur, updated) in enumerate(rows):
        conn.execute(
            "INSERT INTO datasets (dataset_id, source_filename, currency, "
            "column_mapping, status, updated_at) VALUES (?,?,?,?,?,?)",
            (f"ds_{i:02d}", src, cur, json.dumps(mapping), "created", updated),
        )
    conn.commit()
    conn.close()
    return db_path


SINGLE_MAP_FULL = {
    "source_to_canonical": {"Amount": "amount"},
    "canonical_to_source": {"amount": "Amount"},
}


def _csv(tmp_path: Path, name: str, header: str, rows: list) -> str:
    p = tmp_path / name
    lines = [header] + [",".join(str(c) for c in r) for r in rows]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(p)


# ---------------------------------------------------------------------------
# 1. Mapping provenance
# ---------------------------------------------------------------------------

class TestLoadMappingProvenance:
    def test_single_row_returns_sqlite_provenance(self, tmp_path):
        db = _make_db(tmp_path, [
            ("in.csv", SINGLE_MAP_FULL, "IDR", "2026-01-01T00:00:00Z"),
        ])
        csv_path = _csv(tmp_path, "in.csv", "Date,Amount,Type", [])
        mapping, provenance = cr.load_mapping(csv_path, db)
        assert provenance.startswith("sqlite:in.csv")
        assert mapping.source_to_canonical == {"Amount": "amount"}

    def test_missing_db_reports_fallback_not_creates_file(self, tmp_path):
        csv_path = _csv(tmp_path, "in.csv", "Date,Amount,Type", [])
        db_path = str(tmp_path / "no-such-db.sqlite3")
        mapping, provenance = cr.load_mapping(csv_path, db_path)
        assert "auto_map" in provenance
        assert "no dataset DB" in provenance
        assert not os.path.exists(db_path), (
            "load_mapping must not create the missing DB file"
        )

    def test_ambiguous_rows_reported_explicitly(self, tmp_path):
        # Two rows with distinct mappings: the most-recently-updated
        # row (Feb) must win, and the provenance must say so.
        older_map = {"source_to_canonical": {"Old": "amount"},
                     "canonical_to_source": {"amount": "Old"}}
        newer_map = {"source_to_canonical": {"New": "amount"},
                     "canonical_to_source": {"amount": "New"}}
        db = _make_db(tmp_path, [
            ("in.csv", older_map, "IDR", "2026-01-01T00:00:00Z"),
            ("in.csv", newer_map, "IDR", "2026-02-01T00:00:00Z"),
        ])
        csv_path = _csv(tmp_path, "in.csv", "Date,Amount,Type", [])
        mapping, provenance = cr.load_mapping(csv_path, db)
        assert "AMBIGUOUS" in provenance
        assert "2 non-deleted rows matched" in provenance  # row count is named
        # Most-recently-updated row wins: "New" is the Feb mapping.
        assert mapping.source_to_canonical == {"New": "amount"}

    def test_empty_mapping_row_falls_back_explicitly(self, tmp_path):
        db = _make_db(tmp_path, [
            ("in.csv", {}, "IDR", "2026-01-01T00:00:00Z"),
        ])
        csv_path = _csv(tmp_path, "in.csv", "Date,Amount,Type", [])
        mapping, provenance = cr.load_mapping(csv_path, db)
        assert "auto_map(fallback" in provenance
        assert "empty column_mapping" in provenance

    def test_no_matching_row_falls_back(self, tmp_path):
        db = _make_db(tmp_path, [
            ("other.csv", SINGLE_MAP_FULL, "IDR", "2026-01-01T00:00:00Z"),
        ])
        csv_path = _csv(tmp_path, "in.csv", "Date,Amount,Type", [])
        mapping, provenance = cr.load_mapping(csv_path, db)
        assert "auto_map(fallback" in provenance
        assert "no non-deleted dataset row" in provenance

    def test_deleted_row_is_excluded_not_used(self, tmp_path):
        db = _make_db(tmp_path, [
            ("in.csv", SINGLE_MAP_FULL, "IDR", "2026-01-01T00:00:00Z"),
        ])
        # Flip the row to deleted after _make_db: the query's
        # status != 'deleted' filter must exclude it.
        import sqlite3
        conn = sqlite3.connect(db)
        conn.execute("UPDATE datasets SET status='deleted' "
                     "WHERE source_filename='in.csv'")
        conn.commit()
        conn.close()
        csv_path = _csv(tmp_path, "in.csv", "Date,Amount,Type", [])
        mapping, provenance = cr.load_mapping(csv_path, db)
        assert "auto_map(fallback" in provenance
        assert "no non-deleted dataset row" in provenance


# ---------------------------------------------------------------------------
# 2. Signed amount convention validation
# ---------------------------------------------------------------------------

class TestSignedAmountReport:
    def _doc(self, t, amount, signed):
        return {"type": t, "amount": amount, "signed_amount": signed}

    def test_expense_correct_negative(self):
        r = cr.signed_amount_report(
            [self._doc("Expense", 100, Decimal("-100"))]
        )
        assert r["Expense"]["correct"] == 1
        assert r["Expense"]["incorrect"] == 0

    def test_expense_incorrect_positive(self):
        r = cr.signed_amount_report(
            [self._doc("Expense", 100, Decimal("100"))]
        )
        assert r["Expense"]["incorrect"] == 1
        assert r["Expense"]["correct"] == 0

    def test_income_correct_positive(self):
        r = cr.signed_amount_report(
            [self._doc("Income", 200, Decimal("200"))]
        )
        assert r["Income"]["correct"] == 1

    def test_income_incorrect_negative(self):
        r = cr.signed_amount_report(
            [self._doc("Income", 200, Decimal("-200"))]
        )
        assert r["Income"]["incorrect"] == 1

    def test_transfer_null_is_not_applicable_not_incorrect(self):
        r = cr.signed_amount_report(
            [self._doc("Transfer", 50, None)]
        )
        assert r["Transfer"]["not_applicable"] == 1
        assert r["Transfer"]["incorrect"] == 0
        assert r["Transfer"]["missing"] == 0

    def test_transfer_populated_is_not_applicable_not_incorrect(self):
        # A source-supplied signed_amount on a Transfer row is not
        # labelled incorrect; it is counted not_applicable.
        r = cr.signed_amount_report(
            [self._doc("Transfer", 50, Decimal("-50"))]
        )
        assert r["Transfer"]["not_applicable"] == 1
        assert r["Transfer"]["incorrect"] == 0

    def test_missing_expense_signed_amount(self):
        r = cr.signed_amount_report(
            [self._doc("Expense", 100, None)]
        )
        assert r["Expense"]["missing"] == 1

    def test_expense_null_amount_no_crash_lands_not_applicable(self):
        # -None would raise TypeError; the guard returns None expected,
        # which lands in not_applicable, not a crash.
        r = cr.signed_amount_report(
            [self._doc("Expense", None, None)]
        )
        assert r["Expense"]["not_applicable"] == 1

    def test_unknown_type_lands_not_applicable(self):
        r = cr.signed_amount_report(
            [self._doc(None, 100, Decimal("-100"))]
        )
        assert r[None]["not_applicable"] == 1

    def test_mixed_types_bucketed_independently(self):
        docs = [
            self._doc("Expense", 10, Decimal("-10")),
            self._doc("Expense", 20, Decimal("20")),    # incorrect
            self._doc("Income", 30, Decimal("30")),
            self._doc("Income", 40, None),               # missing
            self._doc("Transfer", 50, None),
        ]
        r = cr.signed_amount_report(docs)
        assert r["Expense"]["correct"] == 1
        assert r["Expense"]["incorrect"] == 1
        assert r["Income"]["correct"] == 1
        assert r["Income"]["missing"] == 1
        assert r["Transfer"]["not_applicable"] == 1


# ---------------------------------------------------------------------------
# 3. Coverage denominator labeling
# ---------------------------------------------------------------------------

class TestCoverageDenominator:
    def test_field_coverage_denominator_is_converted_docs(self):
        docs = [
            {"category": "Food", "signed_amount": 5},
            {"category": None, "signed_amount": None},
            {"category": "Rent", "signed_amount": 10},
        ]
        present, denom = cr._field_coverage(docs, "category")
        assert denom == 3  # denominator is the converted-doc count
        assert present == 2
        present2, _ = cr._field_coverage(docs, "signed_amount")
        assert present2 == 2

    def test_denominator_not_source_rows(self):
        # A dataset with 100 source rows but 90 converted docs must
        # report 90, not 100, as the coverage denominator.
        docs = [{"field": "x"}] * 90
        _, denom = cr._field_coverage(docs, "field")
        assert denom == 90


# ---------------------------------------------------------------------------
# 4. Strict ISO date validation
# ---------------------------------------------------------------------------

class TestIsoDateValidation:
    @pytest.mark.parametrize("value", [
        "2025-07-01", "2024-02-29", "2000-12-31",
    ])
    def test_valid_dates(self, value):
        assert cr._valid_iso_date(value) is True

    @pytest.mark.parametrize("value", [
        "2025-13-01",   # month out of range
        "2025-02-30",   # day out of range
        "2025-07-0",    # day 0
        "2025-7-1",     # not zero-padded
        "07/01/2025",   # not ISO
        "2025-07-01T00:00:00",  # has time component, len != 10
        None,
        "",
        12345,
    ])
    def test_invalid_values(self, value):
        assert cr._valid_iso_date(value) is False


# ---------------------------------------------------------------------------
# 5. Read-only guarantee
# ---------------------------------------------------------------------------

class TestReadOnly:
    def test_load_mapping_does_not_modify_db(self, tmp_path):
        db = _make_db(tmp_path, [
            ("in.csv", SINGLE_MAP_FULL, "IDR", "2026-01-01T00:00:00Z"),
        ])
        before = Path(db).read_bytes()
        csv_path = _csv(tmp_path, "in.csv", "Date,Amount,Type", [])
        cr.load_mapping(csv_path, db)
        after = Path(db).read_bytes()
        assert before == after, "load_mapping must not modify the DB file"

    def test_load_mapping_missing_db_does_not_create(self, tmp_path):
        csv_path = _csv(tmp_path, "in.csv", "Date,Amount,Type", [])
        db_path = str(tmp_path / "fresh.sqlite3")
        cr.load_mapping(csv_path, db_path)
        assert not os.path.exists(db_path)
