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
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, Optional, Tuple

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


def normalize_amount(
    value: Any,
    *,
    allow_subunit: bool = False,
) -> Optional[Decimal]:
    """Parse a raw monetary cell into a positive :class:`Decimal`.

    Handles:
      - plain integers / floats  (``30000``, ``15907.28``)
      - IDR currency prefix      (``Rp588,000``, ``-Rp588,000``)
      - Indonesian thousand-separator dots  (``Rp1.000.000``)
      - Indonesian decimal commas           (``Rp1.234,56``)

    When *allow_subunit* is False the result is quantized to an integer
    (the existing 12-field IDR contract).  When True sub-unit precision is
    preserved (Dataset B's decimal amounts).

    Returns ``None`` for blank cells.  Raises :class:`ValueError` for
    unparseable values.
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "null") or s.startswith("#"):
        return None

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
        # Indonesian thousands dots: "1.000" / "1.000.000" (2+ dot-groups of
        # exactly 3 digits) -> strip separators.  Distinguishes from a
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

    if neg:
        d = -d

    if not allow_subunit:
        d = d.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return abs(d)


def normalize_signed_amount(
    value: Any,
    *,
    allow_subunit: bool = False,
) -> Optional[Decimal]:
    """Like :func:`normalize_amount` but preserves the sign."""
    if value is None:
        return None
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "null"):
        return None
    neg = s.startswith("-")
    if neg:
        s = s[1:]
    m = _RP_PREFIX_RE.match(s)
    if m:
        s = s[m.end():]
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
    if not allow_subunit:
        d = d.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return -d if neg and d > 0 else d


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
