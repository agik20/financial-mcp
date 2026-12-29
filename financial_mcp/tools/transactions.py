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
from financial_mcp.tools.capability_guard import (
    check_tool_capability,
    dataset_error_result,
    DatasetRequirementError,
    guard_response,
    require_dataset,
    structured_error_result,
)
from financial_mcp.datasets.repository import CorruptDatasetRowError
from financial_mcp.tools.money import (
    MonetaryCoercionError,
    coerce_count,
    coerce_monetary,
    monetary_error,
)
from financial_mcp.tools.query_helpers import (
    date_range_clause,
    exact_case_insensitive_term,
)


def _resolve_alias(dataset_id: Optional[str]) -> str:
    """Return the ES alias to query for *dataset_id*.

    Phase 6.1.1: there is no global-alias fallback.  *dataset_id* must
    already have passed :func:`require_dataset`; an invalid value raises
    instead of silently routing to another alias.
    """
    if not dataset_id:
        raise ValueError("dataset_id is required (no global alias fallback)")
    return dataset_alias(dataset_id)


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
    offset: int = 0,
) -> Optional[bool]:
    """Return the ``has_more`` value for a raw-record response.

    Truth table (F-001 spec):
    - eq + total > returned  -> True
    - eq + total <= returned -> False
    - gte + total > returned -> True
    - gte + total <= returned-> None  (completeness unknown)
    """
    if relation == "eq":
        return total_value > offset + returned
    if total_value > offset + returned:
        return True
    return None


