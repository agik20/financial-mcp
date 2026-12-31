"""Per-column normalization into the canonical transaction schema.

Normalization rules are applied in order and each step is pure (no I/O):

- dates:      mixed dd/mm/yyyy, dd/mm/yyyy HH:MM, ISO yyyy-mm-dd -> ISO yyyy-mm-dd
- amounts:    strip "Rp" / "IDR" prefix, handle Indonesian thousand-separators,
              preserve Decimal precision for sub-unit amounts
- types:      case-insensitive normalization of direction values
- ids:        deterministic generation from content hash when source has no ID
"""

import hashlib
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any, Dict, Optional, Tuple

from financial_mcp.money_limits import (
    MAX_AMOUNT_NEGATIVE_EXPONENT,
    MAX_AMOUNT_POSITIVE_EXPONENT,
    MAX_AMOUNT_SIGNIFICANT_DIGITS,
    MAX_AMOUNT_TOKEN_CHARS,
)

# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

_DATE_FORMATS: Tuple[str, ...] = (
    "%Y-%m-%d",        # 2025-07-01
    "%d/%m/%Y %H:%M",  # 20/09/2018 12:04
    "%d/%m/%Y",        # 20/09/2018
    "%m/%d/%Y",        # 2/24/2026
    "%m/%d/%Y %H:%M",
)


