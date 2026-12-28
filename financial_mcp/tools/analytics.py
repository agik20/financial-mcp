"""MCP tools for financial analytics (category breakdown, summary).

All monetary calculations use the canonical transaction schema:

* **Expense** magnitudes come from :data:`amount` (non-negative integer)
  for expense documents.
* **Income** totals use :data:`signed_amount` (positive or zero for income
  documents).
* **Transfer transactions are excluded entirely** from consolidated income,
  expense, and net cash flow.
* **Net cash flow** = total_income − total_expense (Transfers excluded).
* No account balances are returned.
* **Category percentages** use :class:`decimal.Decimal` with
  ``ROUND_HALF_EVEN``, rounded to one decimal place.

Every analytics tool requires an explicit, valid ``dataset_id`` scoping
the query to a dataset-specific ES alias (Phase 6.1.1).  Empty,
malformed, unknown, or ineligible dataset IDs are rejected before any
Elasticsearch call; the global ``financial-transactions-active`` alias
is never used as an implicit fallback.
"""

import json
from decimal import Decimal, ROUND_HALF_EVEN
from typing import Any, Dict, Optional

from mcp.server.fastmcp import FastMCP

from financial_mcp.es_client import (
    ElasticsearchQueryError,
    es_error_payload,
    query_elasticsearch,
    dataset_alias,
)
from financial_mcp.models import QueryTransactionParams
from financial_mcp.tools.capability_guard import (
    check_tool_capability,
    dataset_error_result,
    DatasetRequirementError,
    guard_response,
    require_dataset,
)
from financial_mcp.datasets.repository import CorruptDatasetRowError
from financial_mcp.tools.money import (
    MonetaryCoercionError,
    coerce_count,
    coerce_monetary,
    half_even_div,
    monetary_error,
)
from financial_mcp.tools.query_helpers import (
    date_range_clause,
    exact_case_insensitive_term,
)


def _monetary_tool_error(field: str) -> str:
    return json.dumps(monetary_error(field), indent=2, ensure_ascii=False)


def _resolve_alias(dataset_id: Optional[str]) -> str:
    """Return the ES alias to query for *dataset_id*.

    Phase 6.1.1: there is no global-alias fallback.
    """
    if not dataset_id:
        raise ValueError("dataset_id is required (no global alias fallback)")
    return dataset_alias(dataset_id)


