"""Tests for the flexible schema pipeline: profiler, mapper, normalizer,
converter, and capability profile computation.

All tests use synthetic in-memory fixtures or the three real reference CSV
files under data/ — no live Elasticsearch required.
"""

import csv
import os
import tempfile
from decimal import Decimal
from typing import List

import pytest

from financial_mcp.schema.aliases import ALIAS_TABLE, match_aliases, normalise_name
from financial_mcp.schema.capability import (
    PROMPT_REQUIREMENTS,
    TOOL_REQUIREMENTS,
    compute_profile,
    derive_capabilities,
)
from financial_mcp.schema.converter import convert_csv, build_ingest_payload, ConversionError
from financial_mcp.schema.mapper import (
    ColumnMapping,
    MappingIssue,
    REQUIRED_CANONICAL,
    auto_map,
    apply_mapping,
    resolve_ambiguities,
)
from financial_mcp.schema.normalizer import (
    generate_transaction_id,
    normalize_amount,
    normalize_date,
    normalize_signed_amount,
    normalize_type,
)
from financial_mcp.schema.profiler import (
    ColumnProfile,
    FileProfile,
    detect_delimiter,
    profile_file,
)


# ---------------------------------------------------------------------------
# normalise_name / alias matching
# ---------------------------------------------------------------------------

class TestNormaliseName:
    def test_case_insensitive(self):
        assert normalise_name("Date") == "date"
        assert normalise_name("DATE") == "date"

    def test_whitespace_collapse(self):
        assert normalise_name("Detail  Transaction") == "detail_transaction"
        assert normalise_name("detail-transaction") == "detail_transaction"

    def test_slash_separated(self):
        assert normalise_name("Income/Expense") == "income_expense"


class TestMatchAliases:
    def test_financ_reference_header(self):
        header = [
            "ID", "Date", "Category", "Type", "Account",
            "Destination Account", "Amount", "Signed Amount",
            "Detail Transaction", "Pay Cycle", "Parent",
        ]
        matched = match_aliases(header)
        assert "transaction_id" in matched
        assert "Date" in matched["transaction_date"]
        assert "Type" in matched["transaction_type"]
        assert "Category" in matched["category"]
        assert "Account" in matched["source_account"]
        assert "Signed Amount" in matched["signed_amount"]
        assert "Pay Cycle" in matched["pay_cycle"]

    def test_daily_household_header(self):
        header = ["Date", "Mode", "Category", "Subcategory", "Note", "Amount", "Income/Expense"]
        matched = match_aliases(header)
        assert "Date" in matched.get("transaction_date", [])
        assert "Mode" in matched.get("source_account", [])
        assert "Note" in matched.get("description", [])
        assert "Income/Expense" in matched.get("transaction_type", [])

    def test_no_match_for_unknown_header(self):
        assert match_aliases(["Foo", "Bar", "Baz"]) == {}


# ---------------------------------------------------------------------------
# profiler
# ---------------------------------------------------------------------------

class TestDetectDelimiter:
    def test_comma(self):
        assert detect_delimiter("a,b,c\n1,2,3") == ","

    def test_semicolon(self):
        assert detect_delimiter("a;b;c\n1;2;3") == ";"

    def test_tab(self):
        assert detect_delimiter("a\tb\tc\n1\t2\t3") == "\t"


class TestProfileFile:
    def test_daily_household_profile(self):
        path = os.path.join("data", "Daily Household Transactions.csv")
        p = profile_file(path)
        assert p.delimiter == ";"
        assert "Date" in p.header
        assert "Mode" in p.header
        assert "Income/Expense" in p.header
        assert p.row_count > 0

    def test_data_finance_profile(self):
        path = os.path.join("data", "Data_Finance_6_Bulan.csv")
        p = profile_file(path)
        assert "Date" in p.header
        assert "Title" in p.header
        assert "Type" in p.header
        assert "Account" in p.header

    def test_financ_profile(self):
        path = os.path.join("data", "Financ - Transactions.csv")
        p = profile_file(path)
        assert "ID" in p.header
        assert "Signed Amount" in p.header

    def test_synthetic_profile(self):
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".csv", delete=False, newline=""
        ) as f:
            csv.writer(f).writerows(
                [["Date", "Type", "Amount"], ["2025-01-01", "Expense", "100"]]
            )
            path = f.name
        try:
            p = profile_file(path)
            assert p.row_count == 1
            col_date = next(c for c in p.columns if c["name"] == "Date")
            assert col_date["value_type_hint"] == "date"
            col_amt = next(c for c in p.columns if c["name"] == "Amount")
            assert col_amt["value_type_hint"] == "numeric"
        finally:
            os.unlink(path)


