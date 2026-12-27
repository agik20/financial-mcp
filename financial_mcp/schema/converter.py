"""Dataset-aware CSV converter.

Reads a source CSV using a persisted :class:`ColumnMapping`, normalizes each
row into the canonical transaction schema, and returns a list of docs ready
for Elasticsearch bulk indexing.

Key differences from the legacy CSV converter:

- Column names are resolved via the mapping, not hardcoded.
- Missing optional canonical fields are set to ``None`` (never a fabricated
  default) and flagged in the document metadata.
- Transaction IDs are generated deterministically when the source has no
  explicit ID column, using :func:`financial_mcp.schema.normalizer.
  generate_transaction_id`.
- Amounts preserve sub-unit precision when the dataset declares
  ``allow_subunit``; otherwise they are quantized to whole currency
  units, rounding .5 ties **up** (``ROUND_HALF_UP``, matching the documented
  IDR whole-unit contract).
"""

import csv
import hashlib
import json
import logging
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from financial_mcp.schema.mapper import ColumnMapping, REQUIRED_CANONICAL
from financial_mcp.schema.normalizer import (
    generate_transaction_id,
    normalize_amount,
    normalize_date,
    normalize_signed_amount,
    normalize_type,
)

logger = logging.getLogger(__name__)


class ConversionError(Exception):
    """Raised when a row cannot be converted to a valid canonical document.

    Attributes:
        field: canonical field name that failed (``None`` when the error
            is not field-specific).
        value: the offending source value, truncated to 120 chars for
            safety (never includes PII beyond what was in the CSV cell).
        reason: human-readable validation reason.
    """

    def __init__(
        self,
        reason: str,
        *,
        field: Optional[str] = None,
        value: Optional[str] = None,
    ) -> None:
        super().__init__(reason)
        self.field = field
        self.value = value[:120] if value is not None else None
        self.reason = reason


def _hash_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _blank(v: Any) -> bool:
    if v is None:
        return True
    s = str(v).strip()
    return s == "" or s.lower() in ("nan", "none", "null", "-")


# Canonical fields that must be present in every output document.
_CANONICAL_OUTPUT_FIELDS: List[str] = [
    "transaction_date", "category", "type", "source_account",
    "destination_account", "amount", "signed_amount",
    "description", "pay_cycle", "transaction_id", "parent_category",
    "currency",
]


