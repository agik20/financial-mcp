"""Alias registry: source column name variants -> canonical field name.

The mapping is many-to-one on purpose — different datasets name the same
semantic field differently.  Each canonical field has an ordered list of
known aliases; the first unambiguous match wins.  When two or more source
columns in a single file could plausibly map to the same canonical field
(no alias table disambiguates them), the mapper flags it as ambiguous and
requires explicit user confirmation.
"""

from typing import Dict, List, Optional

# canonical field -> (alias, ...) tuples.  Comparison is case-insensitive
# after whitespace normalisation, so "date", "Date", "DATE" all match.
ALIAS_TABLE: Dict[str, tuple] = {
    "transaction_date": (
        "date", "transaction_date", "trans_date", "txn_date",
        "tanggal", "created_at",
    ),
    "description": (
        "title", "note", "description", "detail", "detail_transaction",
        "details", "memo", "narration",
        "keterangan", "note_description",
    ),
    "transaction_type": (
        "type", "income_expense", "direction", "txn_type", "tx_type",
        "transaction_type", "kind", "income_expense",
    ),
    "category": (
        "category", "cat", "transaction_category", "label",
    ),
    "sub_category": (
        "subcategory", "sub_category", "subcat",
    ),
    "source_account": (
        "account", "source_account", "mode", "payment_method", "payment",
        "source", "source_name", "wallet",
    ),
    "destination_account": (
        "destination_account", "destination", "to_account",
    ),
    "amount": (
        "amount", "value", "amount_rupiah", "price", "cost",
    ),
    "signed_amount": (
        "signed_amount", "signed", "amount_signed", "net_amount",
    ),
    "pay_cycle": (
        "pay_cycle", "billing_cycle", "cycle", "pay_cycle_date",
    ),
    "transaction_id": (
        "id", "transaction_id", "txn_id", "tx_id", "ref", "reference",
    ),
    "parent_category": (
        "parent", "parent_category", "parent_cat",
    ),
}


def normalise_name(name: str) -> str:
    """Lowercase and collapse internal whitespace / punctuation to a single
    underscore for alias comparison."""
    import re
    s = name.strip().lower()
    s = re.sub(r"[\s\-/]+", "_", s)
    s = re.sub(r"_+", "_", s)
    return s.strip("_")


def match_aliases(header: List[str]) -> Dict[str, List[str]]:
    """Return {canonical_field: [matched source columns]} for every header
    column that matches a known alias.  A canonical field may match multiple
    source columns in a single file; those cases are handled by the mapper.
    """
    norm = [normalise_name(h) for h in header]
    result: Dict[str, List[str]] = {}
    for canon, aliases in ALIAS_TABLE.items():
        alias_set = {normalise_name(a) for a in aliases}
        matched = [h for h, n in zip(header, norm) if n in alias_set]
        if matched:
            result[canon] = matched
    return result


UNMAPPED_WARN: Optional[str] = None  # placeholder for future use
