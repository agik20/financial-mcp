"""MCP tools for querying raw financial transactions."""

import json
from typing import Any, Dict, Optional, Tuple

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
    monetary_error,
)


_GLOBAL_ALIAS = "financial-transactions-active"


def _resolve_alias(dataset_id: Optional[str]) -> str:
    """Return the ES alias to query for *dataset_id* (or global when None)."""
    return dataset_alias(dataset_id) if dataset_id else _GLOBAL_ALIAS


def _parse_es_total(hits_total: Any) -> Tuple[int, str]:
    """Normalise an Elasticsearch ``hits.total`` value.

    Handles the ES 8.x dict shape ``{"value": N, "relation": "eq"}``
    and the legacy scalar shape where ``hits.total`` is a plain integer
    (exact count, implied ``"eq"``).

    Returns:
        A ``(total_value, relation)`` tuple.
    """
    if isinstance(hits_total, dict):
        value = int(hits_total.get("value", 0))
        relation = hits_total.get("relation", "eq")
        if relation not in ("eq", "gte"):
            relation = "gte"
        return value, relation
    return int(hits_total or 0), "eq"


def _compute_has_more(
    total_value: int,
    returned: int,
    relation: str,
) -> Optional[bool]:
    """Return the ``has_more`` value for a raw-record response.

    Truth table (F-001 spec):
    - eq + total > returned  -> True
    - eq + total <= returned -> False
    - gte + total > returned -> True
    - gte + total <= returned-> None  (completeness unknown)
    """
    if relation == "eq":
        return total_value > returned
    if total_value > returned:
        return True
    return None