def register_transaction_tools(mcp: FastMCP) -> None:
    """Register transaction-related tools on *mcp*.

    Args:
        mcp: The FastMCP server instance to attach tools to.
    """

    @mcp.tool()
    async def get_all_transactions(
        dataset_id: str = "", offset: Optional[int] = None,
    ) -> Any:
        """Get the most recent 50 financial transactions from a dataset.

        Results are ordered by date descending then transaction ID ascending.
        Passing ``offset`` opts into paginated response metadata while omitting
        it preserves the legacy response shape. Pass explicit ``offset=0`` for
        the first page, then use ``next_offset`` while ``has_more`` is true.

        Args:
            dataset_id: The dataset to query.  An explicit, valid
                dataset ID is required (Phase 6.1.1); empty or unknown
                values are rejected and no global alias is used.  Use
                list_datasets to discover available dataset IDs.
            offset: Optional zero-based page offset. Omit it to preserve the
                legacy response shape; pass ``0`` to opt into pagination
                metadata for the first page.

        Returns:
            A JSON string containing the total record count, the number
            of records returned, and the list of transaction objects. When
            ``offset`` is provided it also contains pagination metadata.
        """
        pagination_requested = offset is not None
        effective_offset = offset if offset is not None else 0
        if effective_offset < 0 or effective_offset > 9950:
            return structured_error_result({
                "error": "invalid_offset",
                "message": "offset must be between 0 and 9950 for 50-row pages.",
            })
        try:
            require_dataset(dataset_id, "get_all_transactions")
            guard = check_tool_capability(dataset_id, "get_all_transactions")
        except (DatasetRequirementError, CorruptDatasetRowError) as exc:
            return dataset_error_result(exc)
        if guard is not None and guard.get("status") == "unsupported":
            return guard_response(guard, dataset_id) or ""
        partial_guard = guard  # non-None and partial → merge into response
        alias = _resolve_alias(dataset_id)
        query: Dict[str, Any] = {
            "from": effective_offset,
            "size": 50,
            "sort": [
                {"transaction_date": {"order": "desc"}},
                {"transaction_id": {"order": "asc"}},
            ],
            "query": {"match_all": {}},
            "track_total_hits": True,
        }
        try:
            data = await query_elasticsearch(query, alias=alias)
        except ElasticsearchQueryError as e:
            return json.dumps(es_error_payload(e.reason), indent=2)

        hits = data["hits"]["hits"]
        records = [h["_source"] for h in hits]
        total_records, relation = _parse_es_total(data["hits"]["total"])
        has_more = _compute_has_more(
            total_records, len(records), relation, effective_offset,
        )
        resp: Dict[str, Any] = {
            "dataset_id": dataset_id or None,
            "total_records": total_records,
            "returned": len(records),
            "data": records,
        }
        if pagination_requested:
            resp.update({
                "offset": effective_offset,
                "has_more": has_more,
                "next_offset": (
                    effective_offset + len(records) if has_more else None
                ),
            })
        if partial_guard is not None:
            resp["capability_warnings"] = {
                "status": "partial",
                "missing_capabilities": partial_guard.get("missing_capabilities", []),
                "message": partial_guard.get("message", ""),
            }
        return json.dumps(resp, indent=2, ensure_ascii=False)

    @mcp.tool()
    async def query_transactions(params: QueryTransactionParams) -> Any:
        """Query financial transactions with filters and optional aggregation.

        Filters use the canonical transaction schema:

        * ``dataset_id`` (params.dataset_id) — scope to a specific dataset's alias.
        * Date range on ``transaction_date``.
        * Type filter (``Income`` / ``Expense`` / ``Transfer``).
        * Category filter.
        * Source account filter (``source_account``; the legacy
          ``source_name`` parameter still works and is folded into
          ``source_account`` by the model).
        * Category and source-account filters are exact and case-insensitive.
        * Both calendar-date range endpoints are inclusive.

        When ``params.aggregation`` is set, the response contains
        time-series buckets keyed on ``transaction_date`` with the
        correct canonical semantics:

        * ``total_expense``  -- sum of *amount* for Expense documents in
          the bucket (amount is never double-negated; it is the
          non-negative magnitude).
        * ``total_income``   -- sum of *signed_amount* for Income
          documents in the bucket.  When the dataset has no
          ``signed_amount`` capability (or the period's Income
          population has incomplete coverage), falls back to
          *amount* for the whole Income population and discloses the
          source in ``income_source`` (see response schema).  A zero
          income total with complete coverage is a real zero, not
          missing data.
        * ``net``            -- ``total_income - total_expense``;
          Transfer transactions are **excluded** from the net figure.
        * ``tx_count``       -- number of documents matching the query
          filters in the bucket (F-059): the ``date_histogram`` bucket
          ``doc_count``.  For ``type="Transfer"`` this is the number of
          Transfer documents — Transfer is no longer forced to 0.
        * ``cashflow_tx_count`` -- number of *cashflow* transactions in
          the bucket (F-053): Income + Expense documents without a type
          filter, or that type when ``type`` is set.  ``type="Transfer"``
          yields 0 — a Transfer is not a cashflow transaction.  Never a
          proxy via ``value_count(signed_amount)``; consistent across
          datasets where Transfer signed_amount is null or populated.
          Backward-compatible alias of the pre-F-059 ``tx_count``.
        * ``income_source``  -- ``"signed_amount"`` when the period's
          Income population is fully covered; ``"amount"`` when the
          fallback is used.  Per-period, because coverage can vary
          within a dataset.

        Args:
            params: Filter / aggregation parameters (see
                :class:`QueryTransactionParams`).

        Returns:
            A JSON string.  When ``params.aggregation`` is set the result
            contains time-series buckets; otherwise it contains raw records.
        """
        try:
            require_dataset(params.dataset_id, "query_transactions")
            guard = check_tool_capability(params.dataset_id or "", "query_transactions")
        except (DatasetRequirementError, CorruptDatasetRowError) as exc:
            return dataset_error_result(exc)
        if guard is not None and guard.get("status") == "unsupported":
            return guard_response(guard, params.dataset_id or "") or ""
        partial_guard = guard  # non-None and partial → merge into response
        alias = _resolve_alias(params.dataset_id)
        must_clauses: list[Dict[str, Any]] = []

        if params.start_date or params.end_date:
            date_clause = date_range_clause(params.start_date, params.end_date)
            if date_clause is not None:
                must_clauses.append(date_clause)

        if params.type:
            must_clauses.append({"term": {"type": params.type}})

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
            "query": (
                {"bool": {"must": must_clauses}}
                if must_clauses
                else {"match_all": {}}
            ),
            "size": 0 if params.aggregation else params.limit,
            **({} if params.aggregation else {"from": params.offset}),
            "sort": (
                []
                if params.aggregation
                else [
                    {"transaction_date": {"order": "desc"}},
                    {"transaction_id": {"order": "asc"}},
                ]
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
                                "sum": {"sum": {"field": "signed_amount"}},
                                # F-056: coverage-aware income source.
                                # amount_sum is the documented fallback
                                # when signed_amount coverage for the
                                # bucket's Income population is
                                # incomplete (value_count < doc_count).
                                # amount is present on every valid doc.
                                "amount_sum": {"sum": {"field": "amount"}},
                                "amount_count": {
                                    "value_count": {"field": "amount"}
                                },
                            },
                        },
                        "income_signed_count": {
                            "filter": {"term": {"type": "Income"}},
                            "aggs": {
                                "count": {
                                    "value_count": {"field": "signed_amount"}
                                }
                            },
                        },
                        # F-053: per-type transaction counts.  The
                        # filter agg's own doc_count is the number of
                        # matching docs; value_count(amount) would give
                        # the same result since amount is required, but
                        # the filter doc_count is exact by definition.
                        "income_tx_count": {
                            "filter": {"term": {"type": "Income"}},
                        },
                        "expense_tx_count": {
                            "filter": {"term": {"type": "Expense"}},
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
                    # F-056: per-bucket coverage-aware income source.
                    # A bucket with Income doc_count N and
                    # income_signed_count C:
                    #   C == N  -> signed_amount sum is complete -> use it
                    #   C <  N  -> partial/zero coverage -> use amount_sum
                    #             for the whole population (no mixing)
                    # income doc_count N == 0 -> vacuously complete; the
                    # income total is a real zero (zero != missing).
                    income_doc_count = coerce_count(
                        b["income_tx_count"]["doc_count"], "income_doc_count"
                    )
                    income_signed = coerce_count(
                        b["income_signed_count"]["count"]["value"],
                        "income_signed_count",
                    )
                    if income_doc_count > 0 and income_signed < income_doc_count:
                        ti = coerce_monetary(
                            b["total_income"]["amount_sum"]["value"],
                            "total_income",
                        )
                        income_source = "amount"
                    else:
                        ti = coerce_monetary(
                            b["total_income"]["sum"]["value"], "total_income"
                        )
                        income_source = "signed_amount"
                    # F-059: tx_count = all documents matching the query
                    # filters in this bucket — the date_histogram bucket
                    # doc_count.  For type="Transfer" this is the number
                    # of Transfer documents (no longer forced to 0).
                    #
                    # Fallback: when the ES response does not carry the
                    # bucket doc_count (e.g. a test fake that returns only
                    # the sub-aggregations), fall back to
                    # income_doc_count + expense_doc_count so legacy
                    # fixtures keep working.  A real ES response always
                    # carries doc_count on a date_histogram bucket.
                    if "doc_count" in b:
                        tx_count = coerce_count(b["doc_count"], "tx_count")
                    else:
                        tx_count = income_doc_count + coerce_count(
                            b["expense_tx_count"]["doc_count"],
                            "tx_count",
                        )
                    # F-053: cashflow_tx_count = cashflow transaction
                    # count.  Transfer never contributes:
                    #   type="Income"   -> Income documents only
                    #   type="Expense"  -> Expense documents only
                    #   type="Transfer" -> 0 (Transfer is not a cashflow
                    #     transaction and never enters this count)
                    #   no type filter   -> Income + Expense documents
                    # Equivalent logical populations (same Income/Expense
                    # rows) produce identical counts regardless of how
                    # Transfer signed_amount is represented.
                    if params.type == "Income":
                        cashflow_tx_count = income_doc_count
                    elif params.type == "Expense":
                        cashflow_tx_count = coerce_count(
                            b["expense_tx_count"]["doc_count"],
                            "cashflow_tx_count",
                        )
                    elif params.type == "Transfer":
                        cashflow_tx_count = 0
                    else:
                        cashflow_tx_count = income_doc_count + coerce_count(
                            b["expense_tx_count"]["doc_count"],
                            "cashflow_tx_count",
                        )
                    result.append(
                        {
                            "period": b["key_as_string"],
                            "total_expense": te,
                            "total_income": ti,
                            "net": ti - te,
                            "tx_count": tx_count,
                            "cashflow_tx_count": cashflow_tx_count,
                            "income_source": income_source,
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
        has_more = _compute_has_more(
            total_matched, len(records), total_relation, params.offset,
        )
        list_resp: Dict[str, Any] = {
            "dataset_id": params.dataset_id,
            "total_matched": total_matched,
            "returned": len(records),
            "offset": params.offset,
            "has_more": has_more,
            "next_offset": params.offset + len(records) if has_more else None,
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