def convert_csv(
    path: str,
    dataset_id: str,
    mapping: ColumnMapping,
    *,
    currency: str = "IDR",
    allow_subunit: bool = False,
    delimiter: str = "",
    locale: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Convert a CSV file to canonical transaction documents.

    Args:
        path: Source CSV file path.
        dataset_id: The permanent dataset ID — embedded in generated
            transaction IDs so the same row in different datasets never
            collides.
        mapping: The resolved :class:`ColumnMapping` for this dataset.
        currency: ISO currency code for this dataset (never inferred).
        allow_subunit: When True, amounts may carry sub-unit precision
            (e.g. 15907.28).  When False, amounts are quantized to whole
            currency units (the legacy IDR contract).
        delimiter: CSV delimiter.  Auto-detected from the file when empty.
        locale: Explicit monetary separator convention (``"id_ID"`` or
            ``"en_US"``).  ``None`` (default) uses the legacy parser —
            backward-compatible, byte-identical to pre-Phase 8.1 behavior.

    Returns:
        A tuple of ``(documents, stats)`` where *documents* is a list of
        canonical 12-field dicts and *stats* contains:

        - ``rows_total`` / ``rows_converted`` / ``rows_skipped``
        - ``skipped_rows``: list of ``(row_index, reason)`` tuples
        - ``file_hash``: SHA-256 of the source file
        - ``currency``: the currency code used
        - ``id_strategy``: ``"source"`` when the CSV has an ID column,
          ``"generated"`` otherwise
        - ``allow_subunit``: whether sub-unit precision was preserved
    """
    # Phase 8.2 Stage 2.2: validate locale once before any row work so an
    # unsupported locale fails fast instead of being counted as skipped rows.
    from financial_mcp.datasets.models import validate_locale
    locale = validate_locale(locale)

    if delimiter:
        delim = delimiter
    else:
        with open(path, encoding="utf-8-sig", newline="") as f:
            sample = f.read(4096)
        from financial_mcp.schema.profiler import detect_delimiter
        delim = detect_delimiter(sample)

    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, delimiter=delim)
        header = next(reader)
        header = [h.strip() for h in header]

        # Build source-column → position lookup via the mapping
        src_to_pos: Dict[str, int] = {}
        for i, col in enumerate(header):
            src_to_pos[col] = i

        # Which canonical fields are actually mapped to a source column?
        has_source_id = mapping.canonical_to_source.get("transaction_id") is not None

        skipped: List[Dict[str, Any]] = []
        docs: List[Dict[str, Any]] = []
        row_index = 0

        for row in reader:
            row_index += 1
            if not any(cell.strip() for cell in row):
                continue  # silently skip fully-blank lines

            try:
                doc = _convert_row(
                    row,
                    header,
                    src_to_pos,
                    mapping,
                    dataset_id,
                    row_index,
                    has_source_id,
                    currency,
                    allow_subunit,
                    locale,
                )
            except ConversionError as exc:
                skipped.append({
                    "row": row_index,
                    "field": exc.field,
                    "value": exc.value,
                    "reason": exc.reason,
                })
                continue
            except (ValueError, KeyError) as exc:
                skipped.append({
                    "row": row_index,
                    "field": None,
                    "value": None,
                    "reason": str(exc),
                })
                continue

            docs.append(doc)

    skipped_rows_count = len(skipped)
    stats: Dict[str, Any] = {
        "rows_total": row_index,
        "rows_converted": len(docs),
        "rows_skipped": skipped_rows_count,
        "skipped_details": skipped,  # full list — no cap; all invalid rows must be diagnosable
        "file_hash": _hash_file(path),
        "currency": currency,
        "id_strategy": "source" if has_source_id else "generated",
        "allow_subunit": allow_subunit,
    }
    logger.info(
        "convert_csv: %d/%d rows converted, %d skipped (strategy=%s)",
        len(docs), row_index, skipped_rows_count, stats["id_strategy"],
    )
    return docs, stats


def _convert_row(
    row: List[str],
    header: List[str],
    src_to_pos: Dict[str, int],
    mapping: ColumnMapping,
    dataset_id: str,
    row_index: int,
    has_source_id: bool,
    currency: str,
    allow_subunit: bool,
    locale: Optional[str] = None,
) -> Dict[str, Any]:
    """Convert one raw CSV row to a canonical document.

    Raises :class:`ValueError` (or :class:`KeyError`) on bad data; the
    caller in :func:`convert_csv` catches and records it.
    """
    def get(canonical: str) -> Optional[str]:
        src = mapping.canonical_to_source.get(canonical)
        if src is None:
            return None
        pos = src_to_pos.get(src)
        if pos is None or pos >= len(row):
            return None
        val = row[pos].strip()
        return val if val else None

    # --- required fields ------------------------------------------------
    date_raw = get("transaction_date")
    if not date_raw:
        raise ConversionError(
            "missing required field: transaction_date",
            field="transaction_date", value=None,
        )

    amount_raw = get("amount")
    if not amount_raw:
        raise ConversionError(
            "missing required field: amount",
            field="amount", value=None,
        )

    type_raw = get("transaction_type")
    if not type_raw:
        raise ConversionError(
            "missing required field: transaction_type",
            field="transaction_type", value=None,
        )

    # --- normalize -------------------------------------------------------
    transaction_date = normalize_date(date_raw)
    if transaction_date is None:
        raise ConversionError(
            f"cannot parse transaction_date",
            field="transaction_date", value=date_raw,
        )

    amount_val = normalize_amount(
        amount_raw, allow_subunit=allow_subunit, locale=locale,
    )
    if amount_val is None:
        raise ConversionError(
            f"cannot parse amount",
            field="amount", value=amount_raw,
        )

    tx_type = normalize_type(type_raw)
    if tx_type is None:
        raise ConversionError(
            f"cannot parse transaction_type",
            field="transaction_type", value=type_raw,
        )

    # --- transaction ID ---------------------------------------------------
    source_id = get("transaction_id")
    if has_source_id and source_id:
        transaction_id = source_id
        id_source = "source"
    else:
        # Content-addressed stable ID (documented strategy)
        row_content = {
            "transaction_date": transaction_date,
            "amount": str(amount_val),
            "type": tx_type,
            "category": get("category"),
            "description": get("description"),
        }
        transaction_id = generate_transaction_id(dataset_id, row_content, row_index)
        id_source = "generated"

    # --- optional fields -------------------------------------------------
    category = get("category")
    description = get("description")
    source_account = get("source_account")
    destination_account = get("destination_account")
    parent_category = get("parent_category")
    pay_cycle_raw = get("pay_cycle")
    pay_cycle = normalize_date(pay_cycle_raw) if pay_cycle_raw else None

    signed_amount_raw = get("signed_amount")
    if signed_amount_raw:
        signed_amount = normalize_signed_amount(
            signed_amount_raw, allow_subunit=allow_subunit, locale=locale,
        )
    else:
        # Derive signed_amount from type + amount only when the convention
        # is unambiguous:
        #   Expense  → -amount
        #   Income   → +amount
        #   Transfer → not derivable (direction ambiguous) → None
        if tx_type == "Expense":
            signed_amount = -amount_val
        elif tx_type == "Income":
            signed_amount = amount_val
        else:
            signed_amount = None

    # For Transfer rows without a source signed_amount, the magnitude field
    # should still carry the transfer amount.
    # Note: we do NOT fabricate destination_account for Transfers.

    doc: Dict[str, Any] = {
        "transaction_date": transaction_date,
        "category": category,
        "type": tx_type,
        "source_account": source_account,
        "destination_account": destination_account,
        "amount": amount_val,
        "signed_amount": signed_amount,
        "description": description,
        "pay_cycle": pay_cycle,
        "transaction_id": transaction_id,
        "parent_category": parent_category,
        "currency": currency,
        # Provenance — not part of the 12-field contract but useful for
        # auditing; the ingest pipeline can strip it before indexing if the
        # ES mapping does not allow dynamic fields.
        "_id_source": id_source,
    }

    if allow_subunit:
        from decimal import Decimal as _D
        doc["amount"] = _D(str(doc["amount"])) if doc["amount"] is not None else None
        if doc["signed_amount"] is not None:
            doc["signed_amount"] = _D(str(doc["signed_amount"]))
    else:
        doc["amount"] = int(doc["amount"]) if doc["amount"] is not None else None
        if doc["signed_amount"] is not None:
            doc["signed_amount"] = int(doc["signed_amount"])

    return doc


def build_ingest_payload(
    docs: List[Dict[str, Any]],
    dataset_id: str,
    *,
    strip_provenance: bool = True,
) -> str:
    """Serialize converted docs into the JSON payload format expected by
    :func:`financial_mcp.ingest.run_ingest`.

    The payload is a JSON array of flat dicts.  When *strip_provenance* is
    True (default), the ``_id_source`` metadata key is removed so the
    documents conform to the strict canonical schema that
    :func:`financial_mcp.es_client.validate_transaction` enforces.
    """
    out = []
    for doc in docs:
        if strip_provenance:
            doc = {k: v for k, v in doc.items() if not k.startswith("_")}
        out.append(doc)
    return json.dumps(out, ensure_ascii=False)