def register_transaction_tools(mcp: FastMCP) -> None:
    """Register transaction-related tools on *mcp*.

    Args:
        mcp: The FastMCP server instance to attach tools to.
    """

    @mcp.tool()
    async def get_all_transactions(dataset_id: str = "") -> str:
        """Get the most recent 50 financial transactions from a dataset.

        Args:
            dataset_id: The dataset to query.  When empty the global
                alias is used (single-dataset deployments).  Multi-dataset
                deployments must always pass an explicit dataset_id.

        Returns:
            A JSON string containing the total record count, the number
            of records returned, and the list of transaction objects.
        """
        guard = check_tool_capability(dataset_id, "get_all_transactions")
        if guard is not None and guard.get("status") == "unsupported":
            return guard_response(guard, dataset_id) or ""
        partial_guard = guard  # non-None and partial → merge into response
        alias = _resolve_alias(dataset_id or None)
        query: Dict[str, Any] = {
            "size": 50,
            "sort": [{"transaction_date": {"order": "desc"}}],
            "query": {"match_all": {}},
            "track_total_hits": True,
        }
        try:
            data = await query_elasticsearch(query, alias=alias)
        except ElasticsearchQueryError as e:
            return json.dumps(es_error_payload(e.reason), indent=2)

        hits = data["hits"]["hits"]
        records = [h["_source"] for h in hits]
        total_records, _ = _parse_es_total(data["hits"]["total"])
        resp: Dict[str, Any] = {
            "dataset_id": dataset_id or None,
            "total_records": total_records,
            "returned": len(records),
            "data": records,
        }
        if partial_guard is not None:
            resp["capability_warnings"] = {
                "status": "partial",
                "missing_capabilities": partial_guard.get("missing_capabilities", []),
                "message": partial_guard.get("message", ""),
            }
        return json.dumps(resp, indent=2, ensure_ascii=False)

    @mcp.tool()
    async def query_transactions(params: QueryTransactionParams) -> str:
        """Query financial transactions with filters and optional aggregation.

        Filters use the canonical transaction schema:

        * ``dataset_id`` (params.dataset_id) — scope to a specific dataset's alias.
        * Date range on ``transaction_date``.
        * Type filter (``Income`` / ``Expense`` / ``Transfer``).
        * Category filter.
        * Source account filter (``source_account``; the legacy
          ``source_name`` parameter still works and is folded into
          ``source_account`` by the model).

        When ``params.aggregation`` is set, the response contains
        time-series buckets keyed on ``transaction_date`` with the correct
        signed-amount semantics:

        * ``total_expense``  -- sum of *amount* for expense documents
        * ``total_income``   -- sum of *signed_amount* for income documents
        * ``net``            -- ``total_income - total_expense``
        * Transfer transactions are **excluded** from the net figure.

        Args:
            params: Filter / aggregation parameters (see
                :class:`QueryTransactionParams`).

        Returns:
            A JSON string.  When ``params.aggregation`` is set the result
            contains time-series buckets; otherwise it contains raw records.
        """
        guard = check_tool_capability(params.dataset_id or "", "query_transactions")
        if guard is not None and guard.get("status") == "unsupported":
            return guard_response(guard, params.dataset_id or "") or ""
        partial_guard = guard  # non-None and partial → merge into response
        alias = _resolve_alias(params.dataset_id)
        must_clauses: list[Dict[str, Any]] = []

        if params.start_date or params.end_date:
            date_range: Dict[str, str] = {}
            if params.start_date:
                date_range["gte"] = params.start_date
            if params.end_date:
                date_range["lte"] = params.end_date
            must_clauses.append(
                {"range": {"transaction_date": date_range}}
            )

        if params.type:
            must_clauses.append({"term": {"type": params.type}})

        if params.category:
            must_clauses.append({"term": {"category": params.category}})

        if params.effective_source_account:
            must_clauses.append(
                {"term": {"source_account": params.effective_source_account}},
            )

        es_query: Dict[str, Any] = {
            "query": (
                {"bool": {"must": must_clauses}}
                if must_clauses
                else {"match_all": {}}
            ),
            "size": 0 if params.aggregation else params.limit,
            "sort": (
                []
                if params.aggregation
                else [{"transaction_date": {"order": "desc"}}]
            ),
        }

        if params.aggregation:
            interval_map: Dict[str, str] = {
                "daily": "1d",
                "weekly": "1w",
                "monthly": "1M",
            }
            calendar_interval = interval_map[params.aggregation]
            es_query["aggs"] = {
                "time_series": {
                    "date_histogram": {
                        "field": "transaction_date",
                        "calendar_interval": calendar_interval,
                        "min_doc_count": 1,
                    },
                    "aggs": {
                        "total_expense": {
                            "filter": {"term": {"type": "Expense"}},
                            "aggs": {
                                "sum": {"sum": {"field": "amount"}}
                            },
                        },
                        "total_income": {
                            "filter": {"term": {"type": "Income"}},
                            "aggs": {
                                "sum": {"sum": {"field": "signed_amount"}}
                            },
                        },
                        "tx_count": {
                            "value_count": {"field": "signed_amount"}
                        },
                    },
                }
            }

            try:
                data = await query_elasticsearch(es_query, alias=alias)
            except ElasticsearchQueryError as e:
                return json.dumps(es_error_payload(e.reason), indent=2)

            try:
                buckets = (
                    data.get("aggregations", {})
                    .get("time_series", {})
                    .get("buckets", [])
                )
                result: list[Dict[str, Any]] = []
                for b in buckets:
                    te = coerce_monetary(
                        b["total_expense"]["sum"]["value"], "total_expense"
                    )
                    ti = coerce_monetary(
                        b["total_income"]["sum"]["value"], "total_income"
                    )
                    tx_count = coerce_count(b["tx_count"]["value"], "tx_count")
                    result.append(
                        {
                            "period": b["key_as_string"],
                            "total_expense": te,
                            "total_income": ti,
                            "net": ti - te,
                            "tx_count": tx_count,
                        }
                    )

                agg_resp: Dict[str, Any] = {
                    "dataset_id": params.dataset_id,
                    "aggregation": params.aggregation,
                    "total_periods": len(result),
                    "data": result,
                }
                if partial_guard is not None:
                    agg_resp["capability_warnings"] = {
                        "status": "partial",
                        "missing_capabilities": partial_guard.get("missing_capabilities", []),
                        "message": partial_guard.get("message", ""),
                    }
                return json.dumps(agg_resp, indent=2, ensure_ascii=False)
            except MonetaryCoercionError as e:
                return json.dumps(
                    monetary_error(e.field), indent=2, ensure_ascii=False
                )

        es_query["track_total_hits"] = True
        try:
            data = await query_elasticsearch(es_query, alias=alias)
        except ElasticsearchQueryError as e:
            return json.dumps(es_error_payload(e.reason), indent=2)

        hits = data["hits"]["hits"]
        records = [h["_source"] for h in hits]
        total_matched, total_relation = _parse_es_total(data["hits"]["total"])
        has_more = _compute_has_more(total_matched, len(records), total_relation)
        list_resp: Dict[str, Any] = {
            "dataset_id": params.dataset_id,
            "total_matched": total_matched,
            "returned": len(records),
            "has_more": has_more,
            "total_relation": total_relation,
            "data": records,
        }
        if partial_guard is not None:
            list_resp["capability_warnings"] = {
                "status": "partial",
                "missing_capabilities": partial_guard.get("missing_capabilities", []),
                "message": partial_guard.get("message", ""),
            }
        return json.dumps(list_resp, indent=2, ensure_ascii=False)