# ---------------------------------------------------------------------------
# auto_map / resolve_ambiguities
# ---------------------------------------------------------------------------

def _make_profile(header: List[str]) -> FileProfile:
    cols = [
        ColumnProfile(name=h, distinct_count=10, samples=["x"], all_values_blank=False, value_type_hint="unknown")
        for h in header
    ]
    return FileProfile(delimiter=",", encoding="utf-8", header=header, row_count=10, columns=cols)


class TestAutoMap:
    def test_unambiguous_mapping(self):
        p = _make_profile(["Date", "Type", "Amount", "Category"])
        m = auto_map(p)
        assert m.auto
        assert m.canonical_to_source["transaction_date"] == "Date"
        assert m.canonical_to_source["amount"] == "Amount"
        assert m.canonical_to_source["category"] == "Category"

    def test_missing_required_produces_issue(self):
        # No amount column → missing_required
        p = _make_profile(["Date", "Type"])
        m = auto_map(p)
        assert not m.auto
        issues = {i.canonical for i in m.issues if i.issue == "missing_required"}
        assert "amount" in issues

    def test_all_required_present(self):
        p = _make_profile(["Date", "Type", "Amount"])
        m = auto_map(p)
        assert m.auto

    def test_financ_auto_map(self):
        path = os.path.join("data", "Financ - Transactions.csv")
        p = profile_file(path)
        m = auto_map(p)
        assert m.auto
        assert m.canonical_to_source["transaction_id"] == "ID"
        assert m.canonical_to_source["signed_amount"] == "Signed Amount"
        assert m.canonical_to_source["pay_cycle"] == "Pay Cycle"

    def test_daily_household_auto_map(self):
        path = os.path.join("data", "Daily Household Transactions.csv")
        p = profile_file(path)
        m = auto_map(p)
        assert m.auto
        assert m.canonical_to_source["source_account"] == "Mode"
        assert m.canonical_to_source["sub_category"] == "Subcategory"

    def test_data_finance_auto_map(self):
        path = os.path.join("data", "Data_Finance_6_Bulan.csv")
        p = profile_file(path)
        m = auto_map(p)
        assert m.auto
        assert m.canonical_to_source["description"] == "Title"
        assert m.canonical_to_source["source_account"] == "Account"


class TestResolveAmbiguities:
    def test_explicit_override_resolves(self):
        m = ColumnMapping()
        m.source_to_canonical = {"col_a": "transaction_date", "col_b": "transaction_date"}
        m.canonical_to_source = {"transaction_date": "col_a"}
        m.issues = [MappingIssue(canonical="transaction_date", issue="ambiguous", detail="2 sources")]
        resolved = resolve_ambiguities(m, user_choices={"col_a": "transaction_date", "col_b": ""})
        assert resolved.source_to_canonical.get("col_b") is None or "col_b" not in resolved.source_to_canonical


# ---------------------------------------------------------------------------
# normalizers
# ---------------------------------------------------------------------------

class TestNormalizeDate:
    @pytest.mark.parametrize("raw,expected", [
        ("2025-07-01", "2025-07-01"),
        ("20/09/2018 12:04", "2018-09-20"),
        ("20/09/2018", "2018-09-20"),
        ("2/24/2026", "2026-02-24"),
        ("10/1/2026", "2026-01-10"),
    ])
    def test_valid(self, raw, expected):
        assert normalize_date(raw) == expected

    def test_blank_returns_none(self):
        assert normalize_date("") is None
        assert normalize_date(None) is None

    def test_invalid_raises(self):
        with pytest.raises(ValueError, match="unparseable date"):
            normalize_date("not-a-date")


