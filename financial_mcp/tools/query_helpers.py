"""Shared Elasticsearch query helpers for stable financial filtering."""

from datetime import date, timedelta
from typing import Any, Dict, Optional


def date_range_clause(
    start_date: Optional[str], end_date: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Build a calendar-date range with an inclusive end date.

    Elasticsearch parses a date-only ``lte`` value at midnight, excluding
    documents later on that end date. Advancing one day and using ``lt``
    preserves inclusive user-facing date semantics for date-time mappings.
    """
    if not start_date and not end_date:
        return None
    bounds: Dict[str, str] = {}
    if start_date:
        bounds["gte"] = start_date
    if end_date:
        bounds["lt"] = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
    return {"range": {"transaction_date": bounds}}


def exact_case_insensitive_term(field: str, value: str) -> Dict[str, Any]:
    """Return an exact keyword term query that ignores letter case."""
    return {"term": {field: {"value": value, "case_insensitive": True}}}
