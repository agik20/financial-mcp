"""Parity tests: financial behaviors the legacy converter pinned but that
the canonical pipeline (schema.converter + normalizer) must also uphold.
This file keeps the *financial* contract alive against the canonical
implementation.  Legacy-only operational behaviors (sidecar files, fail-closed
JSON output, atomic writes, CLI) are intentionally NOT ported here.

Covers (from the legacy test suite):
  - currency parsing (Rp prefix, US/ID thousands, ID decimal comma, HALF_UP
    subunit quantization, negative, NaN/blank)
  - signed-amount sign preservation and subunit quantization
  - 12-field canonical document shape, nullable fields -> None, missing ID
    -> generated deterministic ID
  - Transfer signed_amount convention: canonical writes None for Transfer
    rows without a source signed_amount (never a fabricated default).
"""

from decimal import Decimal

import pytest

from financial_mcp.schema.mapper import auto_map
from financial_mcp.schema.normalizer import (
    generate_transaction_id,
    normalize_amount,
    normalize_signed_amount,
)
from financial_mcp.schema.profiler import profile_file
from financial_mcp.schema.converter import convert_csv


# ---------------------------------------------------------------------------
# Currency parsing — canonical normalize_amount
# ---------------------------------------------------------------------------
class TestAmountParses:
    def test_rp_comma_thousands(self):
        assert normalize_amount("Rp588,000") == 588_000

    def test_plain_int(self):
        assert normalize_amount("1000") == 1_000

    def test_negative_rp(self):
        assert normalize_amount("-Rp588,000") == 588_000

    def test_indonesian_thousand_sep(self):
        assert normalize_amount("Rp1.000.000") == 1_000_000

    def test_indonesian_decimal_round_half_up(self):
        # "1.234,56" = 1234.56 -> HALF_UP to 1235 (legacy clean_currency rule)
        assert normalize_amount("Rp1.234,56") == 1_235

    def test_negative_indonesian_thousand(self):
        assert normalize_amount("-Rp1.000.000") == 1_000_000

    def test_nan_returns_none(self):
        assert normalize_amount(float("nan")) is None

    def test_none_returns_none(self):
        assert normalize_amount(None) is None

    def test_blank_returns_none(self):
        assert normalize_amount("  ") is None

    def test_invalid_raises(self):
        with pytest.raises(ValueError):
            normalize_amount("abc")


class TestSubunitParses:
    def test_decimal_subunit_preserved(self):
        assert normalize_amount("15907.28", allow_subunit=True) == Decimal("15907.28")

    def test_indonesian_decimal_subunit_preserved(self):
        assert normalize_amount("Rp1.234,56", allow_subunit=True) == Decimal("1234.56")

    def test_int_default_quantizes_to_whole_units(self):
        assert normalize_amount("1234.56") == 1_235


# ---------------------------------------------------------------------------
# Signed amounts — sign preserved; subunit quantization
# ---------------------------------------------------------------------------
class TestSignedAmounts:
    def test_income_positive(self):
        assert normalize_signed_amount("Rp1000") == 1_000

    def test_expense_negative(self):
        assert normalize_signed_amount("-Rp1000") == -1_000

    def test_subunit_preserves_precision(self):
        assert normalize_signed_amount(
            "-Rp1.234,56", allow_subunit=True
        ) == Decimal("-1234.56")

    def test_subunit_quantized_to_whole_when_not_allowed(self):
        assert normalize_signed_amount("-Rp1.234,56") == -1_235


# ---------------------------------------------------------------------------
# 12-field canonical document + transfer convention (convert_csv end-to-end)
# ---------------------------------------------------------------------------
_FINANC_HEADER = [
    "ID", "Date", "Category", "Type", "Account", "Destination Account",
    "Amount", "Detail Transaction", "Pay Cycle", "Signed Amount", "Parent",
]


def _write(tmp_path, name, rows):
    p = tmp_path / name
    p.write_text(
        "\n".join(["\t".join(_FINANC_HEADER)] + ["\t".join(r) for r in rows]),
        encoding="utf-8",
    )
    return str(p)


