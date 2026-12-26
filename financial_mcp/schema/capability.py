"""Reusable capability requirement registry + profile computation.

Instead of hardcoding a per-dataset status list, each tool and prompt
declares what *capabilities* it needs.  A capability is either:

- a canonical field must be present and non-blank for a meaningful share
  of rows ("has_category"), or
- a quality condition ("amounts_parseable", "dates_parseable").

The :func:`compute_profile` function evaluates these requirements against
a :class:`~financial_mcp.schema.profiler.FileProfile` and the mapping,
producing a :class:`~financial_mcp.datasets.models.CapabilityProfile`.
"""

from dataclasses import dataclass, field as dc_field
from typing import Any, Dict, FrozenSet, List, Optional, Set

from financial_mcp.datasets.models import CapabilityProfile, CapabilityStatus
from financial_mcp.schema.mapper import REQUIRED_CANONICAL, OPTIONAL_CANONICAL

#: Source-side canonical field set the capability layer tracks.
#: Derived from :data:`financial_mcp.schema.mapper.REQUIRED_CANONICAL`
#: and :data:`financial_mcp.schema.mapper.OPTIONAL_CANONICAL` so a new
#: canonical field added to the mapper automatically appears in
#: ``CapabilityProfile.missing_fields`` without a hand-written copy.
#:
#: Phase 6.2.3.1: this was previously a 12-element literal duplicated
#: inside :func:`compute_profile`; it is now a module-level constant
#: derived from the mapper so the two cannot drift apart.
SOURCE_CANONICAL_ALL: frozenset = frozenset(
    REQUIRED_CANONICAL + OPTIONAL_CANONICAL
)


# ---------------------------------------------------------------------------
# Capability requirement declarations
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolRequirements:
    """Mandatory + optional capability requirements for one tool."""
    tool: str
    mandatory: FrozenSet[str] = frozenset()
    optional: FrozenSet[str] = frozenset()
    notes: str = ""


#: Registry of capability requirements per MCP tool.
TOOL_REQUIREMENTS: Dict[str, ToolRequirements] = {
    "get_all_transactions": ToolRequirements(
        tool="get_all_transactions",
        mandatory=frozenset({"dates_parseable", "amounts_parseable"}),
        # Optional filters (category, source_account, transaction_type) do
        # not block execution: the tool returns raw records and callers
        # can simply omit those filters when the fields are absent.
        optional=frozenset(),
        notes="Returns raw records; always executable when dates+amounts parse. "
              "Filter fields are optional extras that degrade gracefully.",
    ),
    "query_transactions": ToolRequirements(
        tool="query_transactions",
        mandatory=frozenset({"dates_parseable", "amounts_parseable"}),
        # F-055: pay_cycle was removed — no tool or prompt reads or
        # filters pay_cycle, so requiring it only produced a "partial"
        # status with zero functional effect.  signed_amount stays
        # optional: the time-series income aggregation uses it when the
        # dataset has full coverage and falls back to amount otherwise.
        optional=frozenset({
            "category", "source_account", "transaction_type",
            "signed_amount",
        }),
        notes="Aggregation (time-series) needs dates_parseable; "
              "income/expense split needs transaction_type. "
              "signed_amount optional: income uses amount fallback when "
              "coverage is incomplete.",
    ),
    "get_spending_by_category": ToolRequirements(
        tool="get_spending_by_category",
        mandatory=frozenset({"category", "amounts_parseable"}),
        optional=frozenset({"transaction_type", "source_account", "dates_parseable"}),
        notes="Category breakdown requires a category field; "
              "type filter is optional but recommended.",
    ),
    "get_financial_summary": ToolRequirements(
        tool="get_financial_summary",
        mandatory=frozenset({
            "amounts_parseable",
            "transaction_type",   # income vs expense split
        }),
        optional=frozenset({"category", "source_account", "dates_parseable", "signed_amount"}),
        notes="total_expense uses amount (always available when amounts_parseable). "
              "total_income uses signed_amount when available, falls back to "
              "amount when not. top_categories needs category (optional). "
              "Partial when signed_amount is missing: income figure is approximate.",
    ),
}

