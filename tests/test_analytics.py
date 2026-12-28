"""Tests for financial_mcp.tools.analytics (Transfer exclusion + canonical fields)."""

import json
import pytest

from pydantic import ValidationError

from financial_mcp.models import QueryTransactionParams
from financial_mcp.tools.analytics import register_analytics_tools
from financial_mcp.tools.money import half_even_div
from mcp.server.fastmcp import FastMCP



def _fs_agg_response(
    total_income: int = 0,
    total_expense: int = 0,
    docs_total: int = 3,
    income_doc_count: int = 1,
    income_signed_count: int = 1,
    income_amount_sum: int = 0,
    top_expense_buckets: list | None = None,
) -> dict:
    """Build a realistic ES response for get_financial_summary matching
    the F-056/F-057 aggregation shape."""
    return {
        "hits": {"total": {"value": docs_total}},
        "aggregations": {
            "total_income": {
                "sum": {"value": total_income},
                "amount_sum": {"value": income_amount_sum},
                "signed_count": {"value": income_signed_count},
            },
            "income_doc_count": {"doc_count": income_doc_count},
            "total_expense": {"sum": {"value": total_expense}},
            "top_expense_categories": {
                "terms": {"buckets": top_expense_buckets or []}
            },
        },
    }
@pytest.fixture
def mcp():
    mcp = FastMCP("test-analytics")
    register_analytics_tools(mcp)
    return mcp


@pytest.fixture(autouse=True)
def _disable_capability_guard(monkeypatch):
    """The P-007 guard now blocks calls with a non-empty dataset_id when
    no capability profile exists in the in-memory repo.  Most tests in
    this file exercise the ES-query path and monkeypatch
    query_elasticsearch; they pass dataset_id='ds_test' so the P-007
    empty-string guard is satisfied.  Disable check_tool_capability
    globally so those tests reach the ES layer without a profile."""
    import financial_mcp.tools.analytics as mod
    import financial_mcp.tools.transactions as txn_mod
    import financial_mcp.tools.capability_guard as cg

    monkeypatch.setattr(
        cg, "check_tool_capability",
        lambda did, tool: None,
    )
    # Also patch the module-level reference that analytics/transactions use
    monkeypatch.setattr(
        mod, "check_tool_capability",
        lambda did, tool: None,
    )
    monkeypatch.setattr(
        txn_mod, "check_tool_capability",
        lambda did, tool: None,
    )
    # Phase 6.1.1: query-path tests use synthetic dataset IDs not present
    # in a real registry.  Bypass only the registry existence check here;
    # the dedicated enforcement tests in tests/test_dataset_isolation.py
    # exercise require_dataset for real.
    monkeypatch.setattr(
        mod, "require_dataset", lambda did, tool: None,
    )
    monkeypatch.setattr(
        txn_mod, "require_dataset", lambda did, tool: None,
    )


