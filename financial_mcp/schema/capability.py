"""Dataset capability profiles: what a dataset's fields DO, not just what
it contains.

A capability is a *declared requirement* (which canonical fields must be
present, and with what quality) evaluated against the dataset's mapping,
not a hardcoded per-dataset list.  Tool and prompt statuses follow from
which capabilities pass.
"""

from typing import Any, Dict, List, Optional, Set


def _field_quality(mapping: Dict[str, str], field: str) -> str:
    """Return "present", "missing", or "ambiguous" for a canonical field."""
    if field in mapping and mapping[field]:
        return "present"
    return "missing"


#: Capability registry.  Each capability names the canonical fields it
#: needs, the minimum quality, and a one-line explanation of what becomes
#: unavailable when it is missing.  Tools and prompts declare which
#: capabilities they need via ``TOOL_CAPABILITIES`` / ``PROMPT_CAPABILITIES``
#: below.
CAPABILITIES: Dict[str, Dict[str, Any]] = {
    "date": {
        "fields": ["transaction_date"],
        "explanation": "No transaction dates: time filtering, reports, and trends are unavailable.",
    },
    "amount": {
        "fields": ["amount"],
        "explanation": "No monetary amount: no totals, breakdowns, or comparisons can be computed.",
    },
    "direction": {
        "fields": ["type"],
        "explanation": "No income/expense/transfer direction: cash-flow analysis is unavailable.",
    },
    "category": {
        "fields": ["category"],
        "explanation": "No category labels: per-category breakdowns are unavailable.",
    },
    "signed_amount": {
        "fields": ["signed_amount"],
        "explanation": "No explicit signed amount: figures relying on per-transaction sign (income vs expense split) are derived, not measured.",
    },
    "currency": {
        "fields": ["currency"],
        "explanation": "Currency is not configured: amounts cannot be interpreted across different datasets.",
    },
    "source_account": {
        "fields": ["source_account"],
        "explanation": "No source account: per-account analysis is unavailable.",
    },
    "destination_account": {
        "fields": ["destination_account"],
        "explanation": "No destination account: transfer routing cannot be traced.",
    },
    "transaction_id": {
        "fields": ["transaction_id"],
        "explanation": "No stable source ID: re-ingestion deduplication falls back to content hashing; duplicate rows are not tracked individually.",
    },
}

TOOL_CAPABILITIES: Dict[str, Dict[str, List[str]]] = {
    "get_all_transactions": {
        "required": ["date", "amount"],
        "optional": ["direction", "category", "currency"],
    },
    "query_transactions": {
        "required": ["date", "amount"],
        "optional": ["direction", "category", "currency", "source_account"],
    },
    "get_spending_by_category": {
        "required": ["date", "amount", "direction", "category"],
        "optional": ["currency", "source_account"],
    },
    "get_financial_summary": {
        "required": ["date", "amount", "direction"],
        "optional": ["category", "signed_amount", "currency"],
    },
}

PROMPT_CAPABILITIES: Dict[str, Dict[str, List[str]]] = {
    "monthly_report": {
        "required": ["date", "amount", "direction"],
        "optional": ["category", "currency"],
    },
    "spending_analysis": {
        "required": ["date", "amount", "direction", "category"],
        "optional": ["currency", "source_account"],
    },
    "cashflow_check": {
        "required": ["date", "amount", "direction"],
        "optional": ["category", "signed_amount", "currency"],
    },
}


def evaluate_capabilities(
    mapping: Dict[str, str],
    *,
    ambiguous: Optional[Dict[str, List[str]]] = None,
    currency_configured: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Evaluate every capability against *mapping*.

    ``currency`` is evaluated from *currency_configured* (a dataset
    setting), not from the mapping — a physical CSV column is not required.
    """
    results: Dict[str, Dict[str, Any]] = {}
    for name, spec in CAPABILITIES.items():
        if name == "currency":
            status = "supported" if currency_configured else "unsupported"
            results[name] = {
                "status": status,
                "explanation": (
                    "Currency configured."
                    if currency_configured
                    else spec["explanation"]
                ),
            }
            continue
        missing = [
            f for f in spec["fields"]
            if _field_quality(mapping, f) == "missing"
            or (ambiguous and f in ambiguous and f not in mapping)
        ]
        status = "unsupported" if missing else "supported"
        results[name] = {
            "status": status,
            "missing_fields": missing,
            "explanation": spec["explanation"] if missing else "",
        }
    return results


def operation_status(
    capabilities: Dict[str, Dict[str, Any]],
    op_name: str,
    registry: Dict[str, Dict[str, List[str]]],
) -> Dict[str, Any]:
    """Return the status of a tool or prompt from evaluated capabilities.

    ``supported`` — all required capabilities pass.
    ``partial``   — all *core* requirements pass, but one or more optional
                    capabilities are missing; the operation runs with reduced
                    output and the gaps are listed.
    ``unsupported`` — any required capability fails.
    """
    spec = registry[op_name]
    required = spec.get("required", [])
    optional = spec.get("optional", [])

    failed_required = [c for c in required if capabilities.get(c, {}).get("status") != "supported"]
    if failed_required:
        return {
            "status": "unsupported",
            "missing_capabilities": failed_required,
            "explanation": "; ".join(
                capabilities[c]["explanation"] for c in failed_required
            ),
        }

    missing_optional = [c for c in optional if capabilities.get(c, {}).get("status") != "supported"]
    if missing_optional:
        return {
            "status": "partial",
            "missing_capabilities": missing_optional,
            "explanation": "Operation runs but with reduced output. " + "; ".join(
                capabilities[c]["explanation"] for c in missing_optional
            ),
        }

    return {"status": "supported", "missing_capabilities": []}


def build_capability_profile(
    mapping: Dict[str, str],
    *,
    ambiguous: Optional[Dict[str, List[str]]] = None,
    currency_configured: bool = False,
) -> Dict[str, Any]:
    """Build the full persisted profile for a dataset record."""
    caps = evaluate_capabilities(
        mapping, ambiguous=ambiguous, currency_configured=currency_configured
    )
    tools = {
        name: operation_status(caps, name, TOOL_CAPABILITIES)
        for name in TOOL_CAPABILITIES
    }
    prompts = {
        name: operation_status(caps, name, PROMPT_CAPABILITIES)
        for name in PROMPT_CAPABILITIES
    }
    available = sorted(
        cap for cap, r in caps.items() if r["status"] == "supported"
    )
    missing = sorted(
        cap for cap, r in caps.items() if r["status"] != "supported"
    )
    return {
        "available_capabilities": available,
        "missing_capabilities": missing,
        "capabilities": caps,
        "tools": tools,
        "prompts": prompts,
    }