def _mapping_for(path):
    return auto_map(profile_file(path))


_CANON_12 = {
    "transaction_id", "transaction_date", "category", "type",
    "parent_category", "source_account", "destination_account", "amount",
    "signed_amount", "currency", "description", "pay_cycle",
}


class TestCanonicalDocs:
    def test_output_has_exactly_12_canonical_fields(self, tmp_path):
        path = _write(tmp_path, "t.csv", [
            ["1", "01/07/2025", "Grosery", "Expense", "Dana", "DANA",
             "Rp10.000", "belanja", "", "-10.000", "Harian"],
        ])
        docs, stats = convert_csv(
            path, "ds_x", _mapping_for(path), currency="IDR"
        )
        assert stats["rows_converted"] == 1
        (doc,) = docs
        canonical = {k: v for k, v in doc.items() if not k.startswith("_")}
        assert set(canonical) == _CANON_12

    def test_blank_optional_fields_become_none(self, tmp_path):
        path = _write(tmp_path, "t.csv", [
            ["2", "01/07/2025", "Grosery", "Expense", "Dana", "",
             "Rp5.000", "", "", "-5.000", ""],
        ])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        (doc,) = docs
        canonical = {k: v for k, v in doc.items() if not k.startswith("_")}
        assert canonical["destination_account"] is None
        assert canonical["description"] is None
        assert canonical["parent_category"] is None
        assert canonical["pay_cycle"] is None

    def test_transfer_without_source_signed_amount_gets_none(self, tmp_path):
        path = _write(tmp_path, "t.csv", [
            ["3", "01/07/2025", "Transfer", "Transfer", "Dana", "Bank",
             "Rp2.000", "transfer ke bank", "", "", ""],
        ])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        (doc,) = docs
        assert doc["signed_amount"] is None

    def test_missing_source_id_gets_generated_deterministic_id(self, tmp_path):
        row = ["", "01/07/2025", "Grosery", "Expense", "Dana", "",
               "Rp7.000", "x", "", "-7.000", ""]
        path1 = _write(tmp_path, "a.csv", [row])
        path2 = _write(tmp_path, "b.csv", [row])
        docs1, _ = convert_csv(path1, "ds_x", _mapping_for(path1), currency="IDR")
        docs2, _ = convert_csv(path2, "ds_x", _mapping_for(path2), currency="IDR")
        id1, id2 = docs1[0]["transaction_id"], docs2[0]["transaction_id"]
        assert id1 == id2  # deterministic for same content + dataset
        # Generated ID follows the documented {dataset}_{16-hex-sha256} form.
        assert id1.startswith("ds_x_") and len(id1.rsplit("_", 1)[1]) == 16
        # Different dataset id → different generated ID for same content.
        docs3, _ = convert_csv(path1, "ds_y", _mapping_for(path1), currency="IDR")
        assert docs3[0]["transaction_id"] != id1

    def test_generated_id_differs_by_row_index(self, tmp_path):
        # Same content, different position in file → different ID (documented trade-off).
        row = ["", "01/07/2025", "Grosery", "Expense", "Dana", "",
               "Rp7.000", "x", "", "-7.000", ""]
        path = _write(tmp_path, "t.csv", [row, list(row)])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        assert docs[0]["transaction_id"] != docs[1]["transaction_id"]

    def test_generated_id_is_reproducible_from_content(self, tmp_path):
        # The ID is content-addressed: recomputing from the same canonical
        # fields yields the same ID.
        from financial_mcp.schema.converter import generate_transaction_id
        row = ["", "01/07/2025", "Grosery", "Expense", "Dana", "",
               "Rp7.000", "x", "", "-7.000", ""]
        path = _write(tmp_path, "a.csv", [row])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        d = docs[0]
        row_content = {
            "transaction_date": d["transaction_date"],
            "amount": str(d["amount"]),
            "type": d["type"],
            "category": d["category"],
            "description": d["description"],
        }
        # Row index is 1-based in convert_csv (0 is the header row).
        assert generate_transaction_id("ds_x", row_content, 1) == d["transaction_id"]

    def test_generated_id_is_generated_not_source(self, tmp_path):
        # A row with no source transaction_id must get _id_source "generated".
        row = ["", "01/07/2025", "Grosery", "Expense", "Dana", "",
               "Rp7.000", "x", "", "-7.000", ""]
        path = _write(tmp_path, "a.csv", [row])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        assert docs[0]["_id_source"] == "generated"