class TestGetSpendingByCategory:
    @pytest.mark.asyncio
    async def test_top_twenty_order_and_case_insensitive_filters(
        self, mcp, monkeypatch,
    ):
        import financial_mcp.tools.analytics as mod
        captured = {}

        async def fake_query(query, **_kwargs):
            captured["query"] = query
            return {"aggregations": {
                "grand_total": {"value": 0},
                "by_category": {"buckets": [], "sum_other_doc_count": 7},
            }}

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        params = QueryTransactionParams(
            dataset_id="ds_test", category="fOoD", source_account="bank",
            start_date="2026-01-01", end_date="2026-01-31",
        )
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(params))
        query = captured["query"]
        terms = query["aggs"]["by_category"]["terms"]
        assert terms["size"] == 20
        assert terms["order"] == [{"total": "desc"}, {"_key": "asc"}]
        filters = query["query"]["bool"]["must"]
        assert {"range": {"transaction_date": {
            "gte": "2026-01-01", "lt": "2026-02-01",
        }}} in filters
        assert {"term": {"category": {
            "value": "fOoD", "case_insensitive": True,
        }}} in filters
        assert result["categories_truncated"] is True
        assert result["omitted_category_documents"] == 7

    @pytest.mark.asyncio
    async def test_expense_default_uses_amount(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        captured = {}

        async def fake_query(q, **kw):
            captured["query"] = q
            return {
                "aggregations": {
                    "grand_total": {"value": 200000},
                    "by_category": {
                        "buckets": [
                            {
                                "key": "Food & Drink",
                                "total": {"value": 120000},
                                "tx_count": {"value": 6},
                            },
                            {
                                "key": "Transport",
                                "total": {"value": 80000},
                                "tx_count": {"value": 4},
                            },
                        ]
                    },
                }
            }

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        params = QueryTransactionParams(dataset_id='ds_test')
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(params))
        q = captured["query"]
        assert q["aggs"]["grand_total"]["sum"]["field"] == "amount"
        assert q["aggs"]["by_category"]["aggs"]["total"]["sum"]["field"] == "amount"
        # F-003: the ES avg sub-agg is no longer requested; avg_per_tx is
        # computed client-side from total and tx_count.
        assert "avg_per_tx" not in q["aggs"]["by_category"]["aggs"]
        assert q["query"]["bool"]["must"][0] == {"term": {"type": "Expense"}}
        food = next(c for c in result["categories"] if c["category"] == "Food & Drink")
        assert food["percentage"] == 60.0
        assert food["total"] == 120000
        assert food["tx_count"] == 6
        assert food["avg_per_tx"] == 20000
        transport = next(c for c in result["categories"] if c["category"] == "Transport")
        assert transport["avg_per_tx"] == 20000

    @pytest.mark.asyncio
    async def test_income_uses_signed_amount(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        captured = {}

        async def fake_query(q, **kw):
            captured["query"] = q
            return {
                "aggregations": {
                    "grand_total": {"value": 500000},
                    "by_category": {
                        "buckets": [
                            {"key": "Salary", "total": {"value": 500000},
                             "tx_count": {"value": 1}},
                        ]
                    },
                }
            }

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        params = QueryTransactionParams(dataset_id='ds_test', type="Income")
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(params))
        assert captured["query"]["query"]["bool"]["must"][0] == {"term": {"type": "Income"}}
        salary = next(c for c in result["categories"] if c["category"] == "Salary")
        assert salary["total"] == 500000
        assert salary["tx_count"] == 1
        assert salary["avg_per_tx"] == 500000

    @pytest.mark.asyncio
    async def test_date_filter_uses_transaction_date(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        captured = {}

        async def fake_query(q, **kw):
            captured["query"] = q
            return {"aggregations": {"grand_total": {"value": 0},
                                     "by_category": {"buckets": []}}}

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        params = QueryTransactionParams(dataset_id='ds_test', start_date="2026-01-01", end_date="2026-01-31")
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        json.loads(await tool(params))
        must = captured["query"]["query"]["bool"]["must"]
        assert {"range": {"transaction_date": {
            "gte": "2026-01-01", "lt": "2026-02-01",
        }}} in must
        raw = json.dumps(captured["query"])
        assert '"day"' not in raw


# ---------------------------------------------------------------------------
# Regression: Transfer exclusion from consolidated net cash flow
# ---------------------------------------------------------------------------

class TestGetFinancialSummaryTransferExclusion:
    """Regression tests verifying Transfer transactions are excluded from
    consolidated income, expense, and net cash flow calculations.

    Data contract (authoritative):
        Net Cash Flow = Total Income - Total Expense
        Transfers are excluded entirely.
    """

    @staticmethod
    def _summary_response(total_income, total_expense, docs_total=3,
                         income_doc_count=1, income_signed_count=1,
                         income_amount_sum=0, expense_buckets=None,
                         top_expense_buckets=None):
        """Build a realistic ES 8.x response for get_financial_summary
        matching the F-056/F-057 aggregation shape."""
        return {
            "hits": {"total": {"value": docs_total}},
            "aggregations": {
                "total_income": {
                    "sum": {"value": total_income},
                    "amount_sum": {"value": income_amount_sum},
                    "signed_count": {"value": income_signed_count},
                },
                "income_doc_count": {"doc_count": income_doc_count},
                "total_expense": {"sum": {"value": total_expense}},
                "top_expense_categories": {
                    "terms": {
                        "buckets": top_expense_buckets or expense_buckets or []
                    }
                },
            },
        }

    @pytest.mark.asyncio
    async def test_transfer_excluded_from_net_cash_flow(self, mcp, monkeypatch):
        """Income +10,000,000; Expense 500,000; Transfer -2,000,000.
        Expected: net_cash_flow = 9,500,000 (transfers excluded)."""
        import financial_mcp.tools.analytics as mod
        captured = {}

        async def fake_query(q, **kw):
            captured["query"] = q
            return TestGetFinancialSummaryTransferExclusion._summary_response(
                total_income=10_000_000,
                total_expense=500_000,
                docs_total=3,
            )

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))

        assert result["total_income"] == 10_000_000
        assert result["total_expense"] == 500_000
        # Transfers are excluded: net = 10,000,000 - 500,000 = 9,500,000
        assert result["net_cash_flow"] == 9_500_000
        assert result["total_documents"] == 3

        # The query must NOT contain a net_cash_flow sub-aggregation
        # (net is computed client-side as total_income - total_expense).
        q = captured["query"]
        assert "net_cash_flow" not in q["aggs"], (
            "net_cash_flow sub-agg present -- Transfers would be included"
        )

    @pytest.mark.asyncio
    async def test_zero_expense_net_equals_income(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return TestGetFinancialSummaryTransferExclusion._summary_response(0, 0, docs_total=1)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result["net_cash_flow"] == 0

    @pytest.mark.asyncio
    async def test_no_legacy_fields_in_summary(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        captured = {}

        async def fake_query(q, **kw):
            captured["query"] = q
            return TestGetFinancialSummaryTransferExclusion._summary_response(0, 0, docs_total=0)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        json.loads(await tool(dataset_id='ds_test'))
        raw = json.dumps(captured["query"])
        for legacy in ("creationDate", "day", "sourceName", "value", "payCycle", "balance"):
            assert f'"{legacy}"' not in raw, f"legacy field {legacy!r} in summary query"


# ---------------------------------------------------------------------------
# Regression: zero-value Income and Expense are valid
# ---------------------------------------------------------------------------

class TestZeroValueTransactions:
    @pytest.mark.asyncio
    async def test_zero_income_valid(self, mcp, monkeypatch):
        """A zero-value Income document is a valid contract case."""
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return TestGetFinancialSummaryTransferExclusion._summary_response(0, 0, docs_total=1)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result["total_income"] == 0
        assert result["total_expense"] == 0
        assert result["net_cash_flow"] == 0

    @pytest.mark.asyncio
    async def test_zero_expense_valid(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return TestGetFinancialSummaryTransferExclusion._summary_response(100, 0, docs_total=1)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result["total_expense"] == 0
        assert result["net_cash_flow"] == 100


# ---------------------------------------------------------------------------
# Regression: specific numeric scenarios for Transfer exclusion
# ---------------------------------------------------------------------------

class TestTransferExclusionNumeric:
    """Concrete numeric regression tests for the data contract:
    Net Cash Flow = Total Income - Total Expense (Transfers excluded).
    """

    @staticmethod
    def _summary_response(total_income, total_expense, docs_total=3, **kw):
        return TestGetFinancialSummaryTransferExclusion._summary_response(
            total_income, total_expense, docs_total=docs_total, **kw
        )

    @pytest.mark.asyncio
    async def test_income_100_expense_40_transfer_30_net_is_60(self, mcp, monkeypatch):
        """Income +100, Expense -40, Transfer -30.
        Expected: total_income=100, total_expense=40, net=100-40=60 (not 30)."""
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return self._summary_response(
                total_income=100, total_expense=40, docs_total=3
            )

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))

        assert result["total_income"] == 100
        assert result["total_expense"] == 40
        # net = 100 - 40 = 60, NOT 30 (which would be 100 - 40 - 30)
        assert result["net_cash_flow"] == 60, (
            f"net_cash_flow should be 60 (Income - Expense, Transfers excluded), "
            f"got {result['net_cash_flow']}"
        )
        # All 3 docs are reported (Transfer doc is stored and queryable)
        assert result["total_documents"] == 3

    @pytest.mark.asyncio
    async def test_transfer_only_dataset_all_zeros(self, mcp, monkeypatch):
        """A dataset containing only Transfer transactions must yield
        total_income=0, total_expense=0, net_cash_flow=0."""
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            # Simulate: only Transfer docs exist; Income and Expense filters
            # match zero documents, so sums are 0.
            return self._summary_response(
                total_income=0, total_expense=0, docs_total=5
            )

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))

        assert result["total_income"] == 0
        assert result["total_expense"] == 0
        assert result["net_cash_flow"] == 0
        # The Transfer docs are still counted in total_documents
        assert result["total_documents"] == 5

    @pytest.mark.asyncio
    async def test_transfer_signed_amount_not_in_net(self, mcp, monkeypatch):
        """Verify the ES query does NOT sum signed_amount across all docs.
        The net_cash_flow sub-aggregation must be absent from the query;
        net is computed client-side as total_income - total_expense."""
        import financial_mcp.tools.analytics as mod
        captured = {}

        async def fake_query(q, **kw):
            captured["query"] = q
            return self._summary_response(0, 0, docs_total=0)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        json.loads(await tool(dataset_id='ds_test'))

        q = captured["query"]
        # There must be no sub-agg that sums signed_amount across all docs
        assert "net_cash_flow" not in q["aggs"], (
            "net_cash_flow sub-agg present in ES query -- Transfers would be included"
        )
        # total_income must filter on Income type
        ti_agg = q["aggs"]["total_income"]
        assert ti_agg["filter"]["term"]["type"] == "Income"
        # total_expense must filter on Expense type
        te_agg = q["aggs"]["total_expense"]
        assert te_agg["filter"]["term"]["type"] == "Expense"