def normalize_date(value: Any) -> Optional[str]:
    """Return ISO ``YYYY-MM-DD`` string, or ``None`` when the value is blank.

    Raises :class:`ValueError` when the value is non-blank but unparseable.
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"unparseable date value: {s!r}")


# ---------------------------------------------------------------------------
# Amounts
# ---------------------------------------------------------------------------

_RP_PREFIX_RE = re.compile(r"^[+-]?\s*(Rp|IDR)\s*", re.IGNORECASE)

#: Explicit locale separator conventions (Phase 8.1).
#: - ``id_ID``: decimal comma, thousands dot (``1.234,56`` == 1234.56).
#: - ``en_US``: decimal dot, thousands comma (``1,234.56`` == 1234.56).
#: Thousands groups must be exactly 3 digits; the decimal part may carry
#: any number of digits (precision is governed by ``allow_subunit`` and
#: the ES storage contract, not by the parser).
_LOCALE_SEPARATORS: Dict[str, Dict[str, str]] = {
    "id_ID": {"thousands": ".", "decimal": ","},
    "en_US": {"thousands": ",", "decimal": "."},
}


def _quantize_integer(value: Decimal, original: Any) -> Decimal:
    """Round to whole units without the default Decimal precision ceiling."""
    if not value.is_finite():
        raise ValueError(f"unparseable amount: {original!r} (non-finite value)")
    parts = value.as_tuple()
    exponent = parts.exponent
    if not isinstance(exponent, int):
        raise ValueError(f"unparseable amount: {original!r} (non-finite value)")
    if (
        exponent > MAX_AMOUNT_POSITIVE_EXPONENT
        or exponent < -MAX_AMOUNT_NEGATIVE_EXPONENT
    ):
        raise ValueError(
            f"unparseable amount: {original!r} "
            "(exponent is outside the supported monetary range)"
        )
    if len(parts.digits) > MAX_AMOUNT_SIGNIFICANT_DIGITS:
        raise ValueError(
            f"unparseable amount: {original!r} "
            f"(more than {MAX_AMOUNT_SIGNIFICANT_DIGITS} significant digits)"
        )
    precision = max(28, len(parts.digits) + abs(exponent) + 2)
    try:
        with localcontext() as context:
            context.prec = precision
            return value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise ValueError(f"unparseable amount: {original!r}") from None


def normalize_amount(
    value: Any,
    *,
    allow_subunit: bool = False,
    locale: Optional[str] = None,
) -> Optional[Decimal]:
    """Parse a raw monetary cell into a positive :class:`Decimal`.

    Handles:
      - plain integers / floats  (``30000``, ``15907.28``)
      - IDR currency prefix      (``Rp588,000``, ``-Rp588,000``,
        ``Rp -588,000``)
      - Indonesian thousand-separator dots  (``Rp1.000.000``)
      - Indonesian decimal commas           (``Rp1.234,56``)

    When *allow_subunit* is False the result is quantized to an integer
    (the existing 12-field IDR contract).  When True sub-unit precision is
    preserved (Dataset B's decimal amounts).

    *locale* selects the separator convention (Phase 8.1):

    - ``None`` (default) — the legacy parser, byte-identical to the
      pre-Phase 8.1 behavior.  A cell containing both ``.`` and ``,`` is
      always treated as Indonesian (dot thousands, comma decimal).
    - ``"id_ID"`` — decimal comma, thousands dot, with strict 3-digit
      thousands grouping; malformed or ambiguous input raises
      :class:`ValueError` instead of being silently reinterpreted.
    - ``"en_US"`` — decimal dot, thousands comma, with strict 3-digit
      thousands grouping.

    The locale is an explicit input; it is never inferred from the
    currency.  Returns ``None`` for blank cells.  Raises
    :class:`ValueError` for unparseable values or an unknown locale.
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "null") or s.startswith("#"):
        return None
    _validate_amount_token(s, value, "amount")

    if locale is None:
        # Legacy parser (byte-identical to pre-Phase 8.1 behavior):
        # the historical both-separator branch assumes Indonesian
        # formatting for every input.
        neg = s.startswith("-")
        if neg:
            s = s[1:]

        # strip currency prefix
        m = _RP_PREFIX_RE.match(s)
        if m:
            s = s[m.end():]

        # Indonesian decimal format: "1.234,56" (dot=thousand, comma=decimal)
        if "." in s and "," in s:
            s = s.replace(".", "").replace(",", ".")
        # Indonesian thousands format: "1.000.000" or "Rp1,000,000"
        elif "," in s:
            # "Rp588,000" -> 588000 ; "1,5" -> 1.5
            parts = s.split(",")
            if len(parts) == 2 and len(parts[1]) == 1:
                s = parts[0] + "." + parts[1]   # decimal comma with single digit
            else:
                s = s.replace(",", "")          # thousands separator
        elif "." in s:
            parts = s.split(".")
            # Indonesian thousands dots: "1.000" / "1.000.000" (2+ dot-groups
            # of exactly 3 digits) -> strip separators.  Distinguishes from a
            # decimal fraction "15907.28" (a non-3-digit fractional part).
            # (Legacy clean_currency treats any "X.YYY" group as thousands;
            # a 2-group "1.5" decimal-fraction input is a format the legacy
            # converter never documented, so the stricter rule is safe.)
            if len(parts) >= 2 and all(len(p) == 3 for p in parts[1:]):
                s = s.replace(".", "")
            # else: "15907.28" -> keep as decimal

        try:
            d = Decimal(s)
        except InvalidOperation:
            raise ValueError(f"unparseable amount: {value!r}") from None

        if not d.is_finite():
            raise ValueError(f"unparseable amount: {value!r} (non-finite value)")
        _validate_decimal_complexity(d, "amount")

        if neg:
            d = -d

        if not allow_subunit:
            d = _quantize_integer(d, value)
        return d.copy_abs()

    if locale not in _LOCALE_SEPARATORS:
        raise ValueError(
            f"unsupported amount locale {locale!r}; "
            f"supported: {sorted(_LOCALE_SEPARATORS)}"
        )
    body = _strip_currency_prefix(s, value)
    neg, digits = _extract_sign(body)
    d = _parse_locale_amount(digits, locale, value)
    _validate_decimal_complexity(d, "amount")
    if neg:
        d = -d
    if not allow_subunit:
        d = _quantize_integer(d, value)
    return d.copy_abs()