@dataclass(frozen=True)
class PromptRequirements:
    prompt: str
    tool_requirements: FrozenSet[str]  # tool names this prompt depends on
    mandatory: FrozenSet[str] = frozenset()
    notes: str = ""
    # Phase 6.2.2: branch-specific tool dependencies for prompts whose
    # execution path selects a tool subset at runtime.  When set, the
    # pre-computed prompts[entry] in the CapabilityProfile is the
    # *superset* status (union of all branches).  The live check
    # (check_prompt_capability) evaluates only the selected branch.
    explicit_month_tools: Optional[FrozenSet[str]] = None
    no_month_tools: Optional[FrozenSet[str]] = None


PROMPT_REQUIREMENTS: Dict[str, PromptRequirements] = {
    "monthly_report": PromptRequirements(
        prompt="monthly_report",
        tool_requirements=frozenset({
            "query_transactions", "get_spending_by_category", "get_financial_summary",
        }),
        mandatory=frozenset({
            "dates_parseable", "transaction_type", "category",
        }),
        notes="Monthly report needs date-scoped queries, category breakdown, "
              "and income/expense totals. signed_amount optional (income "
              "figure falls back to amount when not present). "
              "Branch-aware: explicit month uses query_transactions + "
              "get_spending_by_category; no month uses get_financial_summary + "
              "get_spending_by_category.",
        # Phase 6.2.2: branch-specific dependencies
        explicit_month_tools=frozenset({
            "query_transactions", "get_spending_by_category",
        }),
        no_month_tools=frozenset({
            "get_financial_summary", "get_spending_by_category",
        }),
    ),
    "spending_analysis": PromptRequirements(
        prompt="spending_analysis",
        tool_requirements=frozenset({
            "query_transactions", "get_spending_by_category",
        }),
        mandatory=frozenset({
            "dates_parseable", "category", "amounts_parseable",
        }),
        notes="Needs date range + category + amounts. "
              "transaction_type recommended but not strictly required for "
              "expense-only analysis.",
    ),
    "cashflow_check": PromptRequirements(
        prompt="cashflow_check",
        tool_requirements=frozenset({
            "get_financial_summary", "query_transactions",
        }),
        mandatory=frozenset({
            "amounts_parseable", "transaction_type",
        }),
        notes="Cash-flow health needs income/expense split and net cash flow. "
              "signed_amount optional (income falls back to amount when missing). "
              "Monthly trend needs dates_parseable (optional but preferred).",
    ),
}


# ---------------------------------------------------------------------------
# Capability derivation from a FileProfile + ColumnMapping
# ---------------------------------------------------------------------------

def _field_present(profile, mapping, canonical: str) -> bool:
    src = mapping.canonical_to_source.get(canonical)
    if src is None:
        return False
    for col in profile.columns:
        if col["name"] == src:
            return not col["all_values_blank"]
    return False


def _hint_is(profile, source_col: str, hint: str) -> bool:
    for col in profile.columns:
        if col["name"] == source_col:
            return col["value_type_hint"] == hint
    return False