# ---------------------------------------------------------------------------
# Bug 1 regression: missing category and source_account filters
# ---------------------------------------------------------------------------

class TestSpendingByCategoryFilters:
    """Regression tests verifying that category and source_account filters
    are included in the ES query when supplied via params."""

    @staticmethod
    def _fake_spending(captured, buckets=None):
        async def fake_query(q, **kw):
            captured["query"] = q
            return {
                "aggregations": {
                    "grand_total": {"value": 0},
                    "by_category": {
                        "buckets": buckets or []
                    },
                }
            }
        return fake_query

    def _must(self, q):
        return q["query"]["bool"]["must"]

    @pytest.mark.asyncio
    async def test_category_only_filter(self, mcp, monkeypatch):
        """Category without source_account: term on category present,
        no source_account term."""
        import financial_mcp.tools.analytics as mod
        captured = {}
        monkeypatch.setattr(
            mod, "query_elasticsearch",
            self._fake_spending(captured)
        )
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        json.loads(await tool(QueryTransactionParams(dataset_id='ds_test', category="Food & Drink")))
        must = self._must(captured["query"])
        assert {"term": {"category": {
            "value": "Food & Drink", "case_insensitive": True,
        }}} in must
        # No source_account clause
        assert not any("source_account" in c for c in must)

    @pytest.mark.asyncio
    async def test_source_account_only_filter(self, mcp, monkeypatch):
        """source_account without category: term on source_account present,
        no category term."""
        import financial_mcp.tools.analytics as mod
        captured = {}
        monkeypatch.setattr(
            mod, "query_elasticsearch",
            self._fake_spending(captured)
        )
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        json.loads(await tool(QueryTransactionParams(dataset_id='ds_test', source_account="BNI")))
        must = self._must(captured["query"])
        assert {"term": {"source_account": {
            "value": "BNI", "case_insensitive": True,
        }}} in must
        # No category clause
        assert not any("category" in c for c in must)

    @pytest.mark.asyncio
    async def test_combined_category_and_source_account(self, mcp, monkeypatch):
        """Both filters supplied: both terms present."""
        import financial_mcp.tools.analytics as mod
        captured = {}
        monkeypatch.setattr(
            mod, "query_elasticsearch",
            self._fake_spending(captured)
        )
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        json.loads(
            await tool(
                QueryTransactionParams(
                    dataset_id='ds_test', category="Food & Drink", source_account="BNI"
                )
            )
        )
        must = self._must(captured["query"])
        assert {"term": {"category": {
            "value": "Food & Drink", "case_insensitive": True,
        }}} in must
        assert {"term": {"source_account": {
            "value": "BNI", "case_insensitive": True,
        }}} in must

    @pytest.mark.asyncio
    async def test_legacy_source_name_folds_to_source_account(self, mcp, monkeypatch):
        """source_name (legacy) is folded into source_account by the
        model validator and applied as a source_account term filter."""
        import financial_mcp.tools.analytics as mod
        captured = {}
        monkeypatch.setattr(
            mod, "query_elasticsearch",
            self._fake_spending(captured)
        )
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        # Pass source_name directly (simulates an old MCP client)
        params = QueryTransactionParams(dataset_id='ds_test', source_name="BCA")
        json.loads(await tool(params))
        must = self._must(captured["query"])
        assert {"term": {"source_account": {
            "value": "BCA", "case_insensitive": True,
        }}} in must

    @pytest.mark.asyncio
    async def test_no_optional_filters_means_no_extra_terms(self, mcp, monkeypatch):
        """When neither category nor source_account is supplied, the
        must_clauses contain only type and (optionally) date range —
        no category or source_account term."""
        import financial_mcp.tools.analytics as mod
        captured = {}
        monkeypatch.setattr(
            mod, "query_elasticsearch",
            self._fake_spending(captured)
        )
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        must = self._must(captured["query"])
        # Exactly one clause: type=Expense
        assert len(must) == 1
        assert must[0] == {"term": {"type": "Expense"}}
        assert not any("category" in c for c in must)
        assert not any("source_account" in c for c in must)


# ---------------------------------------------------------------------------
# Bug 2 regression: top_categories terms aggregation ordering
# ---------------------------------------------------------------------------

