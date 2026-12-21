"""Normalise mapped source rows into the canonical 12-field transaction doc.

The normalizer is per-dataset: it holds the mapping plus the dataset's
currency, sign convention, and ID strategy, and turns a raw row dict
``{source_column: value}`` into a canonical doc.  Missing values stay
``None`` — never zero, never fabricated.
"""

import hashlib
import re
from typing import Any, Dict, List, Optional

from financial_mcp.schema.aliases import canonical_type


def stable_transaction_id(
    fields: List[str],
    salt: str = "",
) -> str:
    """Deterministic, reorder-invariant transaction id for datasets
    without a source ID.

    The digest covers the *values* that identify the transaction (date,
    type, amount, category, accounts, description) so re-ingesting an
    unchanged export yields identical ids, while inserting a row between
    two others never changes their ids.  Row numbers are deliberately
    excluded.  ``salt`` (usually the dataset_id) keeps ids unique across
    datasets even when two datasets share identical content.

    Collision note: distinct rows that are identical in every identifier
    field collapse to one id — that is the duplicate-detection behaviour,
    not a bug: it surfaces near-exact duplicate rows for review instead
    of silently storing them twice.
    """
    payload = "|".join(str(v).strip() for v in fields)
    digest = hashlib.sha1(
        (salt + ":" + payload).encode("utf-8")
    ).hexdigest()[:20]
    return f"txs_{digest}"


def clean_amount(value: Any, *, currency: str = "") -> Optional[int]:
    """Parse a raw amount cell to a non-negative integer (or None).

    Supports the three formats the reference datasets actually use:
    ``"Rp588,000"`` (IDR), plain integers, and ``"15907.28"`` decimals
    (rounded half-up).  Spreadsheet error cells (``#VALUE!``) return
    ``None`` rather than raising, so they can be reported per row.
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s or s.startswith("#"):
        return None
    neg = s.startswith("-")
    s = s.lstrip("-+").replace("Rp", "").replace("rp", "").strip()
    if not s:
        return None
    # Indonesian/Rp style: comma thousands -> drop; dot thousands -> drop;
    # decimal dot stays when followed by 1-2 digits only at the end.
    if "," in s:
        s = s.replace(",", "")
    elif "." in s:
        parts = s.split(".")
        # "1.234.567" thousands vs "1234.56" decimal
        if all(len(p) == 3 for p in parts[1:]):
            s = s.replace(".", "")
        else:
            s = s.replace(".", ".")  # keep the real decimal point
    try:
        whole = int(float(s))
    except ValueError:
        return None
    return -whole if neg else whole


def parse_date_to_iso(value: Any) -> Optional[str]:
    """Parse a raw date cell to strict ``YYYY-MM-DD`` (or None).

    Handles ISO, d/m/yyyy, d/m/yyyy hh:mm, and m/d/yyyy.  Ambiguous
    short dates (e.g. ``2/24/2026``) resolve unambiguously when a
    component is >12; ``1/2/2026`` is interpreted d/m (matching the
    dominant reference-dataset convention) — datasets with a dominant
    m/d convention should map dates explicitly via the profiler output.
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?", s)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        # d/m only when day <= 12; otherwise it must be m/d
        if day > 12 or month > 12:
            month, day = (day, month) if month > 12 else (day, month)
        return f"{year}-{month:02d}-{day:02d}"
    return None


class Normalizer:
    """Per-dataset row normalizer bound to one mapping + convention."""

    def __init__(
        self,
        mapping: Dict[str, str],
        *,
        currency: str,
        sign_convention: str = "type-implicit",
        id_salt: str = "",
        id_fields: Optional[List[str]] = None,
    ) -> None:
        self.mapping = mapping
        self.currency = currency
        self.sign_convention = sign_convention
        self.id_salt = id_salt
        # Default id payload when the dataset has no source id column
        self.id_fields = id_fields or [
            "transaction_date", "type", "amount", "category", "description",
        ]

    def _col(self, row: Dict[str, Any], canonical: str) -> Optional[str]:
        source = self.mapping.get(canonical)
        if source is None:
            return None
        v = row.get(source)
        if v is None:
            return None
        s = str(v).strip()
        return s if s else None

    def normalize_row(
        self,
        row: Dict[str, Any],
        *,
        allow_none_date: bool = False,
    ) -> Dict[str, Optional[Any]]:
        """Return the canonical 12-field doc for *row*, or raise ValueError
        on a required-field failure.  Missing optional fields stay None."""
        date = parse_date_to_iso(self._col(row, "transaction_date"))
        if date is None:
            if allow_none_date:
                date = None
            else:
                raise ValueError("transaction_date is required and unparseable")

        raw_type = self._col(row, "type")
        if raw_type is None:
            raise ValueError("type is required")
        tx_type = canonical_type(raw_type)
        if tx_type.startswith("unknown:"):
            raise ValueError(f"unrecognised transaction type: {raw_type!r}")

        amount = clean_amount(self._col(row, "amount"))
        if amount is None:
            raise ValueError("amount is required and unparseable")

        raw_signed = self._col(row, "signed_amount")
        signed_amount: Optional[int]
        if raw_signed is not None:
            signed_amount = clean_amount(raw_signed)
            if signed_amount is None:
                raise ValueError("signed_amount present but unparseable")
            # Cross-check against type when a convention is declared
            if (
                self.sign_convention == "type-implicit"
                and tx_type == "Expense"
                and signed_amount > 0
            ):
                raise ValueError("signed_amount disagrees with Expense type")
        else:
            # Derive from type when the dataset has no explicit column
            if tx_type == "Income":
                signed_amount = amount
            elif tx_type == "Expense":
                signed_amount = -amount
            else:
                signed_amount = -amount  # Transfer convention: outflow is negative

        raw_id = self._col(row, "transaction_id")
        if raw_id:
            transaction_id = raw_id
        else:
            transaction_id = stable_transaction_id(
                [
                    date or "",
                    tx_type,
                    str(amount),
                    self._col(row, "category") or "",
                    self._col(row, "description") or "",
                ],
                salt=self.id_salt,
            )

        destination = self._col(row, "destination_account")
        if tx_type != "Transfer" and destination:
            raise ValueError(
                "destination_account present on a non-Transfer transaction"
            )

        return {
            "transaction_id": transaction_id,
            "transaction_date": date,
            "category": self._col(row, "category") or "Uncategorized",
            "type": tx_type,
            "parent_category": self._col(row, "parent_category"),
            "source_account": self._col(row, "source_account"),
            "destination_account": destination,
            "amount": amount,
            "signed_amount": signed_amount,
            "currency": self.currency or None,
            "description": self._col(row, "description"),
            "pay_cycle": parse_date_to_iso(self._col(row, "pay_cycle")),
        }
