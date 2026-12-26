"""Post-conversion canonical field coverage.

Capabilities that gate *analytics* (not just filters) must reflect the
canonical data actually available to the tools after conversion, not
the source schema.  :func:`compute_post_conversion_coverage` inspects
converted documents (the same list the ingestion pipeline validates and
indexes) and reports, per transaction type, how completely
``signed_amount`` is populated.

The result feeds
:func:`financial_mcp.schema.capability.derive_capabilities` as
*signed_coverage* so the "signed_amount" capability means "Income and
Expense rows have complete signed_amount values", independent of
Transfer representation.

Phase 6.2.3.1 — field-set provenance
------------------------------------
This module reads ``type`` and ``signed_amount`` from converted
documents.  The full 12-key document schema is defined once in
:data:`financial_mcp.es_client.CANONICAL_ALL_FIELDS`; the source-side
mappable field set is defined in
:data:`financial_mcp.schema.capability.SOURCE_CANONICAL_ALL`.  No
private field-set copies are maintained in this module.
"""

from typing import Any, Dict, List, Optional


def _cov(pop_total: int, present: int) -> str:
    """Return "all" / "partial" / "none" for a population's coverage."""
    if pop_total == 0:
        # An empty population vacuously has complete coverage: there is
        # nothing that could undercount.  (e.g. a dataset with no Income
        # rows still has a reliable, complete signed-amount income total
        # of zero.)
        return "all"
    if present == 0:
        return "none"
    return "all" if present >= pop_total else "partial"


def compute_post_conversion_coverage(
    docs: List[Dict[str, Any]],
) -> Dict[str, str]:
    """Compute post-conversion ``signed_amount`` value coverage.

    Args:
        docs: Converted canonical documents (the output of
            :func:`financial_mcp.schema.converter.convert_csv`,
            provenance keys stripped or not — only ``type`` and
            ``signed_amount`` are read).

    Returns:
        Dict keyed by transaction type ``"Income"``, ``"Expense"``,
        ``"Transfer"`` (other types, if present, are also counted), each
        value one of ``"all"``, ``"partial"``, ``"none"``:

        - ``"all"``     — every row of that type has a non-null
          ``signed_amount``.
        - ``"partial"`` — some but not all rows have it.
        - ``"none"``    — no row of that type has it.

        A type with zero rows reports ``"all"`` (vacuous coverage): an
        empty population cannot undercount any total.

    Transfer rows are reported for completeness but never gate the
    "signed_amount" capability — a null Transfer signed_amount (the
    converter's direction-ambiguous convention) and a populated one are
    both neutral for Income/Expense analytics.
    """
    by_type: Dict[str, List[int]] = {}  # type -> [present, total]
    for doc in docs:
        tx_type = doc.get("type")
        if not isinstance(tx_type, str):
            continue
        entry = by_type.setdefault(tx_type, [0, 0])
        entry[1] += 1
        if doc.get("signed_amount") is not None:
            entry[0] += 1

    coverage: Dict[str, str] = {}
    for tx_type, (present, total) in by_type.items():
        coverage[tx_type] = _cov(total, present)

    # Ensure the three canonical types are always present in the result,
    # even when a dataset has no rows of that type.
    for required in ("Income", "Expense", "Transfer"):
        coverage.setdefault(required, "all")
    return coverage


def signed_coverage_is_complete(coverage: Optional[Dict[str, str]]) -> bool:
    """Return True when *coverage* reports full signed_amount coverage
    for both the Income and Expense populations — the two populations
    the cash-flow analytics actually sum.  Transfer coverage is ignored
    by design (F-054)."""
    if coverage is None:
        return False
    return (
        coverage.get("Income") == "all"
        and coverage.get("Expense") == "all"
    )


# ---------------------------------------------------------------------------
# Phase 6.2.2 — transaction month coverage
# ---------------------------------------------------------------------------

import re as _re

#: Strict YYYY-MM-DD; matches the canonical transaction_date format
#: enforced by validate_date() in es_client.py.
_MONTH_DAY_RE = _re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def compute_transaction_month_coverage(
    docs: List[Dict[str, Any]],
) -> List[str]:
    """Extract the sorted list of distinct ``YYYY-MM`` months present in
    the *docs* canonical ``transaction_date`` values.

    Args:
        docs: Converted canonical documents (the same list that is
            validated and bulk-indexed into the dataset's ES index).
            Each doc must have a ``"transaction_date"`` key with a
            strict ``YYYY-MM-DD`` string.  Malformed values are skipped
            (the strict validator would have rejected them upstream;
            this function is defensive).

    Returns:
        A sorted, deduplicated list of ``"YYYY-MM"`` strings.
        An empty list means the computation ran and found no valid
        dates (a dataset with zero rows, or all dates malformed —
        the latter is impossible after the strict validator).

        The "unknown / uncomputed" state is represented by the caller's
        field being ``None`` (the producer was never called), NOT by an
        empty list.  This function always returns a list; it never
        returns ``None``.

    The result is deterministic: the same input always produces the
    same output.
    """
    months: set = set()
    for doc in docs:
        raw = doc.get("transaction_date")
        if not isinstance(raw, str):
            continue
        m = _MONTH_DAY_RE.fullmatch(raw)
        if m:
            year, mon = m.group(1), m.group(2)
            # Defensive: validate month is 01-12
            if 1 <= int(mon) <= 12:
                months.add(f"{year}-{mon}")
    return sorted(months)