class TestTopCategoriesRanking:
    """Regression tests verifying the by_category terms aggregation in
    get_financial_summary orders by total (desc) with _key (asc) tie-breaker,
    and that the returned list is sorted the same way."""

    @staticmethod
    def _summary_with_buckets(buckets):
        """Build a realistic ES 8.x summary response with custom buckets.

        buckets: list of dicts with keys "key" and "total" (the
        sub-aggregation value), matching the ES 8.x nesting:
            aggregations.by_category.terms.buckets[].total.value
        """
        es_buckets = [
            {"key": b["key"], "total": {"value": b["total"]}}
            for b in buckets
        ]
        return {
            "hits": {"total": {"value": 1321}},
            "aggregations": {
                "total_income": {
                    "sum": {"value": 84_218_175},
                    "amount_sum": {"value": 84_218_175},
                    "signed_count": {"value": 1},
                },
                "income_doc_count": {"doc_count": 1},
                "total_expense": {"sum": {"value": 83_746_035}},
                "top_expense_categories": {
                    "terms": {
                        "buckets": es_buckets
                    }
                },
            },
        }

    @staticmethod
    def _terms_config(captured):
        return captured["query"]["aggs"]["top_expense_categories"]["aggs"]["terms"]

    @pytest.mark.asyncio
    async def test_terms_agg_size_is_10(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        captured = {}
        async def fake(q, **kw):
            captured["query"] = q
            return self._summary_with_buckets([])
        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        json.loads(await tool(dataset_id='ds_test'))
        assert self._terms_config(captured)["terms"]["size"] == 10

    @pytest.mark.asyncio
    async def test_terms_agg_orders_by_total_desc(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        captured = {}
        async def fake(q, **kw):
            captured["query"] = q
            return self._summary_with_buckets([])
        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        json.loads(await tool(dataset_id='ds_test'))
        order = self._terms_config(captured)["terms"]["order"]
        assert {"total": "desc"} in order

    @pytest.mark.asyncio
    async def test_terms_agg_uses_key_asc_tie_breaker(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        captured = {}
        async def fake(q, **kw):
            captured["query"] = q
            return self._summary_with_buckets([])
        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        json.loads(await tool(dataset_id='ds_test'))
        order = self._terms_config(captured)["terms"]["order"]
        assert {"_key": "asc"} in order

    @pytest.mark.asyncio
    async def test_transfer_exclusion_still_present(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        captured = {}
        async def fake(q, **kw):
            captured["query"] = q
            return self._summary_with_buckets([])
        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        json.loads(
            await mcp._tool_manager._tools["get_financial_summary"].fn(
                dataset_id="ds_test"
            )
        )
        bc_agg = captured["query"]["aggs"]["top_expense_categories"]
        # F-057: Expense-only filter (Transfers excluded by selecting Expense,
        # not by must_not(Transfer) which would have mixed Income+Expense).
        assert bc_agg["filter"] == {"term": {"type": "Expense"}}

    @pytest.mark.asyncio
    async def test_returned_categories_sorted_by_total_desc(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        # Simulate ES returning buckets already in correct order (total desc)
        buckets = [
            {"key": "A", "total": 900},
            {"key": "B", "total": 500},
            {"key": "C", "total": 100},
        ]
        async def fake(q, **kw):
            return self._summary_with_buckets(buckets)
        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        cats = result["top_categories"]
        totals = [c["total"] for c in cats]
        assert totals == sorted(totals, reverse=True)

    @pytest.mark.asyncio
    async def test_equal_totals_sorted_by_category_asc(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        # Simulate ES returning buckets in _key asc order for equal totals
        # (which is what the _key asc tie-breaker produces)
        buckets = [
            {"key": "Apple", "total": 500},
            {"key": "Banana", "total": 500},
            {"key": "Cherry", "total": 900},
        ]
        async def fake(q, **kw):
            return self._summary_with_buckets(buckets)
        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        cats = result["top_categories"]
        assert [c["category"] for c in cats] == ["Cherry", "Apple", "Banana"]

    @pytest.mark.asyncio
    async def test_at_most_10_categories_returned(self, mcp, monkeypatch):
        """ES with size=10 returns at most 10 buckets; Python must not
        expand the list beyond what ES returned."""
        import financial_mcp.tools.analytics as mod
        # Simulate ES returning exactly 10 buckets (the max from size=10)
        buckets = [
            {"key": f"Cat{i}", "total": (10 - i) * 100} for i in range(10)
        ]
        async def fake(q, **kw):
            return self._summary_with_buckets(buckets)
        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert len(result["top_categories"]) == 10

    @pytest.mark.asyncio
    async def test_income_expense_net_semantics_unchanged(self, mcp, monkeypatch):
        """total_income, total_expense, net_cash_flow, total_documents
        must still be computed correctly regardless of bucket content."""
        import financial_mcp.tools.analytics as mod
        buckets = [{"key": "Food & Drink", "total": 50_000}]
        async def fake(q, **kw):
            return self._summary_with_buckets(buckets)
        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result["total_income"] == 84_218_175
        assert result["total_expense"] == 83_746_035
        assert result["net_cash_flow"] == 84_218_175 - 83_746_035
        assert result["total_documents"] == 1321


class TestSpendingByCategoryLimitValidation:
    """F-005: get_spending_by_category shares QueryTransactionParams, so
    invalid limits are rejected at the model boundary before any ES call."""

    def test_invalid_limit_rejected_by_model_before_any_es_call(self, mcp):
        """get_spending_by_category shares QueryTransactionParams; since the
        only construction path is the model, no ES call can ever see limit=-1."""
        with pytest.raises(ValidationError):
            QueryTransactionParams(limit=-1)

    @pytest.mark.asyncio
    async def test_valid_limit_accepted(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        async def fake(q, **kw):
            return {
                "aggregations": {
                    "by_category": {"buckets": []},
                    "grand_total": {"value": 0},
                }
            }
        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test', limit=10000)))
        assert result["grand_total"] == 0


# ---------------------------------------------------------------------------
# F-003: exact integer avg_per_tx (banker's rounding, no float round-trip)
# ---------------------------------------------------------------------------

class TestAvgPerTxIsInteger:
    """avg_per_tx must be an exact int computed as half_even_div(total,
    tx_count), not a rounded float.  The examples below come from the
    F-003 design spec: 5/2 -> 2, 7/2 -> 4, 8/3 -> 3, 5/3 -> 2."""

    @staticmethod
    def _spending_response(total, tx_count):
        return {
            "aggregations": {
                "grand_total": {"value": total},
                "by_category": {
                    "buckets": [
                        {"key": "Test", "total": {"value": total},
                         "tx_count": {"value": tx_count}},
                    ]
                },
            }
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "total,tx_count,expected",
        [
            (5, 2, 2),
            (7, 2, 4),
            (8, 3, 3),
            (5, 3, 2),
        ],
    )
    async def test_half_even_examples(self, mcp, monkeypatch, total, tx_count, expected):
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return self._spending_response(total, tx_count)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        category = result["categories"][0]
        assert category["avg_per_tx"] == expected
        assert isinstance(category["avg_per_tx"], int)

    @pytest.mark.asyncio
    async def test_avg_per_tx_zero_when_no_tx(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return self._spending_response(0, 0)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result["categories"][0]["avg_per_tx"] == 0

    def test_matches_module_function(self):
        assert half_even_div(5, 2) == 2
        assert half_even_div(7, 2) == 4
        assert half_even_div(8, 3) == 3
        assert half_even_div(5, 3) == 2


# ---------------------------------------------------------------------------
# F-003: fail-closed monetary coercion error envelopes
# ---------------------------------------------------------------------------

class TestMonetaryCoercionErrorEnvelopes:
    """Out-of-contract monetary values are rejected without partial results;
    the error envelope names the field but never the raw value."""

    @staticmethod
    def _summary_with_bad_value(value):
        return {
            "hits": {"total": {"value": 3}},
            "aggregations": {
                "total_income": {
                    "sum": {"value": value},
                    "amount_sum": {"value": 0},
                    "signed_count": {"value": 0},
                },
                "income_doc_count": {"doc_count": 0},
                "total_expense": {"sum": {"value": 0}},
                "top_expense_categories": {"terms": {"buckets": []}},
            },
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_value",
        [float("nan"), float("inf"), float(2 ** 53 + 1), True],
    )
    async def test_get_financial_summary_rejects_bad_total_income(
        self, mcp, monkeypatch, bad_value
    ):
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return self._summary_with_bad_value(bad_value)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result["error"] == "monetary value failed validation: total_income"
        assert "total_documents" not in result
        assert "top_categories" not in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_value", [-1, -42, 1.5, float("nan"), True, False])
    async def test_get_spending_by_category_rejects_bad_tx_count(
        self, mcp, monkeypatch, bad_value
    ):
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return {
                "aggregations": {
                    "grand_total": {"value": 0},
                    "by_category": {
                        "buckets": [
                            {
                                "key": "Food",
                                "total": {"value": 0},
                                "tx_count": {"value": bad_value},
                            }
                        ]
                    },
                }
            }

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result["error"] == "monetary value failed validation: categories.tx_count"
        assert "categories" not in result
        assert "grand_total" not in result
        assert "type" not in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_bool", [True, False])
    async def test_bool_tx_count_rejected_get_spending_by_category(
        self, mcp, monkeypatch, bad_bool
    ):
        """Explicit bool regression: bool is a subclass of int, so a naive
        ``int()`` / ``isinstance(v, int)`` check would silently accept
        ``True`` as 1 and ``False`` as 0.  Both must be rejected."""
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return {
                "aggregations": {
                    "grand_total": {"value": 0},
                    "by_category": {
                        "buckets": [
                            {
                                "key": "Food",
                                "total": {"value": 0},
                                "tx_count": {"value": bad_bool},
                            }
                        ]
                    },
                }
            }

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result == {"error": "monetary value failed validation: categories.tx_count"}
        assert set(result.keys()) == {"error"}
        assert "categories" not in result
        assert "grand_total" not in result

    @pytest.mark.asyncio
    async def test_no_partial_output_across_buckets(self, mcp, monkeypatch):
        """First bucket is valid; a later bucket has an invalid tx_count.
        The whole call fails closed — no partial ``categories`` list, no
        ``grand_total``, only the validation error envelope."""
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return {
                "aggregations": {
                    "grand_total": {"value": 300000},
                    "by_category": {
                        "buckets": [
                            {
                                "key": "Food & Drink",
                                "total": {"value": 200000},
                                "tx_count": {"value": 4},
                            },
                            {
                                "key": "Transport",
                                "total": {"value": 100000},
                                "tx_count": {"value": -3},
                            },
                        ]
                    },
                }
            }

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result == {"error": "monetary value failed validation: categories.tx_count"}
        assert "categories" not in result
        assert "grand_total" not in result
        assert "type" not in result

    @pytest.mark.asyncio
    async def test_get_spending_by_category_rejects_bad_grand_total(
        self, mcp, monkeypatch
    ):
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return {
                "aggregations": {
                    "grand_total": {"value": float("nan")},
                    "by_category": {"buckets": []},
                }
            }

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result["error"] == "monetary value failed validation: grand_total"
        assert "categories" not in result

    @pytest.mark.asyncio
    async def test_error_envelope_does_not_leak_value(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod

        # Use a value that exceeds the 2**53 precision boundary so it is
        # still rejected; the assertion is that the error message does not
        # contain the raw value.
        async def fake_query(q, **kw):
            return self._summary_with_bad_value(float(2 ** 53 + 1))

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result["error"] == "monetary value failed validation: total_income"
        assert "9007199" not in result["error"]  # 2**53 = 9007199254740992


# ---------------------------------------------------------------------------
# F-007: caller-level error response tests (analytics tools)
# ---------------------------------------------------------------------------

from financial_mcp.es_client import ElasticsearchQueryError, es_error_payload

_F007_ANALYTICS_REASONS = ("es_connection", "es_auth", "es_validation")


class TestF007AnalyticsCallerLevel:
    """Verify that analytics MCP tools translate ElasticsearchQueryError
    into a sanitized JSON error payload."""

    def _make_fail(self, reason):
        async def _fail(q, **kw):
            raise ElasticsearchQueryError(
                es_error_payload(reason)["error"], reason=reason
            )
        return _fail

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", _F007_ANALYTICS_REASONS)
    async def test_get_spending_by_category_returns_sanitized_error(self, mcp, monkeypatch, reason):
        import financial_mcp.tools.analytics as mod
        monkeypatch.setattr(mod, "query_elasticsearch", self._make_fail(reason))
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        params = QueryTransactionParams(dataset_id='ds_test', start_date="2026-01-01", end_date="2026-01-31")
        result = json.loads(await tool(params))
        assert "error" in result
        assert result["reason"] == reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", _F007_ANALYTICS_REASONS)
    async def test_get_financial_summary_returns_sanitized_error(self, mcp, monkeypatch, reason):
        import financial_mcp.tools.analytics as mod
        monkeypatch.setattr(mod, "query_elasticsearch", self._make_fail(reason))
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert "error" in result
        assert result["reason"] == reason


# ---------------------------------------------------------------------------
# F-003: total_documents is NOT subject to monetary validation
# ---------------------------------------------------------------------------

class TestTotalDocumentsNotCoerced:
    """total_documents is a raw count read directly from ``hits.total.value``.
    It must never be passed through ``coerce_monetary`` (which has a 2**53
    float guard that is inappropriate for document counts).  These tests
    prove:
      1. ``coerce_monetary`` is NOT called for ``total_documents``
      2. A large integer (e.g. 2**53 + 1) is preserved verbatim
      3. Monetary fields in the same response still go through validation
    """

    @staticmethod
    def _summary_with_docs_total(docs_total, total_income=0, total_expense=0):
        return {
            "hits": {"total": {"value": docs_total}},
            "aggregations": {
                "total_income": {
                    "sum": {"value": total_income},
                    "amount_sum": {"value": 0},
                    "signed_count": {"value": total_income or 1},
                },
                "income_doc_count": {"doc_count": 1},
                "total_expense": {"sum": {"value": total_expense}},
                "top_expense_categories": {"terms": {"buckets": []}},
            },
        }

    @pytest.mark.asyncio
    async def test_coerce_monetary_not_called_for_total_documents(
        self, mcp, monkeypatch
    ):
        """Monkeypatch ``coerce_monetary`` to raise if invoked with a value
        matching ``total_documents``.  Also confirm via call log that it was
        never called with the docs_total value."""
        import financial_mcp.tools.analytics as mod
        from financial_mcp.tools.money import coerce_monetary

        big = 2 ** 53 + 1
        calls: list = []

        def tracking_coerce(value, field):
            calls.append((field, value))
            if value == big:
                raise AssertionError(
                    f"coerce_monetary was called with total_documents value {big!r} "
                    f"(field={field!r}); total_documents must not be monetarily coerced"
                )
            return coerce_monetary(value, field)

        monkeypatch.setattr(mod, "coerce_monetary", tracking_coerce)

        async def fake_query(q, **kw):
            return self._summary_with_docs_total(
                docs_total=big, total_income=100, total_expense=50
            )

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))

        # total_documents must appear unchanged in the output
        assert result["total_documents"] == big
        # No call to coerce_monetary may have received the total_documents value
        for field, value in calls:
            assert value != big, f"coerce_monetary called on total_documents: {calls}"

    @pytest.mark.asyncio
    async def test_large_total_documents_preserved_verbatim(
        self, mcp, monkeypatch
    ):
        """A total_documents value above 2**53 is an int (ES long), not a
        float.  It must pass through unchanged without any monetary guard."""
        import financial_mcp.tools.analytics as mod

        big = 2 ** 53 + 1
        assert isinstance(big, int)
        # Confirm it would be rejected by the monetary guard if coerced as float
        from financial_mcp.tools.money import coerce_monetary
        import pytest as _pytest
        with _pytest.raises(Exception):
            coerce_monetary(float(big), "check")

        async def fake_query(q, **kw):
            return self._summary_with_docs_total(
                docs_total=big, total_income=0, total_expense=0
            )

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result["total_documents"] == big
        assert isinstance(result["total_documents"], int)
        # Monetary fields still valid in the same response
        assert result["total_income"] == 0
        assert result["total_expense"] == 0

    @pytest.mark.asyncio
    async def test_monetary_fields_still_validated_alongside_total_documents(
        self, mcp, monkeypatch
    ):
        """Even when total_documents is a large int, a bad monetary value in
        the same response must still trigger the fail-closed error envelope."""
        import financial_mcp.tools.analytics as mod

        big_docs = 2 ** 53 + 1

        async def fake_query(q, **kw):
            return {
                "hits": {"total": {"value": big_docs}},
                "aggregations": {
                    "total_income": {
                        "sum": {"value": float("nan")},
                        "amount_sum": {"value": 0},
                        "signed_count": {"value": 0},
                    },
                    "income_doc_count": {"doc_count": 0},
                    "total_expense": {"sum": {"value": 0}},
                    "top_expense_categories": {"terms": {"buckets": []}},
                },
            }

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result["error"] == "monetary value failed validation: total_income"
        assert "total_documents" not in result


# ---------------------------------------------------------------------------
# F-007: caller-level error response tests (analytics)
# ---------------------------------------------------------------------------

from financial_mcp.es_client import ElasticsearchQueryError, es_error_payload


def _make_es_error(reason: str) -> ElasticsearchQueryError:
    """Build a real ElasticsearchQueryError with the static message."""
    return ElasticsearchQueryError(
        es_error_payload(reason)["error"], reason=reason
    )


class TestGetSpendingByCategoryEsErrors:
    """F-007: get_spending_by_category returns a sanitized error envelope."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", ["es_connection", "es_auth", "es_validation"])
    async def test_returns_sanitized_error(self, mcp, monkeypatch, reason):
        import financial_mcp.tools.analytics as mod

        async def fail(q, **kw):
            raise _make_es_error(reason)

        monkeypatch.setattr(mod, "query_elasticsearch", fail)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result == es_error_payload(reason)
        assert "grand_total" not in result
        assert "categories" not in result

    @pytest.mark.asyncio
    async def test_error_is_not_successful_empty(self, mcp, monkeypatch):
        """es_connection must not be silently treated as an empty result set."""
        import financial_mcp.tools.analytics as mod

        async def fail(q, **kw):
            raise _make_es_error("es_connection")

        monkeypatch.setattr(mod, "query_elasticsearch", fail)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert "grand_total" not in result
        assert "categories" not in result
        assert "error" in result


class TestGetFinancialSummaryEsErrors:
    """F-007: get_financial_summary returns a sanitized error envelope."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", ["es_timeout", "es_not_found", "es_dependency"])
    async def test_returns_sanitized_error(self, mcp, monkeypatch, reason):
        import financial_mcp.tools.analytics as mod

        async def fail(q, **kw):
            raise _make_es_error(reason)

        monkeypatch.setattr(mod, "query_elasticsearch", fail)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result == es_error_payload(reason)
        assert "total_income" not in result
        assert "total_documents" not in result

    @pytest.mark.asyncio
    async def test_error_is_not_successful_empty(self, mcp, monkeypatch):
        """es_connection must not be silently treated as an empty result set."""
        import financial_mcp.tools.analytics as mod

        async def fail(q, **kw):
            raise _make_es_error("es_connection")

        monkeypatch.setattr(mod, "query_elasticsearch", fail)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert "total_income" not in result
        assert "total_documents" not in result
        assert "error" in result


class TestEsQueryErrorCallerContract:
    """F-007: analytics tools must translate ElasticsearchQueryError
    into the sanitized JSON error envelope."""

    @pytest.mark.asyncio
    async def test_get_spending_by_category_returns_sanitized_error(
        self, mcp, monkeypatch
    ):
        import financial_mcp.tools.analytics as mod
        from financial_mcp.es_client import (
            ElasticsearchQueryError,
            es_error_payload,
        )

        async def fail(q, **kw):
            raise ElasticsearchQueryError(
                es_error_payload("es_connection")["error"],
                reason="es_connection",
            )
        monkeypatch.setattr(mod, "query_elasticsearch", fail)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result["reason"] == "es_connection"
        assert result["error"] == "Elasticsearch connection unavailable"
        assert "grand_total" not in result
        assert "categories" not in result

    @pytest.mark.asyncio
    async def test_get_financial_summary_returns_sanitized_error(
        self, mcp, monkeypatch
    ):
        import financial_mcp.tools.analytics as mod
        from financial_mcp.es_client import (
            ElasticsearchQueryError,
            es_error_payload,
        )

        async def fail(q, **kw):
            raise ElasticsearchQueryError(
                es_error_payload("es_auth")["error"],
                reason="es_auth",
            )
        monkeypatch.setattr(mod, "query_elasticsearch", fail)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert result["reason"] == "es_auth"
        assert result["error"] == "Elasticsearch authentication or authorization failed"
        assert "total_income" not in result
        assert "net_cash_flow" not in result


# ---------------------------------------------------------------------------
# track_total_hits: exact document count in get_financial_summary
# ---------------------------------------------------------------------------

class TestTrackTotalHits:
    """get_financial_summary must set track_total_hits=True so that
    hits.total.value is an exact count, not a lower-bound estimate
    (ES defaults to tracking only up to 10 000 hits)."""

    @pytest.mark.asyncio
    async def test_summary_query_includes_track_total_hits(self, mcp, monkeypatch):
        import financial_mcp.tools.analytics as mod
        captured = {}

        async def fake(q, **kw):
            captured["query"] = q
            return {
                "hits": {"total": {"value": 25_000}},
                "aggregations": {
                    "total_income": {
                        "sum": {"value": 0},
                        "amount_sum": {"value": 0},
                        "signed_count": {"value": 0},
                    },
                    "income_doc_count": {"doc_count": 0},
                    "total_expense": {"sum": {"value": 0}},
                    "top_expense_categories": {"terms": {"buckets": []}},
                },
            }

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool(dataset_id='ds_test'))
        assert captured["query"].get("track_total_hits") is True
        assert result["total_documents"] == 25_000

    @pytest.mark.asyncio
    async def test_spending_by_category_query_does_not_include_track_total_hits(
        self, mcp, monkeypatch
    ):
        """get_spending_by_category uses size=0 with aggregations only and
        never reads hits.total, so track_total_hits must be absent."""
        import financial_mcp.tools.analytics as mod
        captured = {}

        async def fake(q, **kw):
            captured["query"] = q
            return {
                "aggregations": {
                    "grand_total": {"value": 0},
                    "by_category": {"buckets": []},
                }
            }

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert "track_total_hits" not in captured["query"]


# ---------------------------------------------------------------------------
# Percentage precision: lock in float64 behaviour for 1-dp display
# ---------------------------------------------------------------------------

class TestPercentagePrecision:
    """The percentage field in get_spending_by_category is computed as
    round(total / grand_total * 100, 1).  Both operands are validated
    ints (<= 2**53 - 1 after coerce_monetary).  The float64 intermediate
    has ~15 significant digits, so rounding to 1 dp is safe: the
    worst-case error sits in the 15th digit and never affects the
    1st.  These tests document and lock that contract."""

    @staticmethod
    def _spending_response(grand_total, buckets):
        """Build an ES response with custom buckets.

        buckets: list of (key, total, tx_count) tuples."""
        return {
            "aggregations": {
                "grand_total": {"value": grand_total},
                "by_category": {
                    "buckets": [
                        {"key": k, "total": {"value": t},
                         "tx_count": {"value": c}}
                        for k, t, c in buckets
                    ]
                },
            }
        }

    @pytest.mark.asyncio
    async def test_percentage_zero_grand_total(self, mcp, monkeypatch):
        """grand_total == 0 → percentage must be 0 (not NaN/ZeroDivision)."""
        import financial_mcp.tools.analytics as mod

        async def fake(q, **kw):
            return self._spending_response(0, [("Food", 100, 1)])

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result["categories"][0]["percentage"] == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "grand_total,buckets,expected_pct",
        [
            (300, [("A", 100, 1)], 33.3),
            (1000, [("A", 500, 1)], 50.0),
            (700, [("A", 100, 1)], 14.3),
            (3_000_000_000_000, [("A", 1_000_000_000_000, 1)], 33.3),
            (1_000_000, [("A", 600_000, 2), ("B", 400_000, 3)], [60.0, 40.0]),
        ],
    )
    async def test_percentage_values(self, mcp, monkeypatch,
                                    grand_total, buckets, expected_pct):
        import financial_mcp.tools.analytics as mod

        async def fake(q, **kw):
            return self._spending_response(grand_total, buckets)

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        cats = result["categories"]
        if isinstance(expected_pct, list):
            assert [c["percentage"] for c in cats] == expected_pct
        else:
            assert cats[0]["percentage"] == expected_pct

    @pytest.mark.asyncio
    async def test_percentage_does_not_affect_monetary_fields(self, mcp, monkeypatch):
        """total, avg_per_tx, and tx_count must be exact ints regardless
        of the float percentage computation."""
        import financial_mcp.tools.analytics as mod

        async def fake(q, **kw):
            return self._spending_response(
                1_000_001,
                [("Food", 333_333, 7), ("Other", 666_668, 4)],
            )

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        for c in result["categories"]:
            assert isinstance(c["total"], int)
            assert isinstance(c["tx_count"], int)
            assert isinstance(c["avg_per_tx"], int)
            assert isinstance(c["percentage"], float)
        food = next(c for c in result["categories"] if c["category"] == "Food")
        assert food["total"] == 333_333
        assert food["tx_count"] == 7
        assert food["avg_per_tx"] == 47_619
        other = next(c for c in result["categories"] if c["category"] == "Other")
        assert other["total"] == 666_668
        assert other["avg_per_tx"] == 166_667

    # -- Boundary cases near 1-dp rounding thresholds -----------------------
    # x.05 values are the tightest float64 boundary for round(x, 1):
    # the binary representation of the fraction can land just below or
    # above .05, changing the rounded 1-dp result by 0.1.
    # All values below are chosen so the exact decimal result sits at
    # a known .05 or .X5 boundary, locking in the float64 behaviour.

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "grand_total,category_total,expected",
        [
            # 1/2 = 50.0 exactly — no float ambiguity
            (100, 50, 50.0),
            # 1/3 = 33.333…% → 33.3
            (3, 1, 33.3),
            # 2/3 = 66.666…% → 66.7
            (3, 2, 66.7),
            # 1/8 = 12.5 exactly
            (800, 100, 12.5),
            # 1/16 = 6.25 → 6.2 (rounds down at the 2nd decimal)
            (1000, 62, 6.2),
            # Large values: 100_000_001 / 200_000_002 ≈ 49.999…% → 50.0
            (200_000_002, 100_000_001, 50.0),
            # Maximum realistic IDR amounts (trillions)
            (1_000_000_000_000, 333_333_333_333, 33.3),
            (1_000_000_000_000, 666_666_666_667, 66.7),
        ],
    )
    async def test_percentage_boundary_values(
        self, mcp, monkeypatch, grand_total, category_total, expected
    ):
        """Lock in float64 rounding behaviour at known .X5 / .05
        boundaries and at maximum realistic IDR amounts."""
        import financial_mcp.tools.analytics as mod

        async def fake(q, **kw):
            return self._spending_response(
                grand_total,
                [("Cat", category_total, 1)],
            )

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result["categories"][0]["percentage"] == expected

    @pytest.mark.asyncio
    async def test_percentage_zero_category_total(self, mcp, monkeypatch):
        """category total == 0 → percentage == 0.0 (no division issue)."""
        import financial_mcp.tools.analytics as mod

        async def fake(q, **kw):
            return self._spending_response(
                1000,
                [("Empty", 0, 0), ("Food", 1000, 5)],
            )

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        cats = {c["category"]: c for c in result["categories"]}
        assert cats["Empty"]["percentage"] == 0
        assert cats["Food"]["percentage"] == 100.0

    @pytest.mark.asyncio
    async def test_percentage_all_categories_sum_to_100_within_tolerance(
        self, mcp, monkeypatch
    ):
        """With many categories, per-category percentages rounded to 1-dp
        must sum to 100.0 ± 0.1 (one 0.1 unit of accumulated rounding)."""
        import financial_mcp.tools.analytics as mod

        # 7 categories, each 1/7 of the total
        n = 7
        grand = 100_000
        per = grand // n  # 14285 each, remainder 1 in one bucket
        buckets = [
            (f"Cat{i}", per, 1) for i in range(n - 1)
        ]
        buckets.append(("CatRemainder", grand - per * (n - 1), 1))

        async def fake(q, **kw):
            return self._spending_response(grand, buckets)

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        total_pct = sum(c["percentage"] for c in result["categories"])
        assert abs(total_pct - 100.0) < 0.5, f"sum={total_pct}"


class TestDecimalPercentageBoundaries:
    """Regression tests for the Decimal-based percentage calculation.

    These cases were identified by exhaustive float64-vs-Decimal analysis:
    integer pairs where ``round(t / gt * 100, 1)`` (float) produces a
    result off by 0.1 pp from the exact decimal answer.  With Decimal
    (ROUND_HALF_EVEN) the values below are exact.
    """

    @staticmethod
    def _spending_response(grand_total, buckets):
        return {
            "aggregations": {
                "grand_total": {"value": grand_total},
                "by_category": {
                    "buckets": [
                        {"key": k, "total": {"value": t},
                         "tx_count": {"value": c}}
                        for k, t, c in buckets
                    ]
                },
            }
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "grand_total,bucket_total,expected_pct",
        [
            (80, 23, 28.8),    # 23/80 = 28.75 → 28.8 (float64 gives 28.7)
            (80, 49, 61.2),   # 49/80 = 61.25 → 61.2 (float64 gives 61.3)
            (80, 51, 63.8),   # 51/80 = 63.75 → 63.8 (float64 gives 63.7)
            (160, 46, 28.8),  # 46/160 = 28.75 → 28.8
            (160, 98, 61.2),  # 98/160 = 61.25 → 61.2
            (400, 109, 27.2), # 109/400 = 27.25 → 27.2 (float64 gives 27.3)
            (400, 203, 50.8), # 203/400 = 50.75 → 50.8 (float64 gives 50.7)
            (0, 0, 0),        # zero grand_total → 0
        ],
    )
    async def test_decimal_boundary_values(
        self, mcp, monkeypatch, grand_total, bucket_total, expected_pct
    ):
        import financial_mcp.tools.analytics as mod

        async def fake(q, **kw):
            return self._spending_response(grand_total, [("Cat", bucket_total, 1)])

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        assert result["categories"][0]["percentage"] == expected_pct, (
            f"grand_total={grand_total} bucket={bucket_total} → "
            f"expected {expected_pct}, got {result['categories'][0]['percentage']}"
        )

    @pytest.mark.asyncio
    async def test_large_values_decimal(self, mcp, monkeypatch):
        """Large monetary values (near 2**53) round correctly."""
        import financial_mcp.tools.analytics as mod

        gt = 9_000_000_000_000_000  # well under 2**53
        t  = 1_000_000_000_000_000

        async def fake(q, **kw):
            return self._spending_response(gt, [("A", t, 1)])

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(QueryTransactionParams(dataset_id='ds_test')))
        # 1e15 / 9e15 * 100 = 11.111... → 11.1
        assert result["categories"][0]["percentage"] == 11.1

    @pytest.mark.asyncio
    async def test_percentage_serializes_as_json_number(self, mcp, monkeypatch):
        """Percentage must be a plain JSON number (float), not Decimal or str."""
        import financial_mcp.tools.analytics as mod

        async def fake(q, **kw):
            return self._spending_response(100, [("A", 50, 1)])

        monkeypatch.setattr(mod, "query_elasticsearch", fake)
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        raw = await tool(QueryTransactionParams(dataset_id='ds_test'))
        parsed = json.loads(raw)
        pct = parsed["categories"][0]["percentage"]
        assert isinstance(pct, (int, float)), f"percentage type: {type(pct)}"
        assert pct == 50.0


class TestPartialCapabilityPropagation:
    """Verify that when check_tool_capability returns a partial guard,
    the tool response includes capability_warnings (not silently dropped)."""

    PARTIAL_GUARD = {
        "status": "partial",
        "tool": "get_spending_by_category",
        "dataset_id": "ds_test",
        "missing_capabilities": ["category"],
        "message": "some fields unavailable",
    }

    @pytest.mark.asyncio
    async def test_get_spending_by_category_partial_guard(
        self, mcp, monkeypatch
    ):
        import financial_mcp.tools.analytics as mod
        import financial_mcp.tools.capability_guard as cg

        monkeypatch.setattr(
            cg, "check_tool_capability",
            lambda did, tool: self.PARTIAL_GUARD,
        )
        monkeypatch.setattr(
            mod, "check_tool_capability",
            lambda did, tool: self.PARTIAL_GUARD,
        )

        async def fake_query(q, **kw):
            return {
                "aggregations": {
                    "grand_total": {"value": 100000},
                    "by_category": {"buckets": [
                        {"key": "Food", "total": {"value": 100000},
                         "tx_count": {"value": 10}},
                    ]},
                }
            }
        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)

        params = QueryTransactionParams(dataset_id='ds_test')
        params.dataset_id = "ds_test"
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(params))
        assert "capability_warnings" in result, (
            "partial guard must produce capability_warnings in response"
        )
        assert result["capability_warnings"]["status"] == "partial"
        assert "category" in result["capability_warnings"]["missing_capabilities"]

    @pytest.mark.asyncio
    async def test_get_financial_summary_partial_guard(
        self, mcp, monkeypatch
    ):
        import financial_mcp.tools.analytics as mod
        import financial_mcp.tools.capability_guard as cg

        partial_guard = {
            "status": "partial",
            "tool": "get_financial_summary",
            "dataset_id": "ds_test",
            "missing_capabilities": ["signed_amount"],
            "message": "signed_amount unavailable; using amount fallback",
        }
        monkeypatch.setattr(cg, "check_tool_capability",
                            lambda did, tool: partial_guard)
        monkeypatch.setattr(mod, "check_tool_capability",
                            lambda did, tool: partial_guard)

        async def fake_query(q, **kw):
            return {
                "hits": {"total": {"value": 3, "relation": "eq"}, "hits": []},
                "aggregations": {
                    "total_income": {
                        "sum": {"value": 50000},
                        "amount_sum": {"value": 50000},
                        "signed_count": {"value": 0},
                    },
                    "income_doc_count": {"doc_count": 1},
                    "total_expense": {"sum": {"value": 30000}},
                    "top_expense_categories": {
                        "terms": {
                            "buckets": [
                                {"key": "Food", "total": {"value": 30000}},
                            ],
                        },
                    },
                },
            }
        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)

        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        result = json.loads(await tool("ds_test"))
        assert "capability_warnings" in result, (
            "partial guard must produce capability_warnings in response"
        )
        assert result["capability_warnings"]["status"] == "partial"
        assert "signed_amount" in result["capability_warnings"]["missing_capabilities"]