def derive_capabilities(
    profile,
    mapping,
    allow_subunit: bool = False,
    signed_coverage: Optional[Dict[str, str]] = None,
) -> Set[str]:
    """Return the set of capability strings available for *profile*+*mapping*.

    Capability strings the registry understands:
      - the canonical field name itself (e.g. "category", "source_account")
        — means the field is mapped to a non-blank source column
      - "dates_parseable"      — transaction_date mapped and type-hint date
      - "amounts_parseable"    — amount mapped and type-hint numeric
      - "signed_amount"        — canonical post-conversion signed_amount
        coverage for Income + Expense rows (see *signed_coverage*)
      - "transaction_type"     — transaction_type mapped and non-blank

    When *allow_subunit* is False (default), "amounts_parseable" requires
    the amount column's type hint to be "numeric" or "unknown".  When the
    type hint is "decimal", the capability is NOT granted unless
    ``allow_subunit=True`` is explicitly passed — the dataset must declare
    subunit support to opt in.  This prevents a dataset with whole-unit
    amounts from being implicitly marked as supporting subunit analytics.

    *signed_coverage* (F-054): a dict of post-conversion value coverage
    per transaction type, keys ``"Income"`` / ``"Expense"`` /
    ``"Transfer"``, each one of ``"all"`` | ``"partial"`` | ``"none"``
    (see :func:`financial_mcp.schema.coverage.compute_post_conversion_coverage`).
    The "signed_amount" capability is granted only when BOTH the Income
    and Expense populations have full coverage.  Transfer coverage is
    deliberately ignored: Transfer rows must not invalidate Income/Expense
    signed-amount capability, and a populated Transfer signed_amount must
    not improve it either.  When *signed_coverage* is ``None`` (legacy
    call path with no post-conversion data), source-mapping presence is
    used as a fallback.
    """
    caps: Set[str] = set()

    # Field-presence capabilities
    for field in (
        "category", "sub_category", "source_account",
        "destination_account", "description", "parent_category",
        "pay_cycle", "transaction_id",
    ):
        if _field_present(profile, mapping, field):
            caps.add(field)

    # Dated fields
    date_src = mapping.canonical_to_source.get("transaction_date")
    if date_src:
        caps.add("dates_parseable")

    # Amount fields — gate on type hint
    amount_src = mapping.canonical_to_source.get("amount")
    if amount_src:
        has_decimal_hint = _hint_is(profile, amount_src, "decimal")
        if allow_subunit or not has_decimal_hint:
            caps.add("amounts_parseable")

    # signed_amount — canonical post-conversion coverage (F-054).  The
    # converter derives signed_amount for Income (+amount) and Expense
    # (-amount) rows even when the source has no signed-amount column, so
    # source-column presence alone is the wrong capability signal.
    if signed_coverage is not None:
        inc_ok = signed_coverage.get("Income") == "all"
        exp_ok = signed_coverage.get("Expense") == "all"
        if inc_ok and exp_ok:
            caps.add("signed_amount")
    else:
        signed_src = mapping.canonical_to_source.get("signed_amount")
        if signed_src:
            caps.add("signed_amount")

    type_src = mapping.canonical_to_source.get("transaction_type")
    if type_src:
        caps.add("transaction_type")

    return caps


def _status_for(
    available: Set[str],
    mandatory: FrozenSet[str],
    optional: FrozenSet[str],
    notes: str = "",
) -> CapabilityStatus:
    missing_mandatory = sorted(mandatory - available)
    missing_optional = sorted(optional - available)

    if missing_mandatory:
        return CapabilityStatus(
            status="unsupported",
            missing_capabilities=missing_mandatory,
            reason=f"missing mandatory capabilities: {', '.join(missing_mandatory)}",
        )
    if missing_optional:
        return CapabilityStatus(
            status="partial",
            missing_capabilities=missing_optional,
            reason=f"available with limitations: {', '.join(missing_optional)}",
        )
    return CapabilityStatus(status="supported", missing_capabilities=[])