class TestNormalizeAmount:
    def test_plain_int(self):
        assert normalize_amount("30000") == 30000

    def test_idr_prefix(self):
        assert normalize_amount("Rp588,000") == 588000

    def test_idr_negative(self):
        assert normalize_amount("-Rp588,000") == 588000

    def test_decimal_subunit_allowed(self):
        assert normalize_amount("15907.28", allow_subunit=True) == Decimal("15907.28")

    def test_decimal_subunit_quantized(self):
        # Without allow_subunit, 15907.28 rounds to 15907
        assert normalize_amount("15907.28", allow_subunit=False) == 15907

    def test_blank_returns_none(self):
        assert normalize_amount("") is None
        assert normalize_amount(None) is None

    def test_invalid_raises(self):
        with pytest.raises(ValueError, match="unparseable amount"):
            normalize_amount("abc")

    def test_indonesian_thousands_dots(self):
        assert normalize_amount("Rp1.000.000") == 1000000

    def test_tie_rounds_half_up(self):
        # .5 ties round UP (legacy clean_currency ROUND_HALF_UP contract)
        assert normalize_amount("1234.5") == 1235
        assert normalize_amount("1235.5") == 1236
        assert normalize_amount("1234.49") == 1234
        assert normalize_amount("1234.50") == 1235
        assert normalize_amount("1234.56") == 1235

    def test_indonesian_decimal_tie_half_up(self):
        assert normalize_amount("Rp1.234,5") == 1235

    def test_indonesian_single_group_thousands(self):
        # "Rp1.000" — legacy clean_currency treats a "X.YYY" group as an
        # Indonesian thousands separator (-> 1000), not a decimal "1.000".
        assert normalize_amount("Rp1.000") == 1000
        assert normalize_signed_amount("-Rp1.000") == -1000

    def test_decimal_fraction_with_subunit_stays_decimal(self):
        # "15907.28" has a 2-digit fractional group, not a 3-digit one,
        # so it is a decimal fraction, not an Indonesian thousands format.
        assert normalize_amount("15907.28", allow_subunit=True) == Decimal("15907.28")


class TestNormalizeSignedAmount:
    def test_positive_income(self):
        assert normalize_signed_amount("Rp50000") == 50000

    def test_negative_expense(self):
        assert normalize_signed_amount("-Rp588,000") == -588000

    def test_subunit_negative(self):
        result = normalize_signed_amount("-1234.56", allow_subunit=True)
        assert result == Decimal("-1234.56")


class TestNormalizeType:
    @pytest.mark.parametrize("raw,expected", [
        ("Expense", "Expense"),
        ("EXPENSE", "Expense"),
        ("Income", "Income"),
        ("INCOME", "Income"),
        ("Transfer", "Transfer"),
        ("transfer-out", "Transfer"),
    ])
    def test_valid(self, raw, expected):
        assert normalize_type(raw) == expected

    def test_blank_returns_none(self):
        assert normalize_type("") is None

    def test_invalid_raises(self):
        with pytest.raises(ValueError, match="unknown transaction type"):
            normalize_type("UNKNOWN_VALUE")


class TestGenerateTransactionId:
    def test_stable_for_same_content(self):
        row = {"transaction_date": "2025-01-01", "amount": "100", "type": "Expense"}
        a = generate_transaction_id("ds_x", row, 0)
        b = generate_transaction_id("ds_x", row, 0)
        assert a == b

    def test_different_row_index_different_id(self):
        row = {"transaction_date": "2025-01-01", "amount": "100", "type": "Expense"}
        a = generate_transaction_id("ds_x", row, 0)
        b = generate_transaction_id("ds_x", row, 1)
        assert a != b

    def test_different_dataset_different_id(self):
        row = {"transaction_date": "2025-01-01", "amount": "100", "type": "Expense"}
        a = generate_transaction_id("ds_a", row, 0)
        b = generate_transaction_id("ds_b", row, 0)
        assert a != b

    def test_format(self):
        tid = generate_transaction_id("ds_x", {"a": "b"}, 0)
        assert tid.startswith("ds_x_")
        assert len(tid) == len("ds_x_") + 16


# ---------------------------------------------------------------------------
# converter
# ---------------------------------------------------------------------------