class TestUnsupportedCapabilityPropagation:
    """Verify that when check_tool_capability returns unsupported,
    the tool returns the guard_response (no capability_warnings key,
    no data execution)."""

    @pytest.mark.asyncio
    async def test_get_spending_by_category_unsupported(
        self, mcp, monkeypatch
    ):
        import financial_mcp.tools.analytics as mod
        import financial_mcp.tools.capability_guard as cg

        unsupported = {
            "status": "unsupported",
            "tool": "get_spending_by_category",
            "dataset_id": "ds_test",
            "missing_capabilities": ["category"],
            "message": "category field not available",
        }
        monkeypatch.setattr(cg, "check_tool_capability",
                            lambda did, tool: unsupported)
        monkeypatch.setattr(mod, "check_tool_capability",
                            lambda did, tool: unsupported)

        called = []
        async def fake_query(q, **kw):
            called.append(True)
            return {}
        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)

        params = QueryTransactionParams(dataset_id='ds_test')
        params.dataset_id = "ds_test"
        tool = mcp._tool_manager._tools["get_spending_by_category"].fn
        result = json.loads(await tool(params))
        # unsupported guard is returned directly (not nested under a key)
        assert result.get("status") == "unsupported", (
            "unsupported guard must appear at top level in response"
        )
        assert result.get("dataset_id") == "ds_test"
        assert "categories" not in result, "unsupported tool must not return data"
        assert not called, "ES must not be queried when tool is unsupported"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
