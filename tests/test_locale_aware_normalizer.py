"""Phase 8.1 regression tests: locale-aware monetary normalization.

Covers:
- Explicit locale-aware parsing (id_ID, en_US) via ``locale`` parameter.
- Legacy callers without locale: byte-identical to pre-Phase 8.1 behavior.
- Negative sign normalization (``-Rp588,000`` and ``Rp -588,000``).
- Invalid thousands grouping raises ValueError (no silent reinterpretation).
- Blank/whitespace handling.
- ``allow_subunit`` HALF_UP quantization (explicitly pinned, not changed).
- Converter passthrough: ``convert_csv(locale="en_US")``.
- ``normalize_amount`` magnitude contract (always non-negative).
- ``normalize_signed_amount`` sign preservation.

All assertions use exact ``Decimal`` values, never float approximations.
"""

from decimal import Decimal

import pytest

from financial_mcp.schema.normalizer import (
    normalize_amount,
    normalize_signed_amount,
)


# ---------------------------------------------------------------------------
# Locale-aware parsing: id_ID
# ---------------------------------------------------------------------------

class TestIdIdLocale:
    """id_ID: decimal comma, thousands dot.  Sub-unit mode (``allow_subunit=True``)
    preserves fractional parts; integer mode quantizes to whole units HALF_UP."""

    def test_comma_decimal_single(self):
        assert normalize_amount("1,50", locale="id_ID", allow_subunit=True) == Decimal("1.50")

    def test_comma_decimal_two_dp(self):
        assert normalize_amount("15907,28", locale="id_ID", allow_subunit=True) == Decimal("15907.28")

    def test_dot_thousands_comma_decimal(self):
        assert normalize_amount("1.234,56", locale="id_ID", allow_subunit=True) == Decimal("1234.56")

    def test_dot_thousands_only(self):
        assert normalize_amount("1.234", locale="id_ID") == Decimal("1234")

    def test_plain_int(self):
        assert normalize_amount("588000", locale="id_ID") == Decimal("588000")

    def test_negative_comma_decimal(self):
        # magnitude contract: negative input -> positive magnitude
        assert normalize_amount("-15907,28", locale="id_ID", allow_subunit=True) == Decimal("15907.28")

    def test_negative_comma_decimal_signed(self):
        assert normalize_signed_amount("-15907,28", locale="id_ID", allow_subunit=True) == Decimal("-15907.28")

    def test_rp_prefix_id_id(self):
        assert normalize_amount("Rp 15.907,28", locale="id_ID", allow_subunit=True) == Decimal("15907.28")

    def test_rp_prefix_negative_id_id(self):
        # id_ID comma = decimal separator, so "588,000" means 588.000 = 588;
        # the thousands form is "588.000".  Use the correct id_ID format.
        assert normalize_amount("-Rp 588.000", locale="id_ID") == Decimal("588000")

    def test_rp_prefix_negative_signed_id_id(self):
        # id_ID thousands form; "Rp -588.000" sign after prefix → -588000
        assert normalize_signed_amount("Rp -588.000", locale="id_ID") == Decimal("-588000")

    def test_invalid_thousands_grouping_raises(self):
        with pytest.raises(ValueError, match="unparseable amount"):
            normalize_amount("1.23,45", locale="id_ID")

    def test_invalid_thousands_grouping_two_digit_raises(self):
        with pytest.raises(ValueError, match="unparseable amount"):
            normalize_amount("1.234.56", locale="id_ID")

    def test_mixed_separators_ambiguous_raises(self):
        # "1,234.56" under id_ID: dot is NOT the thousands separator in
        # id_ID, so this is ambiguous — must not silently reinterpret.
        with pytest.raises(ValueError):
            normalize_amount("1,234.56", locale="id_ID")


# ---------------------------------------------------------------------------
# Locale-aware parsing: en_US
# ---------------------------------------------------------------------------