# ---------------------------------------------------------------------------
# Migrated business-rule tests (from legacy tests/test_converter.py B/D class)
# ---------------------------------------------------------------------------

class TestOptionalFieldStripping:
    """Legacy B-class: optional fields with non-blank values survive, blank
    become None.  Pinned on the canonical 12-field document."""

    def test_nonblank_description_stripped_of_surrounding_whitespace(self, tmp_path):
        row = ["9", "01/07/2025", "Grosery", "Expense", "Dana", "",
               "Rp3.000", "  belanja  ", "", "-3.000", ""]
        path = _write(tmp_path, "t.csv", [row])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        assert docs[0]["description"] == "belanja"

    def test_nonblank_destination_preserved(self, tmp_path):
        row = ["10", "01/07/2025", "Transfer", "Transfer", "Dana", "Bank",
               "Rp2.000", "transfer", "", "", ""]
        path = _write(tmp_path, "t.csv", [row])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        assert docs[0]["destination_account"] == "Bank"
        # Transfer without source signed_amount → None (never fabricated)
        assert docs[0]["signed_amount"] is None

    def test_nonblank_pay_cycle_normalized_to_iso(self, tmp_path):
        # Pay Cycle column is index 8 in the fixture header.
        row = ["11", "01/07/2025", "Income", "Income", "Bank", "",
               "Rp500.000", "gaji", "31/01/2026", "500.000", ""]
        path = _write(tmp_path, "t.csv", [row])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        assert docs[0]["pay_cycle"] == "2026-01-31"


class TestAmountValidation:
    """Legacy D-class: missing/empty required amount must be recorded, not
    silently dropped.  Canonical records the skip in stats; the document is
    absent from the output."""

    def test_blank_amount_row_is_skipped_with_reason(self, tmp_path):
        row = ["", "01/07/2025", "Grosery", "Expense", "Dana", "",
               "", "x", "", "", ""]
        path = _write(tmp_path, "t.csv", [row])
        docs, stats = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        assert stats["rows_converted"] == 0
        assert stats["rows_skipped"] == 1
        assert stats["skipped_details"][0]["field"] == "amount"


class TestEndToEndPinnedValues:
    """Legacy B-class pinned end-to-end values: a fully populated row carries
    the documented derivation of signed_amount = -amount for Expense under
    allow_subunit=False (the default, int-quantized IDR contract)."""

    def test_expense_row_pins_signed_amount_and_currency(self, tmp_path):
        # Header order: ID, Date, Category, Type, Account, Destination,
        # Amount, Detail, Pay Cycle, Signed Amount, Parent.
        row = ["42", "01/07/2025", "Grosery", "Expense", "Dana", "",
               "Rp1,000", "belanja", "", "-Rp1,000", ""]
        path = _write(tmp_path, "t.csv", [row])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        d = docs[0]
        assert d["transaction_id"] == "42"          # source ID wins
        assert d["amount"] == 1000
        assert d["signed_amount"] == -1000
        assert d["currency"] == "IDR"
        assert d["type"] == "Expense"
        assert d["category"] == "Grosery"
        assert d["source_account"] == "Dana"
        assert d["destination_account"] is None

    def test_tie_amount_quantizes_half_up_end_to_end(self, tmp_path):
        row = ["", "01/07/2025", "Grosery", "Expense", "Dana", "",
               "Rp1.234,5", "x", "", "", ""]
        path = _write(tmp_path, "t.csv", [row])
        docs, _ = convert_csv(path, "ds_x", _mapping_for(path), currency="IDR")
        d = docs[0]
        assert d["amount"] == 1235
        assert d["signed_amount"] == -1235
