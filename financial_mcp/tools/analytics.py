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

Every analytics tool accepts an optional ``dataset_id`` to scope the query
to a dataset-specific ES alias.  When ``dataset_id`` is empty or ``None``
the global ``financial-transactions-active`` alias is used (single-dataset
deployments).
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
from financial_mcp.tools.capability_guard import check_tool_capability, guard_response
from financial_mcp.tools.money import (
    MonetaryCoercionError,
    coerce_count,
    coerce_monetary,
    half_even_div,
    monetary_error,
)


def _monetary_tool_error(field: str) -> str:
    return json.dumps(monetary_error(field), indent=2, ensure_ascii=False)


def _resolve_alias(dataset_id: Optional[str]) -> str:
    return dataset_alias(dataset_id) if dataset_id else "financial-transactions-active"


def register_analytics_tools(mcp: FastMCP) -> None:
    """Register analytics-related tools on *mcp*."""

    @mcp.tool()
    async def get_spending_by_category(params: QueryTransactionParams) -> str:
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
        guard = check_tool_capability(params.dataset_id or "", "get_spending_by_category")
        if guard is not None and guard.get("status") == "unsupported":
            return guard_response(guard, params.dataset_id or "") or ""
        partial_guard = guard  # non-None and partial → merge into response
        alias = _resolve_alias(params.dataset_id)
        tx_type = params.type or "Expense"
        must_clauses: list[Dict[str, Any]] = [
            {"term": {"type": tx_type}}
        ]

        if params.start_date or params.end_date:
            date_range: Dict[str, str] = {}
            if params.start_date:
                date_range["gte"] = params.start_date
            if params.end_date:
                date_range["lte"] = params.end_date
            must_clauses.append(
                {"range": {"transaction_date": date_range}}
            )

        if params.category:
            must_clauses.append({"term": {"category": params.category}})

        if params.effective_source_account:
            must_clauses.append(
                {"term": {"source_account": params.effective_source_account}}
            )

        es_query: Dict[str, Any] = {
            "size": 0,
            "query": {"bool": {"must": must_clauses}},
            "aggs": {
                "by_category": {
                    "terms": {"field": "category", "size": 20},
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
            buckets = data["aggregations"]["by_category"]["buckets"]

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
                                (Decimal(total) * 100 / Decimal(grand_total))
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
    async def get_financial_summary(dataset_id: str = "") -> str:
        """Get an overall financial summary for a dataset.

        Consolidated cash-flow figures **exclude Transfer transactions
        entirely**.  ``total_income`` uses ``signed_amount`` when the
        dataset's capability profile includes it; otherwise it falls back
        to ``amount`` and the response includes ``"income_source"`` to
        make the fallback visible.

        Args:
            dataset_id: The dataset to summarise.  Empty string uses the
                global alias.

        Returns:
            A JSON string with total income, total expense, net cash flow,
            the income source field used, top categories, and total
            document count.
        """
        # P-007: explicitly reject empty dataset_id so the tool cannot
        # silently query the global alias and mix data across datasets.
        if not dataset_id:
            return json.dumps(
                {
                    "error": "dataset_id_required",
                    "message": "dataset_id must be a non-empty string to prevent "
                               "cross-dataset data mixing via the global alias.",
                },
                indent=2,
                ensure_ascii=False,
            )
        guard = check_tool_capability(dataset_id, "get_financial_summary")
        if guard is not None and guard.get("status") == "unsupported":
            return guard_response(guard, dataset_id) or ""
        partial_guard = guard  # non-None and partial → merge into response
        alias = _resolve_alias(dataset_id or None)
        es_query: Dict[str, Any] = {
            "size": 0,
            "query": {"match_all": {}},
            "track_total_hits": True,
            "aggs": {
                "total_income": {
                    "filter": {"term": {"type": "Income"}},
                    "aggs": {
                        "sum": {"sum": {"field": "signed_amount"}},
                        "amount_sum": {"sum": {"field": "amount"}},
                    },
                },
                "total_expense": {
                    "filter": {"term": {"type": "Expense"}},
                    "aggs": {"sum": {"sum": {"field": "amount"}}},
                },
                "by_category": {
                    "filter": {
                        "bool": {
                            "must_not": [{"term": {"type": "Transfer"}}]
                        }
                    },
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
            # P-002: signed_amount value is None when the field is absent
            # from all docs in the dataset → fall back to amount sum.
            raw_income = income_agg["sum"]["value"]
            if raw_income is not None:
                total_income = coerce_monetary(raw_income, "total_income")
                income_source = "signed_amount"
            else:
                total_income = coerce_monetary(
                    income_agg["amount_sum"]["value"], "total_income"
                )
                income_source = "amount (signed_amount unavailable)"
            total_expense = coerce_monetary(
                aggs["total_expense"]["sum"]["value"], "total_expense"
            )
            net_cash_flow = total_income - total_expense

            by_cat_terms = aggs["by_category"]["terms"]
            top_categories = []
            for b in by_cat_terms["buckets"]:
                cat_total = coerce_monetary(
                    b["total"]["value"], "top_categories.total"
                )
                top_categories.append(
                    {"category": b["key"], "total": cat_total}
                )
            top_categories.sort(key=lambda c: (-c["total"], c["category"]))

            total_documents = data["hits"]["total"]["value"]

            resp: Dict[str, Any] = {
                "dataset_id": dataset_id or None,
                "total_income": total_income,
                "total_expense": total_expense,
                "net_cash_flow": net_cash_flow,
                "income_source": income_source,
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