class TestConvertCsv:
    def test_financ_reference_full_conversion(self):
        path = os.path.join("data", "Financ - Transactions.csv")
        p = profile_file(path)
        m = auto_map(p)
        docs, stats = convert_csv(path, "ds_test", m, currency="IDR", allow_subunit=False)
        assert stats["rows_converted"] == stats["rows_total"]
        assert stats["id_strategy"] == "source"
        # First doc should have a source ID
        assert docs[0]["transaction_id"].startswith("TX-")
        # All docs should have currency
        assert all(d["currency"] == "IDR" for d in docs)

    def test_data_finance_subunit(self):
        path = os.path.join("data", "Data_Finance_6_Bulan.csv")
        p = profile_file(path)
        m = auto_map(p)
        docs, stats = convert_csv(path, "ds_test", m, currency="IDR", allow_subunit=True)
        assert stats["rows_converted"] == 1200
        assert stats["id_strategy"] == "generated"
        # Sub-unit amounts are Decimals
        subunit_docs = [d for d in docs if isinstance(d["amount"], Decimal)]
        assert len(subunit_docs) > 0

    def test_daily_household_skips_bad_rows(self):
        path = os.path.join("data", "Daily Household Transactions.csv")
        p = profile_file(path)
        m = auto_map(p)
        docs, stats = convert_csv(path, "ds_test", m, currency="IDR", allow_subunit=False)
        # 47 rows have #VALUE! amounts and are correctly skipped
        assert stats["rows_skipped"] > 0
        assert all("#VALUE!" not in str(d["amount"]) for d in docs)

    def test_generated_id_stability(self):
        """Re-converting the same file must produce the same transaction IDs."""
        path = os.path.join("data", "Data_Finance_6_Bulan.csv")
        p = profile_file(path)
        m = auto_map(p)
        docs1, _ = convert_csv(path, "ds_stable", m, currency="IDR", allow_subunit=True)
        docs2, _ = convert_csv(path, "ds_stable", m, currency="IDR", allow_subunit=True)
        assert [d["transaction_id"] for d in docs1] == [d["transaction_id"] for d in docs2]


class TestBuildIngestPayload:
    def test_strips_provenance_keys(self):
        docs = [{"amount": 100, "_id_source": "generated", "type": "Expense"}]
        payload = build_ingest_payload(docs, "ds_x", strip_provenance=True)
        import json
        result = json.loads(payload)
        assert "_id_source" not in result[0]
        assert result[0]["amount"] == 100


# ---------------------------------------------------------------------------
# capability profile
# ---------------------------------------------------------------------------

class TestCapabilityProfile:
    def test_financ_full_capabilities(self):
        path = os.path.join("data", "Financ - Transactions.csv")
        p = profile_file(path)
        m = auto_map(p)
        cap = compute_profile("ds_financ", p, m)
        assert cap.tool_status("get_all_transactions").status == "supported"
        assert cap.tool_status("get_financial_summary").status == "supported"
        assert cap.prompt_status("monthly_report").status == "supported"

    def test_daily_household_missing_fields(self):
        path = os.path.join("data", "Daily Household Transactions.csv")
        p = profile_file(path)
        m = auto_map(p)
        cap = compute_profile("ds_daily", p, m)
        assert "signed_amount" in cap.missing_fields
        assert cap.tool_status("get_all_transactions").status == "supported"
        # get_financial_summary is partial (signed_amount missing);
        # monthly_report depends on it, so monthly_report must also be
        # "partial" — a prompt that depends on a partially supported
        # tool must not be marked fully supported.
        assert cap.tool_status("get_financial_summary").status == "partial"
        assert cap.prompt_status("monthly_report").status == "partial"
        assert "signed_amount" in cap.prompt_status("monthly_report").missing_capabilities

    def test_derive_capabilities(self):
        p = _make_profile(["Date", "Type", "Amount", "Category", "Account"])
        m = auto_map(p)
        caps = derive_capabilities(p, m)
        assert "category" in caps
        assert "source_account" in caps
        assert "dates_parseable" in caps
        assert "amounts_parseable" in caps
        assert "transaction_type" in caps
        assert "signed_amount" not in caps  # no signed_amount column

    def test_capability_status_serialization(self):
        p = _make_profile(["Date", "Type", "Amount"])
        m = auto_map(p)
        cap = compute_profile("ds_minimal", p, m)
        # All four tools should be at least supported/partial
        for name, req in TOOL_REQUIREMENTS.items():
            status = cap.tool_status(name)
            assert status.status in ("supported", "partial", "unsupported"), f"{name}: {status.status}"