def compute_profile(
    dataset_id: str,
    profile,
    mapping,
    *,
    allow_subunit: bool = False,
    signed_coverage: Optional[Dict[str, str]] = None,
    transaction_month_coverage: Optional[List[str]] = None,
) -> CapabilityProfile:
    """Compute and return a :class:`CapabilityProfile` for *dataset_id*.

    *signed_coverage* (F-054) carries the post-conversion
    signed_amount value coverage per transaction type.  Pass it whenever
    converted documents are available (the ingestion flow always has
    them); the legacy source-only call path may omit it.

    *transaction_month_coverage* (L3, Phase 6.2.4 Defect A) is a list of
    "YYYY-MM" strings indicating which calendar months are present in the
    transaction data.  The monthly_report prompt uses this to warn about
    months with no data.

    ``None`` and ``[]`` are **distinct** and must not be collapsed:

    - ``None`` → the producer never ran → ``coverage_computed=False``
      (state UNKNOWN); the persisted list is ``[]``.
    - ``[]``   → the producer ran and found no valid transaction months →
      ``coverage_computed=True`` (state CONFIRMED_EMPTY).
    - ``["2025-01", ...]`` → producer ran → ``coverage_computed=True``
      (state KNOWN).
    """
    available = derive_capabilities(
        profile, mapping,
        allow_subunit=allow_subunit,
        signed_coverage=signed_coverage,
    )

    available_fields: List[str] = sorted(
        f for f in SOURCE_CANONICAL_ALL
        if f in available or _field_present(profile, mapping, f)
    )
    missing_fields = [f for f in sorted(SOURCE_CANONICAL_ALL) if f not in available_fields]

    tools: Dict[str, CapabilityStatus] = {}
    for name, tool_req in TOOL_REQUIREMENTS.items():
        tools[name] = _status_for(available, tool_req.mandatory, tool_req.optional, tool_req.notes)

    prompts: Dict[str, CapabilityStatus] = {}
    for name, pret in PROMPT_REQUIREMENTS.items():
        # A prompt is "supported" only if every tool it depends on is
        # "supported".  If any tool is "unsupported" the prompt is
        # "unsupported"; if any is "partial" (and none are "unsupported")
        # the prompt is "partial".
        tool_statuses = [
            tools.get(t, CapabilityStatus(status="unsupported", reason="not evaluated")).status
            for t in pret.tool_requirements
        ]
        if "unsupported" in tool_statuses:
            tool_gaps = [
                t for t in pret.tool_requirements
                if tools.get(t, CapabilityStatus(status="unsupported")).status == "unsupported"
            ]
            prompts[name] = CapabilityStatus(
                status="unsupported",
                missing_capabilities=sorted(set(
                    c for t in pret.tool_requirements
                    if t in tools and tools[t].status == "unsupported"
                    for c in tools[t].missing_capabilities
                )),
                reason=f"tools unavailable: {', '.join(tool_gaps)}",
            )
        elif "partial" in tool_statuses:
            # The prompt can still produce meaningful output, but at least
            # one dependent tool will report limitations in its response.
            partial_tools = [
                t for t in pret.tool_requirements
                if tools.get(t, CapabilityStatus(status="unsupported")).status == "partial"
            ]
            prompts[name] = CapabilityStatus(
                status="partial",
                missing_capabilities=sorted(set(
                    c for t in partial_tools
                    for c in tools[t].missing_capabilities
                )),
                reason=f"dependent tools partial: {', '.join(partial_tools)}",
            )
        else:
            # All tools fully supported — still apply the prompt's own
            # mandatory capability requirements as a final check.
            prompts[name] = _status_for(
                available, pret.mandatory, frozenset(), pret.notes
            )

    import datetime
    computed_at = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ")

    # Phase 6.2.4 (Defect A): ``None`` (producer never ran → UNKNOWN) and
    # ``[]`` (producer ran, no valid months → CONFIRMED_EMPTY) must NOT be
    # collapsed into the same persisted state.  ``coverage_computed`` is the
    # discriminator; the list itself is normalised to a sorted list of
    # distinct month strings either way.
    coverage_computed = transaction_month_coverage is not None
    coverage_months = (
        sorted(set(transaction_month_coverage))
        if transaction_month_coverage
        else []
    )

    return CapabilityProfile(
        dataset_id=dataset_id,
        available_fields=available_fields,
        missing_fields=missing_fields,
        tools=tools,
        prompts=prompts,
        transaction_month_coverage=coverage_months,
        coverage_computed=coverage_computed,
        computed_at=computed_at,
    )