class TestEnUsLocale:
    """en_US: decimal dot, thousands comma.  Sub-unit mode preserves
    fractional parts; integer mode quantizes HALF_UP."""

    def test_comma_thousands_dot_decimal(self):
        assert normalize_amount("1,234.56", locale="en_US", allow_subunit=True) == Decimal("1234.56")

    def test_comma_thousands_only(self):
        assert normalize_amount("1,234", locale="en_US") == Decimal("1234")

    def test_dot_decimal_two_dp(self):
        assert normalize_amount("15907.28", locale="en_US", allow_subunit=True) == Decimal("15907.28")

    def test_plain_int(self):
        assert normalize_amount("588000", locale="en_US") == Decimal("588000")

    def test_negative_comma_thousands(self):
        assert normalize_amount("-1,234.56", locale="en_US", allow_subunit=True) == Decimal("1234.56")

    def test_negative_comma_thousands_signed(self):
        assert normalize_signed_amount("-1,234.56", locale="en_US", allow_subunit=True) == Decimal("-1234.56")

    def test_invalid_thousands_grouping_raises(self):
        # 2-digit thousands group ("12,34") is not a valid 3-digit group.
        # "12,345" would be valid (1-3 digit leading group + 3-digit group).
        with pytest.raises(ValueError, match="unparseable amount"):
            normalize_amount("12,34", locale="en_US")

    def test_invalid_thousands_grouping_two_digit_raises(self):
        # A 2-digit middle group is invalid under strict grouping.
        with pytest.raises(ValueError, match="unparseable amount"):
            normalize_amount("1,23,456", locale="en_US")  # 2-digit second group

    def test_dot_thousands_ambiguous_under_en_us(self):
        # "1.234,56" under en_US: comma is NOT the decimal separator in en_US.
        with pytest.raises(ValueError):
            normalize_amount("1.234,56", locale="en_US")


# ---------------------------------------------------------------------------
# allow_subunit quantization (HALF_UP — explicitly pinned, policy unchanged)
# ---------------------------------------------------------------------------

class TestSubunitQuantization:
    """HALF_UP rounding to whole currency units when allow_subunit=False.
    This is the existing IDR whole-unit contract and must not change."""

    def test_subunit_false_quantizes_half_up(self):
        assert normalize_amount("15907,28", locale="id_ID") == Decimal("15907")

    def test_subunit_true_preserves(self):
        assert normalize_amount("15907,28", locale="id_ID", allow_subunit=True) == Decimal("15907.28")

    def test_tie_rounds_half_up_en_us(self):
        # 1234.5 -> 1235 (HALF_UP, not banker's rounding)
        assert normalize_amount("1,234.5", locale="en_US") == Decimal("1235")

    def test_tie_rounds_half_up_id_id(self):
        # 1234,5 -> 1235
        assert normalize_amount("1.234,5", locale="id_ID") == Decimal("1235")

    def test_large_values_quantize_without_default_context_overflow(self):
        source = "123456789012345678901234567890.5"
        assert normalize_amount(source, locale="en_US") == Decimal(
            "123456789012345678901234567891"
        )

    def test_scientific_notation_is_supported_with_bounded_exponents(self):
        assert normalize_amount("1.25e2") == Decimal("125")
        assert normalize_signed_amount("-1.25e2") == Decimal("-125")
        assert normalize_amount("1e18") == Decimal("1e18")
        assert normalize_signed_amount("-1e18") == Decimal("-1e18")
        assert normalize_amount("1e-64") == Decimal("0")
        assert normalize_amount("9.223372036854775807e18") == Decimal(
            "9223372036854775807"
        )

        for normalizer in (normalize_amount, normalize_signed_amount):
            for value in (
                "1e19", "-1e19", "1e-65", "-1e-65",
                "1e1000000000", "-1e1000000000",
                "1e-1000000000", "-1e-1000000000",
            ):
                with pytest.raises(ValueError, match="exponent"):
                    normalizer(value)

    def test_amount_token_length_is_bounded_before_decimal_parsing(self):
        with pytest.raises(ValueError, match="64-character"):
            normalize_amount("1" * 65)
        with pytest.raises(ValueError, match="64-character"):
            normalize_signed_amount("1" * 65)

    def test_locale_parser_does_not_accept_scientific_notation(self):
        with pytest.raises(ValueError, match="unparseable amount"):
            normalize_amount("1,25e2", locale="id_ID", allow_subunit=True)

    @pytest.mark.parametrize("normalizer", [normalize_amount, normalize_signed_amount])
    @pytest.mark.parametrize("value", [float("inf"), float("-inf"), "Infinity"])
    def test_non_finite_values_are_rejected(self, normalizer, value):
        with pytest.raises(ValueError, match="non-finite"):
            normalizer(value, allow_subunit=True)


# ---------------------------------------------------------------------------
# Magnitude contract: normalize_amount always returns non-negative
# ---------------------------------------------------------------------------