def register_analytics_tools(mcp: FastMCP) -> None:
    """Register analytics-related tools on *mcp*."""

    @mcp.tool()
    async def get_spending_by_category(params: QueryTransactionParams) -> Any:
        """Get total spending grouped by category for a dataset.

        The transaction type defaults to ``"Expense"`` when not supplied.

        Args:
            params: Filter parameters.  ``dataset_id`` scopes to a specific
                dataset's alias.  ``type`` defaults to ``"Expense"`` when
                not specified; ``start_date`` / ``end_date`` filter on
                ``transaction_date``.

        Returns:
            A JSON string with the grand total, per-category breakdown
            (total, percentage, transaction count, average), and the
            type filter that was applied.
        """
        try:
            require_dataset(params.dataset_id, "get_spending_by_category")
            guard = check_tool_capability(params.dataset_id or "", "get_spending_by_category")
        except (DatasetRequirementError, CorruptDatasetRowError) as exc:
            return dataset_error_result(exc)
        if guard is not None and guard.get("status") == "unsupported":
            return guard_response(guard, params.dataset_id or "") or ""
        partial_guard = guard  # non-None and partial → merge into response
        alias = _resolve_alias(params.dataset_id)
        tx_type = params.type or "Expense"
        must_clauses: list[Dict[str, Any]] = [
            {"term": {"type": tx_type}}
        ]

        if params.start_date or params.end_date:
            date_clause = date_range_clause(params.start_date, params.end_date)
            if date_clause is not None:
                must_clauses.append(date_clause)

        if params.category:
            must_clauses.append(
                exact_case_insensitive_term("category", params.category)
            )

        if params.effective_source_account:
            must_clauses.append(
                exact_case_insensitive_term(
                    "source_account", params.effective_source_account,
                )
            )

        es_query: Dict[str, Any] = {
            "size": 0,
            "query": {"bool": {"must": must_clauses}},
            "aggs": {
                "by_category": {
                    "terms": {
                        "field": "category",
                        "size": 20,
                        "order": [
                            {"total": "desc"},
                            {"_key": "asc"},
                        ],
                    },
                    "aggs": {
                        "total": {"sum": {"field": "amount"}},
                        "tx_count": {"value_count": {"field": "amount"}},
                    },
                },
                "grand_total": {"sum": {"field": "amount"}},
            },
        }

        try:
            data = await query_elasticsearch(es_query, alias=alias)
        except ElasticsearchQueryError as e:
            return json.dumps(es_error_payload(e.reason), indent=2)

        try:
            grand_total = coerce_monetary(
                data["aggregations"]["grand_total"]["value"], "grand_total"
            )
            category_aggregation = data["aggregations"]["by_category"]
            buckets = category_aggregation["buckets"]
            omitted_category_documents = coerce_count(
                category_aggregation.get("sum_other_doc_count", 0),
                "omitted_category_documents",
            )

            result: list[Dict[str, Any]] = []
            for b in buckets:
                total = coerce_monetary(b["total"]["value"], "categories.total")
                tx_count = coerce_count(
                    b["tx_count"]["value"], "categories.tx_count"
                )
                avg_per_tx = (
                    half_even_div(total, tx_count) if tx_count > 0 else 0
                )
                result.append(
                    {
                        "category": b["key"],
                        "total": total,
                        "percentage": (
                            float(
                                (Decimal(str(total)) * 100 / Decimal(str(grand_total)))
                                .quantize(Decimal("0.1"), rounding=ROUND_HALF_EVEN)
                            )
                            if grand_total
                            else 0
                        ),
                        "tx_count": tx_count,
                        "avg_per_tx": avg_per_tx,
                    }
                )

            result.sort(key=lambda x: x["total"], reverse=True)

            resp: Dict[str, Any] = {
                "dataset_id": params.dataset_id,
                "type": tx_type,
                "grand_total": grand_total,
                "categories": result,
                "categories_truncated": omitted_category_documents > 0,
                "omitted_category_documents": omitted_category_documents,
            }
            if partial_guard is not None:
                resp["capability_warnings"] = {
                    "status": "partial",
                    "missing_capabilities": partial_guard.get("missing_capabilities", []),
                    "message": partial_guard.get("message", ""),
                }
            return json.dumps(resp, indent=2, ensure_ascii=False)
        except MonetaryCoercionError as e:
            return json.dumps(
                monetary_error(e.field), indent=2, ensure_ascii=False
            )

    @mcp.tool()
    async def get_financial_summary(dataset_id: str = "") -> Any:
        """Get an overall financial summary for a dataset.

        Consolidated cash-flow figures **exclude Transfer transactions
        entirely** (invariant: Transfer must never contribute to income,
        expense, or net cashflow).

        ``total_income`` source selection (F-056, coverage-aware):
        - When the Income population has full ``signed_amount`` coverage
          (``signed_count == income_doc_count``, vacuously true when
          there are no Income rows), the ``signed_amount`` sum is used.
          A zero total with complete coverage is a real zero, not
          missing data.
        - When coverage is incomplete (``signed_count < income_doc_count``),
          the ``amount`` total for the ENTIRE Income population is used;
          a partial signed sum is never mixed with amount.  The response
          discloses this via ``income_source = "amount (partial
          signed_amount coverage)"``.

        ``total_expense`` uses ``amount`` (always complete when
        amounts_parseable).  ``net_cash_flow = total_income -
        total_expense``.

        ``top_expense_categories`` (F-057): a ranking of **Expense-only**
        category totals.  ``top_categories`` is a backward-compatible
        alias carrying the same data.

        Args:
            dataset_id: The dataset to summarise.  Empty string is
                rejected (cross-dataset mixing guard).

        Returns:
            A JSON string with total income, total expense, net cash flow,
            ``income_source``, ``top_expense_categories`` (Expense-only
            ranking), the ``top_categories`` alias, and total document
            count.  When the capability guard reports a partial status,
            a ``capability_warnings`` block is included.
        """
        # P-007 (extended in Phase 6.1.1): require an explicit, valid,
        # registry-verified dataset so the tool can never query the
        # global alias or another dataset.
        try:
            require_dataset(dataset_id, "get_financial_summary")
            guard = check_tool_capability(dataset_id, "get_financial_summary")
        except (DatasetRequirementError, CorruptDatasetRowError) as exc:
            return dataset_error_result(exc)
        if guard is not None and guard.get("status") == "unsupported":
            return guard_response(guard, dataset_id) or ""
        partial_guard = guard  # non-None and partial → merge into response
        alias = _resolve_alias(dataset_id)
        es_query: Dict[str, Any] = {
            "size": 0,
            "query": {"match_all": {}},
            "track_total_hits": True,
            "aggs": {
                "total_income": {
                    "filter": {"term": {"type": "Income"}},
                    "aggs": {
                        # F-056: coverage-aware income source.
                        # signed_count vs doc_count decides which total is
                        # complete for the dataset's Income population:
                        #   signed_count == doc_count -> signed_amount sum
                        #       is complete (a zero here is a real zero,
                        #       not missing data)
                        #   signed_count <  doc_count -> fall back to
                        #       amount for the ENTIRE population; never
                        #       mix a partial signed sum with amount.
                        "sum": {"sum": {"field": "signed_amount"}},
                        "amount_sum": {"sum": {"field": "amount"}},
                        "signed_count": {
                            "value_count": {"field": "signed_amount"}
                        },
                    },
                },
                "income_doc_count": {
                    "filter": {"term": {"type": "Income"}},
                },
                "total_expense": {
                    "filter": {"term": {"type": "Expense"}},
                    "aggs": {"sum": {"sum": {"field": "amount"}}},
                },
                # F-057: top spending categories rank Expense documents
                # only.  The legacy must_not(Transfer) filter mixed
                # Income and Expense amounts into one ranking, so a large
                # Income category would outrank real spending.
                "top_expense_categories": {
                    "filter": {"term": {"type": "Expense"}},
                    "aggs": {
                        "terms": {
                            "terms": {
                                "field": "category",
                                "size": 10,
                                "order": [
                                    {"total": "desc"},
                                    {"_key": "asc"},
                                ],
                            },
                            "aggs": {
                                "total": {"sum": {"field": "amount"}}
                            },
                        }
                    },
                },
            },
        }

        try:
            data = await query_elasticsearch(es_query, alias=alias)
        except ElasticsearchQueryError as e:
            return json.dumps(es_error_payload(e.reason), indent=2)

        try:
            aggs = data["aggregations"]
            income_agg = aggs["total_income"]
            income_doc_count = coerce_count(
                aggs["income_doc_count"]["doc_count"], "income_doc_count"
            )
            # F-056: a coverage check, not a None-check.  ES returns 0 (not
            # None) for sum(signed_amount) when no document in the
            # dataset has the field, and a partial sum when only some
            # Income rows do — both would previously masquerade as a
            # complete total.  The only complete source is
            # signed_count == income_doc_count (vacuously true at 0/0).
            income_signed_count = coerce_count(
                income_agg["signed_count"]["value"], "income_signed_count"
            )
            if income_doc_count > 0 and income_signed_count < income_doc_count:
                total_income = coerce_monetary(
                    income_agg["amount_sum"]["value"], "total_income"
                )
                income_source = "amount (partial signed_amount coverage)"
            else:
                total_income = coerce_monetary(
                    income_agg["sum"]["value"], "total_income"
                )
                income_source = "signed_amount"
            total_expense = coerce_monetary(
                aggs["total_expense"]["sum"]["value"], "total_expense"
            )
            net_cash_flow = total_income - total_expense

            # F-057: Expense-only ranking; top_categories kept as a
            # backward-compatible alias of the same data.
            exp_terms = aggs["top_expense_categories"]["terms"]
            top_categories = []
            for b in exp_terms["buckets"]:
                cat_total = coerce_monetary(
                    b["total"]["value"], "top_categories.total"
                )
                top_categories.append(
                    {"category": b["key"], "total": cat_total, "type": "Expense"}
                )
            top_categories.sort(key=lambda c: (-c["total"], c["category"]))

            total_documents = data["hits"]["total"]["value"]

            resp: Dict[str, Any] = {
                "dataset_id": dataset_id or None,
                "total_income": total_income,
                "total_expense": total_expense,
                "net_cash_flow": net_cash_flow,
                # "signed_amount" or "amount (partial signed_amount
                # coverage)" — the latter is disclosure, not error: the
                # amount total for the whole Income population is used
                # and is complete.  Zero income is never reported as
                # missing.
                "income_source": income_source,
                "top_expense_categories": top_categories,
                "top_categories": top_categories,
                "total_documents": total_documents,
            }
            if partial_guard is not None:
                resp["capability_warnings"] = {
                    "status": "partial",
                    "missing_capabilities": partial_guard.get("missing_capabilities", []),
                    "message": partial_guard.get("message", ""),
                }
            return json.dumps(resp, indent=2, ensure_ascii=False)
        except MonetaryCoercionError as e:
            return json.dumps(
                monetary_error(e.field), indent=2, ensure_ascii=False
            )