def normalize_signed_amount(
    value: Any,
    *,
    allow_subunit: bool = False,
    locale: Optional[str] = None,
) -> Optional[Decimal]:
    """Like :func:`normalize_amount` but preserves the sign.

    With an explicit locale both negative formats resolve to a negative
    value: ``-Rp588,000`` (sign before the prefix) and ``Rp -588,000``
    (sign after the prefix).

    When *locale* is ``None`` the legacy parser runs, byte-identical to
    the pre-Phase 8.1 behavior (which already resolved ``Rp -588,000``
    to a negative via the prefix regex's inner-sign swallowing).
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "null"):
        return None
    _validate_amount_token(s, value, "signed amount")

    if locale is None:
        neg = s.startswith("-")
        if neg:
            s = s[1:]
        m = _RP_PREFIX_RE.match(s)
        if m:
            s = s[m.end():]
        # Byte-identical to the base commit: the remainder is handed
        # straight to Decimal.  For "Rp -588,000" the regex leaves
        # "-588,000" and Decimal parses it negative; for "Rp --588,000"
        # Decimal raises on the double sign.  Do NOT strip an inner sign
        # here — that would silently accept malformed multiple signs and
        # diverge from the legacy contract.
        if "." in s and "," in s:
            s = s.replace(".", "").replace(",", ".")
        elif "," in s:
            parts = s.split(",")
            if len(parts) == 2 and len(parts[1]) == 1:
                s = parts[0] + "." + parts[1]
            else:
                s = s.replace(",", "")
        elif "." in s:
            parts = s.split(".")
            if len(parts) >= 2 and all(len(p) == 3 for p in parts[1:]):
                s = s.replace(".", "")
        try:
            d = Decimal(s)
        except InvalidOperation:
            raise ValueError(f"unparseable signed amount: {value!r}")
        if not d.is_finite():
            raise ValueError(
                f"unparseable signed amount: {value!r} (non-finite value)"
            )
        _validate_decimal_complexity(d, "signed amount")
        if not allow_subunit:
            d = _quantize_integer(d, value)
        return -d if neg and d > 0 else d

    if locale not in _LOCALE_SEPARATORS:
        raise ValueError(
            f"unsupported amount locale {locale!r}; "
            f"supported: {sorted(_LOCALE_SEPARATORS)}"
        )
    body = _strip_currency_prefix(s, value)
    neg, digits = _extract_sign(body)
    d = _parse_locale_amount(digits, locale, value)
    _validate_decimal_complexity(d, "signed amount")
    if neg:
        d = -d
    if not allow_subunit:
        d = _quantize_integer(d, value)
    return d


# ---------------------------------------------------------------------------
# Locale-aware parsing helpers (Phase 8.1)
# ---------------------------------------------------------------------------

def _validate_amount_token(s: str, original: Any, label: str) -> None:
    if len(s) > MAX_AMOUNT_TOKEN_CHARS:
        raise ValueError(
            f"unparseable {label}: input exceeds the "
            f"{MAX_AMOUNT_TOKEN_CHARS}-character limit"
        )


def _validate_decimal_complexity(value: Decimal, label: str) -> None:
    parts = value.as_tuple()
    exponent = parts.exponent
    if (
        not isinstance(exponent, int)
        or exponent > MAX_AMOUNT_POSITIVE_EXPONENT
        or exponent < -MAX_AMOUNT_NEGATIVE_EXPONENT
    ):
        raise ValueError(
            f"unparseable {label}: exponent is outside the supported "
            "monetary range"
        )
    if len(parts.digits) > MAX_AMOUNT_SIGNIFICANT_DIGITS:
        raise ValueError(
            f"unparseable {label}: input exceeds the "
            f"{MAX_AMOUNT_SIGNIFICANT_DIGITS}-digit precision limit"
        )


def _extract_sign(s: str) -> Tuple[bool, str]:
    """Split an optional leading ``-`` off *s*; the remainder never starts
    with a sign.
    """
    neg = s.startswith("-")
    return (True, s[1:]) if neg else (False, s)


def _strip_currency_prefix(s: str, value: Any) -> str:
    """Strip a leading ``Rp`` / ``IDR`` prefix and return the remaining
    signed numeric body (at most one leading ``-``).

    Strict sign validation (Phase 8.1.1): the input may carry at most ONE
    sign character, either before the currency prefix (``-Rp588,000``) or
    after it (``Rp -588,000``).  Multiple or conflicting signs
    (``--Rp588,000``, ``Rp --588,000``, ``-Rp -588,000``) raise
    :class:`ValueError` instead of being collapsed into a single sign.

    - ``-Rp588,000``  -> ``-588,000``
    - ``Rp -588,000`` -> ``-588,000``
    - ``Rp588,000``   -> ``588,000``
    """
    sign_count = s.count("-") + s.count("+")
    if sign_count > 1:
        raise ValueError(
            f"unparseable amount: {value!r} (multiple sign characters)"
        )
    neg, s = _extract_sign(s)
    if s.startswith("+"):
        s = s[1:]
    m = _RP_PREFIX_RE.match(s)
    if m:
        s = s[m.end():]
    neg_after, s = _extract_sign(s)
    if s.startswith("+"):
        s = s[1:]
    if neg:
        return "-" + s
    if neg_after:
        return "-" + s
    return s


def _valid_thousands(whole: str, thousands: str) -> bool:
    """Strict 3-digit thousands grouping: a 1-3 digit leading group
    followed by groups of exactly 3 digits."""
    groups = whole.split(thousands)
    return len(groups[0]) in (1, 2, 3) and all(len(g) == 3 for g in groups[1:])


def _parse_locale_amount(s: str, locale: str, value: Any) -> Decimal:
    """Parse *s* (no sign, no currency prefix) under *locale*.

    - plain digits (``15907``) -> 15907
    - only the decimal separator (``15907.28`` en_US, ``15907,28``
      id_ID) -> 15907.28
    - only the thousands separator: strict 3-digit groups
      (``1.234.567`` id_ID, ``1,234,567`` en_US) -> 1234567
    - both separators: strict 3-digit thousands groups plus a decimal part

    Malformed grouping raises :class:`ValueError` — ambiguous input is
    never silently reinterpreted as a different monetary value.
    """
    conf = _LOCALE_SEPARATORS[locale]
    th, dec = conf["thousands"], conf["decimal"]
    frac = ""
    if dec in s:
        if s.count(dec) > 1:
            raise ValueError(
                f"unparseable amount: {value!r} "
                "(multiple decimal separators)"
            )
        whole, _, frac = s.partition(dec)
        if th in whole:
            if not _valid_thousands(whole, th):
                raise ValueError(
                    f"unparseable amount: {value!r} "
                    f"(invalid thousands grouping for locale {locale})"
                )
            whole = whole.replace(th, "")
        if not whole.isdigit():
            raise ValueError(f"unparseable amount: {value!r}")
    else:
        whole = s
        if th in whole:
            if not _valid_thousands(whole, th):
                raise ValueError(
                    f"unparseable amount: {value!r} "
                    f"(invalid thousands grouping for locale {locale})"
                )
            whole = whole.replace(th, "")
        if not whole.isdigit():
            raise ValueError(f"unparseable amount: {value!r}")
    if frac and not frac.isdigit():
        raise ValueError(f"unparseable amount: {value!r} (bad decimal digits)")
    return Decimal(f"{whole}.{frac}" if frac else whole)


# ---------------------------------------------------------------------------
# Transaction type
# ---------------------------------------------------------------------------

_TYPE_ALIASES: Dict[str, str] = {
    "expense": "Expense",
    "income": "Income",
    "transfer": "Transfer",
    "transfer-out": "Transfer",
    "transfer-in": "Transfer",
}


def normalize_type(value: Any) -> Optional[str]:
    """Map direction/type values to the canonical Expense/Income/Transfer.

    Normalises separators (dashes, underscores, spaces) so that
    ``TRANSFER_IN``, ``transfer-in``, ``Transfer In`` etc. all resolve
    to ``Transfer``.

    Returns ``None`` when the value is blank.  Raises :class:`ValueError`
    for unknown values.
    """
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    import re as _re
    s = _re.sub(r"[-_\s]+", "-", s).strip("-")
    canonical = _TYPE_ALIASES.get(s)
    if canonical is None:
        raise ValueError(f"unknown transaction type value: {value!r}")
    return canonical


# ---------------------------------------------------------------------------
# Deterministic transaction ID
# ---------------------------------------------------------------------------

def generate_transaction_id(
    dataset_id: str,
    row_content: Dict[str, Any],
    row_index: int,
) -> str:
    """Generate a deterministic transaction ID for a row without a source ID.

    The ID is the first 16 hex chars of SHA-256 over:
    ``dataset_id | row_index | k=v …`` (canonical key order, ``None``
    values excluded).

    ``row_index`` is the 0-based position in the **current file**, so a
    given row content at a given position always produces the same ID.
    If the file is reordered the IDs change — this is the documented
    trade-off.  Datasets that carry a source transaction ID always use
    that ID instead and are unaffected by this strategy.

    Format: ``{dataset_id}_{sha256[:16]}``
    """
    payload_parts = [dataset_id, str(row_index)] + [
        f"{k}={v}" for k, v in sorted(row_content.items()) if v is not None
    ]
    digest = hashlib.sha256("|".join(payload_parts).encode("utf-8")).hexdigest()[:16]
    return f"{dataset_id}_{digest}"