class TestMagnitudeContract:
    def test_negative_input_returns_magnitude(self):
        # id_ID: comma is the decimal separator -> 588000 is invalid grouping,
        # so use a negative dot-thousands value to exercise the magnitude rule.
        assert normalize_amount("-588.000", locale="id_ID") == Decimal("588000")

    def test_negative_input_legacy_returns_magnitude(self):
        assert normalize_amount("-588,000") == Decimal("588000")


# ---------------------------------------------------------------------------
# Legacy callers: byte-identical to pre-Phase 8.1
# ---------------------------------------------------------------------------

class TestLegacyCallers:
    """All existing callers omit ``locale``.  Their behavior must be
    byte-identical to the pre-Phase 8.1 implementation."""

    def test_legacy_1_234_56(self):
        # Legacy parser: both separators present -> Indonesian heuristic
        assert normalize_amount("1,234.56") == Decimal("1")

    def test_legacy_1_dot_234_comma_56(self):
        assert normalize_amount("1.234,56") == Decimal("1235")

    def test_legacy_comma_thousands(self):
        assert normalize_amount("Rp588,000") == Decimal("588000")

    def test_legacy_comma_decimal_single_digit(self):
        # Legacy rule: "1,5" -> 1.5 (single-digit decimal comma)
        assert normalize_amount("1,5", allow_subunit=True) == Decimal("1.5")

    def test_legacy_blank_returns_none(self):
        assert normalize_amount("   ") is None
        assert normalize_amount(None) is None

    def test_legacy_blank_literals(self):
        assert normalize_amount("nan") is None
        assert normalize_amount("none") is None
        assert normalize_amount("null") is None

    def test_legacy_excel_formula_error(self):
        # "#VALUE!" is treated as blank by the legacy parser
        assert normalize_amount("#VALUE!") is None

    def test_legacy_invalid_raises(self):
        with pytest.raises(ValueError, match="unparseable amount"):
            normalize_amount("abc")

    def test_legacy_signed_negative_rp(self):
        assert normalize_signed_amount("-Rp588,000") == Decimal("-588000")

    def test_legacy_signed_rp_negative(self):
        # "Rp -588,000" resolves to negative in legacy parser
        # (the prefix regex swallows the inner sign)
        assert normalize_signed_amount("Rp -588,000") == Decimal("-588000")

    def test_legacy_signed_subunit_preserves(self):
        result = normalize_signed_amount("-1234.56", allow_subunit=True)
        assert result == Decimal("-1234.56")


# ---------------------------------------------------------------------------
# Empty / whitespace / currency prefix
# ---------------------------------------------------------------------------

class TestBlankAndPrefix:
    def test_empty_string_returns_none(self):
        assert normalize_amount("") is None
        assert normalize_amount("", locale="id_ID") is None

    def test_whitespace_returns_none(self):
        assert normalize_amount("   ", locale="en_US") is None

    def test_rp_prefix_en_us(self):
        assert normalize_amount("Rp 1,234.56", locale="en_US", allow_subunit=True) == Decimal("1234.56")

    def test_rupiah_negative_prefix_en_us(self):
        assert normalize_amount("-Rp 1,234.56", locale="en_US", allow_subunit=True) == Decimal("1234.56")


# ---------------------------------------------------------------------------
# Unknown locale
# ---------------------------------------------------------------------------

class TestUnknownLocale:
    def test_unknown_locale_raises(self):
        with pytest.raises(ValueError, match="unsupported amount locale"):
            normalize_amount("1,234.56", locale="fr_FR")

    def test_unknown_locale_signed_raises(self):
        with pytest.raises(ValueError, match="unsupported amount locale"):
            normalize_signed_amount("1,234.56", locale="de_DE")


# ---------------------------------------------------------------------------
# Malformed multiple sign tokens (Phase 8.1.1)
# ---------------------------------------------------------------------------

class TestMalformedSigns:
    """Multiple/conflicting sign characters must raise ValueError in the
    explicit-locale path — never be collapsed into a single sign."""

    @pytest.mark.parametrize("locale", ["id_ID", "en_US"])
    @pytest.mark.parametrize("raw", [
        "--Rp588,000",
        "-Rp -588,000",
        "Rp --588,000",
    ])
    def test_normalize_amount_rejects_multiple_signs(self, raw, locale):
        with pytest.raises(ValueError, match="unparseable amount"):
            normalize_amount(raw, locale=locale)

    @pytest.mark.parametrize("locale", ["id_ID", "en_US"])
    @pytest.mark.parametrize("raw", [
        "--Rp588,000",
        "-Rp -588,000",
        "Rp --588,000",
    ])
    def test_normalize_signed_amount_rejects_multiple_signs(self, raw, locale):
        with pytest.raises(ValueError, match="unparseable amount"):
            normalize_signed_amount(raw, locale=locale)

    def test_valid_single_sign_before_prefix_still_accepted(self):
        assert normalize_signed_amount("-Rp588,000", locale="en_US") == Decimal("-588000")
        assert normalize_amount("-Rp588,000", locale="en_US") == Decimal("588000")

    def test_valid_single_sign_after_prefix_still_accepted(self):
        assert normalize_signed_amount("Rp -588,000", locale="en_US") == Decimal("-588000")
        assert normalize_amount("Rp -588,000", locale="en_US") == Decimal("588000")

    def test_valid_unsigned_still_accepted(self):
        assert normalize_signed_amount("Rp 588,000", locale="en_US") == Decimal("588000")
        assert normalize_amount("Rp 588,000", locale="en_US") == Decimal("588000")

    def test_legacy_path_unchanged_for_malformed_signs(self):
        # The locale=None legacy path is not covered by the strict sign
        # validation; its historical behavior is preserved as-is.
        # Only assert that it still does not raise for "--Rp588,000".
        assert normalize_amount("--Rp588,000") == Decimal("588000")


# ---------------------------------------------------------------------------
# Converter passthrough
# ---------------------------------------------------------------------------

class TestConverterPassthrough:
    """``convert_csv`` accepts and forwards ``locale`` to the normalizers.
    The locale parameter is reserved for future dataset records that
    carry a locale field; it is not wired into the Dataset model yet."""

    def test_convert_csv_en_us_locale(self, tmp_path):
        from financial_mcp.schema.converter import convert_csv
        from financial_mcp.schema.mapper import auto_map
        from financial_mcp.schema.profiler import profile_file

        # Minimal header compatible with the auto-mapper
        header = ["ID", "Date", "Category", "Type", "Account", "Amount"]
        rows = [
            "\t".join(header),
            "\t".join(["1", "01/07/2025", "Food", "Expense", "Bank", "1,234.56"]),
        ]
        path = tmp_path / "en_us.csv"
        path.write_text("\n".join(rows), encoding="utf-8")

        docs, stats = convert_csv(
            str(path), "ds_test", auto_map(profile_file(str(path))),
            currency="USD", locale="en_US",
        )
        assert stats["rows_converted"] == 1
        # 1,234.56 under en_US with allow_subunit=False -> 1235 (HALF_UP)
        assert docs[0]["amount"] == 1235 or docs[0]["amount"] == Decimal("1235")

    def test_convert_csv_id_id_locale(self, tmp_path):
        from financial_mcp.schema.converter import convert_csv
        from financial_mcp.schema.mapper import auto_map
        from financial_mcp.schema.profiler import profile_file

        header = ["ID", "Date", "Category", "Type", "Account", "Amount"]
        rows = [
            "\t".join(header),
            "\t".join(["1", "01/07/2025", "Food", "Expense", "Bank", "1.234,56"]),
        ]
        path = tmp_path / "id_id.csv"
        path.write_text("\n".join(rows), encoding="utf-8")

        docs, stats = convert_csv(
            str(path), "ds_test", auto_map(profile_file(str(path))),
            currency="IDR", locale="id_ID",
        )
        assert stats["rows_converted"] == 1
        # 1.234,56 under id_ID with allow_subunit=False -> 1235 (HALF_UP)
        assert docs[0]["amount"] == 1235 or docs[0]["amount"] == Decimal("1235")

    def test_convert_csv_legacy_no_locale(self, tmp_path):
        """Without locale the converter uses the legacy parser, preserving
        byte-identical behavior."""
        from financial_mcp.schema.converter import convert_csv
        from financial_mcp.schema.mapper import auto_map
        from financial_mcp.schema.profiler import profile_file

        header = ["ID", "Date", "Category", "Type", "Account", "Amount"]
        rows = [
            "\t".join(header),
            "\t".join(["1", "01/07/2025", "Food", "Expense", "Bank", "Rp1.234,56"]),
        ]
        path = tmp_path / "legacy.csv"
        path.write_text("\n".join(rows), encoding="utf-8")

        docs, stats = convert_csv(
            str(path), "ds_test", auto_map(profile_file(str(path))),
            currency="IDR",  # no locale -> legacy
        )
        assert stats["rows_converted"] == 1
        # Legacy: Rp1.234,56 -> 1235 (HALF_UP)
        assert docs[0]["amount"] == 1235 or docs[0]["amount"] == Decimal("1235")
