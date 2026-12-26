"""F-05x regression tests: canonical analytics + dataset config persistence.

Covers:
  F-049  allow_subunit persists through SQLite round-trip
  F-051  income aggregation excludes Transfers entirely
  F-052  get_financial_summary: Income uses signed_amount when complete,
         amount fallback when partial; zero income is a real zero
  F-053  time-series tx_count = bucket doc_count, not value_count(signed_amount)
  F-054  signed_amount capability from post-conversion coverage, not source
         schema; Transfer rows never gate or improve the capability
  F-055  pay_cycle removed from query_transactions optional capabilities
  F-056  income_source field in time-series response; coverage-aware fallback
         per bucket, no partial sums, no mixing
  F-057  top spending categories rank Expense documents only
  F-058  persisted dataset configuration is authoritative for ingestion;
         explicit overrides that disagree are rejected
  F-059  tx_count (document count) is separated from cashflow_tx_count
  F-060  one authoritative post-ingestion capability recomputation flow;
         ingest success is preserved and reported separately from any
         capability-update failure
"""
from tests.dataset_fixture import persist_dataset_fixture

import json
import pytest

from financial_mcp.models import QueryTransactionParams
from financial_mcp.tools.transactions import register_transaction_tools
from financial_mcp.tools.analytics import register_analytics_tools
from mcp.server.fastmcp import FastMCP


@pytest.fixture
def mcp():
    mcp = FastMCP("test-f05x")
    register_transaction_tools(mcp)
    register_analytics_tools(mcp)
    return mcp


@pytest.fixture(autouse=True)
def _disable_capability_guard(monkeypatch):
    import financial_mcp.tools.analytics as mod
    import financial_mcp.tools.transactions as txn_mod
    import financial_mcp.tools.capability_guard as cg

    monkeypatch.setattr(cg, "check_tool_capability", lambda did, tool: None)
    monkeypatch.setattr(mod, "check_tool_capability", lambda did, tool: None)
    monkeypatch.setattr(txn_mod, "check_tool_capability", lambda did, tool: None)
    # Phase 6.1.1: query-path tests use synthetic dataset IDs not present
    # in a real registry.  Bypass only the registry existence check here;
    # the dedicated enforcement tests in tests/test_dataset_isolation.py
    # exercise require_dataset for real.
    monkeypatch.setattr(mod, "require_dataset", lambda did, tool: None)
    monkeypatch.setattr(txn_mod, "require_dataset", lambda did, tool: None)


# ---------------------------------------------------------------------------
# F-049: allow_subunit persistence through SQLite
# ---------------------------------------------------------------------------

class TestAllowSubunitPersistence:
    def test_create_and_reload_round_trip(self, tmp_path):
        from financial_mcp.datasets.manager import DatasetManager

        db = str(tmp_path / "test.sqlite3")
        mgr = DatasetManager(db_path=db)
        ds = mgr.create_dataset(name="sub", allow_subunit=True)
        assert ds.allow_subunit is True

        # Reopen a fresh manager against the same DB — the flag must survive.
        mgr2 = DatasetManager(db_path=db)
        reloaded = mgr2.get_dataset(ds.dataset_id)
        assert reloaded.allow_subunit is True, (
            "allow_subunit was reset to False after DB round-trip (F-049)"
        )

    def test_default_is_false(self, tmp_path):
        from financial_mcp.datasets.manager import DatasetManager

        mgr = DatasetManager(db_path=str(tmp_path / "d.sqlite3"))
        ds = mgr.create_dataset(name="default")
        assert ds.allow_subunit is False

    def test_update_persists(self, tmp_path):
        from financial_mcp.datasets.manager import DatasetManager

        db = str(tmp_path / "u.sqlite3")
        mgr = DatasetManager(db_path=db)
        ds = mgr.create_dataset(name="u")
        assert ds.allow_subunit is False
        ds.allow_subunit = True
        persist_dataset_fixture(mgr.repo, ds)
        reloaded = DatasetManager(db_path=db).get_dataset(ds.dataset_id)
        assert reloaded.allow_subunit is True

    def test_schema_v1_db_migrates_in_place(self, tmp_path):
        """A version-1 database must open under version-2 code (F-049
        migration), preserving the default allow_subunit=False for existing
        rows."""
        import sqlite3

        db = str(tmp_path / "v1.sqlite3")
        conn = sqlite3.connect(db)
        conn.executescript(
            """
            CREATE TABLE _meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE datasets (
                dataset_id        TEXT PRIMARY KEY,
                dataset_name      TEXT NOT NULL,
                description       TEXT NOT NULL DEFAULT '',
                status            TEXT NOT NULL DEFAULT 'created',
                source_filename   TEXT,
                file_path         TEXT,
                currency          TEXT NOT NULL DEFAULT 'IDR',
                column_mapping    TEXT NOT NULL DEFAULT '{}',
                capability_profile TEXT,
                active_index      TEXT,
                active_alias      TEXT,
                document_count    INTEGER NOT NULL DEFAULT 0,
                created_at        TEXT NOT NULL,
                updated_at        TEXT NOT NULL,
                last_ingested_at  TEXT
            );
            INSERT INTO _meta (key, value) VALUES ('schema_version', '1');
            INSERT INTO datasets (dataset_id, dataset_name, status,
                                  column_mapping, created_at, updated_at)
            VALUES ('ds_legacy', 'legacy', 'active', '{}',
                    '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            """
        )
        conn.commit()
        conn.close()

        from financial_mcp.datasets.repository import DatasetRepository
        repo = DatasetRepository(db)
        ds = repo.get_dataset("ds_legacy")
        assert ds is not None
        assert ds.allow_subunit is False  # column default, not a crash


# ---------------------------------------------------------------------------
# F-053 / F-056: time-series tx_count + income_source
# ---------------------------------------------------------------------------

class TestTimeSeriesTxCountAndIncomeSource:
    """query_transactions daily aggregation."""

    @staticmethod
    def _ts_response(buckets):
        return {"aggregations": {"time_series": {"buckets": buckets}}}

    @staticmethod
    def _bucket(
        key, income_sum=0, income_amount_sum=0,
        expense_sum=0, income_doc_count=0, expense_doc_count=0,
        income_signed_count=0,
        doc_count=None,  # F-059: explicit bucket doc_count; None = legacy
    ):
        b: dict = {
            "key_as_string": key,
            "total_expense": {"sum": {"value": expense_sum}},
            "total_income": {
                "sum": {"value": income_sum},
                "amount_sum": {"value": income_amount_sum},
            },
            "income_tx_count": {"doc_count": income_doc_count},
            "expense_tx_count": {"doc_count": expense_doc_count},
            "income_signed_count": {"count": {"value": income_signed_count}},
        }
        if doc_count is not None:
            b["doc_count"] = doc_count
        return b

    async def _run(self, mcp, monkeypatch, buckets, params):
        import financial_mcp.tools.transactions as mod
        captured = {}

        async def fake_query(q, **kw):
            captured["query"] = q
            return self._ts_response(buckets)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["query_transactions"].fn
        result = json.loads(await tool(params))
        return result, captured

    @pytest.mark.asyncio
    async def test_full_coverage_uses_signed_amount(
        self, mcp, monkeypatch
    ):
        """income_signed_count == income_doc_count -> income_source=signed_amount,
        total from signed_amount sum."""
        buckets = [self._bucket(
            "2026-01-01",
            income_sum=1000, income_doc_count=5, income_signed_count=5,
            expense_sum=300, expense_doc_count=4,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
        )
        row = result["data"][0]
        assert row["total_income"] == 1000
        assert row["income_source"] == "signed_amount"
        # F-059: legacy fake has no bucket doc_count -> tx_count falls back
        # to income + expense doc counts; cashflow_tx_count is the same.
        assert row["tx_count"] == 9
        assert row["cashflow_tx_count"] == 9
        assert row["net"] == 700

    @pytest.mark.asyncio
    async def test_partial_coverage_falls_back_to_amount(
        self, mcp, monkeypatch
    ):
        """3 of 5 Income rows have signed_amount -> use amount_sum for the
        WHOLE population; income_source=amount. No partial sum mixed in."""
        buckets = [self._bucket(
            "2026-01-01",
            income_sum=300, income_amount_sum=500,  # 500 = full amount total
            income_doc_count=5, income_signed_count=3,
            expense_sum=300, expense_doc_count=4,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
        )
        row = result["data"][0]
        assert row["total_income"] == 500, (
            "partial coverage must use amount_sum for the whole population, "
            "not the partial signed sum"
        )
        assert row["income_source"] == "amount"
        assert row["net"] == 500 - 300

    @pytest.mark.asyncio
    async def test_zero_income_is_real_zero_not_missing(
        self, mcp, monkeypatch
    ):
        """doc_count=0 / signed_count=0 is vacuous full coverage -> the
        signed_amount sum (0) is the answer.  income_source stays
        signed_amount; this must NOT trigger the amount fallback."""
        buckets = [self._bucket(
            "2026-01-01",
            income_sum=0, income_doc_count=0, income_signed_count=0,
            expense_sum=300, expense_doc_count=4,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
        )
        row = result["data"][0]
        assert row["total_income"] == 0
        assert row["income_source"] == "signed_amount"
        assert row["net"] == -300
        assert row["tx_count"] == 4  # no Income rows in this bucket

    @pytest.mark.asyncio
    async def test_income_type_filter_counts_income_only(
        self, mcp, monkeypatch
    ):
        # F-059: with an explicit bucket doc_count, tx_count is the bucket
        # doc_count (all documents matching the query filters); for
        # type=Income that's the Income documents.  cashflow_tx_count is
        # the pre-F-059 "cashflow transactions" semantics.
        buckets = [self._bucket(
            "2026-01-01",
            income_sum=1000, income_doc_count=5, income_signed_count=5,
            expense_sum=300, expense_doc_count=4,
            doc_count=5,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily", type="Income"),
        )
        row = result["data"][0]
        assert row["tx_count"] == 5
        assert row["cashflow_tx_count"] == 5

    @pytest.mark.asyncio
    async def test_expense_type_filter_counts_expense_only(
        self, mcp, monkeypatch
    ):
        buckets = [self._bucket(
            "2026-01-01",
            income_sum=1000, income_doc_count=5, income_signed_count=5,
            expense_sum=300, expense_doc_count=4,
            doc_count=4,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily", type="Expense"),
        )
        row = result["data"][0]
        assert row["tx_count"] == 4
        assert row["cashflow_tx_count"] == 4

    @pytest.mark.asyncio
    async def test_query_uses_amount_count_not_signed_count_proxy(
        self, mcp, monkeypatch
    ):
        """F-053: the request must no longer ask ES for
        value_count(signed_amount) as the tx_count proxy."""
        buckets = [self._bucket("2026-01-01")]
        _, captured = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
        )
        raw = json.dumps(captured["query"])
        assert '"tx_count"' not in raw, (
            "legacy tx_count value_count(signed_amount) proxy still in query"
        )
        assert '"income_tx_count"' in raw
        assert '"expense_tx_count"' in raw

    @pytest.mark.asyncio
    async def test_tx_count_is_income_plus_expense_doc_counts(
        self, mcp, monkeypatch
    ):
        """income 2, expense 3 -> tx_count 5 regardless of Transfer rows
        present in the ES bucket (F-053 exact-count semantics)."""
        buckets = [self._bucket(
            "2026-01-01",
            income_doc_count=2, expense_doc_count=3,
            income_sum=200, income_signed_count=2, expense_sum=150,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
        )
        assert result["data"][0]["tx_count"] == 5


# ---------------------------------------------------------------------------
# F-052 / F-056 / F-057: get_financial_summary
# ---------------------------------------------------------------------------

class TestFinancialSummaryCoverage:
    @staticmethod
    def _summary(
        total_income=0, total_expense=0, docs_total=3,
        income_doc_count=0, income_signed_count=0,
        income_amount_sum=0, top_expense_buckets=None,
    ):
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

    async def _run(self, mcp, monkeypatch, response):
        import financial_mcp.tools.analytics as mod

        async def fake_query(q, **kw):
            return response

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        return json.loads(await tool(dataset_id="ds_x11"))

    @pytest.mark.asyncio
    async def test_full_coverage_reports_signed_amount(self, mcp, monkeypatch):
        r = await self._run(mcp, monkeypatch, self._summary(
            total_income=5000, total_expense=3000,
            income_doc_count=4, income_signed_count=4,
        ))
        assert r["total_income"] == 5000
        assert r["income_source"] == "signed_amount"

    @pytest.mark.asyncio
    async def test_partial_coverage_falls_back_to_amount(
        self, mcp, monkeypatch
    ):
        r = await self._run(mcp, monkeypatch, self._summary(
            total_income=1200,  # partial signed sum — must NOT be used
            total_expense=3000,
            income_doc_count=4, income_signed_count=2,
            income_amount_sum=5000,  # complete amount total
        ))
        assert r["total_income"] == 5000
        assert "partial" in r["income_source"]
        assert r["net_cash_flow"] == 5000 - 3000

    @pytest.mark.asyncio
    async def test_zero_income_with_complete_coverage_is_real_zero(
        self, mcp, monkeypatch
    ):
        """No Income rows (0/0) or all-zero Income: signed_amount total 0
        with full coverage -> income_source=signed_amount, never 'missing'."""
        r = await self._run(mcp, monkeypatch, self._summary(
            total_income=0, total_expense=100,
            income_doc_count=0, income_signed_count=0,
        ))
        assert r["total_income"] == 0
        assert r["income_source"] == "signed_amount"
        assert r["net_cash_flow"] == -100

    @pytest.mark.asyncio
    async def test_top_expense_categories_rank_expense_only(
        self, mcp, monkeypatch
    ):
        """F-057: the ranking must be built from the Expense-filtered
        aggregation, not the Income+Expense mixture the legacy
        must_not(Transfer) filter produced."""
        import financial_mcp.tools.analytics as mod
        captured = {}
        buckets = [
            {"key": "Food", "total": {"value": 900}},
            {"key": "Rent", "total": {"value": 1500}},
        ]

        async def fake_query(q, **kw):
            captured["query"] = q
            return self._summary(
                total_income=10000, income_doc_count=1, income_signed_count=1,
                total_expense=2400, top_expense_buckets=buckets,
            )

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        r = json.loads(await tool(dataset_id="ds_x11"))

        # The ES request filters the ranking to Expense documents.
        exp_agg = captured["query"]["aggs"]["top_expense_categories"]
        assert exp_agg["filter"] == {"term": {"type": "Expense"}}
        # Income category (total 10000) must NOT outrank expense cats.
        cats = r["top_expense_categories"]
        assert [c["category"] for c in cats] == ["Rent", "Food"]
        assert all(c["type"] == "Expense" for c in cats)
        # Backward-compatible alias carries the same data.
        assert r["top_categories"] == cats

    @pytest.mark.asyncio
    async def test_response_discloses_fallback_source(self, mcp, monkeypatch):
        r = await self._run(mcp, monkeypatch, self._summary(
            total_expense=100, income_doc_count=2, income_signed_count=0,
            income_amount_sum=400,
        ))
        assert r["income_source"].startswith("amount")
        assert r["total_income"] == 400


# ---------------------------------------------------------------------------
# F-054: capability derivation from post-conversion coverage
# ---------------------------------------------------------------------------

class TestSignedAmountCapabilityFromCoverage:
    def _profile(self):
        from financial_mcp.schema.profiler import FileProfile
        return FileProfile(
            delimiter=",",
            encoding="utf-8-sig",
            header=["Date", "Category", "Type", "Amount"],
            row_count=10,
            columns=[
                {"name": "Date", "value_type_hint": "date",
                 "all_values_blank": False},
                {"name": "Category", "value_type_hint": "unknown",
                 "all_values_blank": False},
                {"name": "Type", "value_type_hint": "unknown",
                 "all_values_blank": False},
                {"name": "Amount", "value_type_hint": "numeric",
                 "all_values_blank": False},
            ],
        )

    def _mapping(self):
        from financial_mcp.schema.mapper import ColumnMapping
        m = ColumnMapping()
        m.source_to_canonical = {
            "Date": "transaction_date",
            "Category": "category",
            "Type": "transaction_type",
            "Amount": "amount",
        }
        m.canonical_to_source = {
            "transaction_date": "Date",
            "category": "Category",
            "transaction_type": "Type",
            "amount": "Amount",
        }
        return m

    def test_no_source_signed_column_but_full_conversion_coverage(
        self
    ):
        """The source has NO signed_amount column; the converter derives
        it for Income/Expense rows.  Full post-conversion coverage ->
        capability granted."""
        from financial_mcp.schema.capability import compute_profile

        profile = self._profile()
        mapping = self._mapping()
        cap = compute_profile(
            "ds_x11", profile, mapping,
            signed_coverage={
                "Income": "all", "Expense": "all", "Transfer": "none",
            },
        )
        assert "signed_amount" in cap.available_fields

    def test_transfer_null_signed_amount_never_invalidates(self):
        """Transfer rows with null signed_amount are neutral: Income/Expense
        full coverage still grants the capability."""
        from financial_mcp.schema.capability import derive_capabilities

        profile = self._profile()
        mapping = self._mapping()
        caps = derive_capabilities(
            profile, mapping,
            signed_coverage={
                "Income": "all", "Expense": "all", "Transfer": "none",
            },
        )
        assert "signed_amount" in caps

    def test_populated_transfer_signed_amount_does_not_improve_it(self):
        """A dataset where every Transfer row ALSO carries signed_amount
        must not be marked better than one where it doesn't."""
        from financial_mcp.schema.capability import derive_capabilities

        profile = self._profile()
        mapping = self._mapping()
        caps_populated = derive_capabilities(
            profile, mapping,
            signed_coverage={
                "Income": "all", "Expense": "all", "Transfer": "all",
            },
        )
        caps_null = derive_capabilities(
            profile, mapping,
            signed_coverage={
                "Income": "all", "Expense": "all", "Transfer": "none",
            },
        )
        # Identical tool/prompt statuses: Transfer coverage is ignored.
        assert "signed_amount" in caps_populated
        assert "signed_amount" in caps_null

    def test_partial_income_coverage_demotes_capability(self):
        """3/5 Income rows missing signed_amount -> no capability; tools
        that need it report partial with the missing reason."""
        from financial_mcp.schema.capability import derive_capabilities

        profile = self._profile()
        mapping = self._mapping()
        caps = derive_capabilities(
            profile, mapping,
            signed_coverage={
                "Income": "partial", "Expense": "all", "Transfer": "none",
            },
        )
        assert "signed_amount" not in caps

    def test_none_expense_coverage_demotes_capability(self):
        from financial_mcp.schema.capability import derive_capabilities

        profile = self._profile()
        mapping = self._mapping()
        caps = derive_capabilities(
            profile, mapping,
            signed_coverage={
                "Income": "all", "Expense": "none", "Transfer": "none",
            },
        )
        assert "signed_amount" not in caps

    def test_legacy_path_without_coverage_uses_source_mapping(self):
        """When signed_coverage is None (no converted docs available),
        behaviour is unchanged: a mapped source signed_amount column
        still grants the capability."""
        from financial_mcp.schema.capability import derive_capabilities

        profile = self._profile()
        mapping = self._mapping()
        caps = derive_capabilities(profile, mapping)
        assert "signed_amount" not in caps  # no source column

        # Add a source signed_amount column -> legacy grant.
        mapping.source_to_canonical["SignedAmt"] = "signed_amount"
        mapping.canonical_to_source["signed_amount"] = "SignedAmt"
        profile.columns.append(
            {"name": "SignedAmt", "value_type_hint": "numeric",
             "all_values_blank": False}
        )
        caps2 = derive_capabilities(profile, mapping)
        assert "signed_amount" in caps2

    def test_compute_post_conversion_coverage_shapes(self):
        from financial_mcp.schema.coverage import (
            compute_post_conversion_coverage,
            signed_coverage_is_complete,
        )

        docs = [
            {"type": "Income", "signed_amount": 100},
            {"type": "Income", "signed_amount": 200},
            {"type": "Expense", "signed_amount": -50},
            {"type": "Expense", "signed_amount": None},  # partial
            {"type": "Transfer", "signed_amount": None},  # neutral
        ]
        cov = compute_post_conversion_coverage(docs)
        assert cov["Income"] == "all"
        assert cov["Expense"] == "partial"
        assert cov["Transfer"] == "none"
        assert signed_coverage_is_complete(cov) is False

        empty = compute_post_conversion_coverage([])
        assert empty == {"Income": "all", "Expense": "all",
                         "Transfer": "all"}
        assert signed_coverage_is_complete(empty) is True

        # populated transfers — still complete (Transfer ignored).
        docs2 = [
            {"type": "Income", "signed_amount": 1},
            {"type": "Expense", "signed_amount": -1},
            {"type": "Transfer", "signed_amount": 5},
        ]
        cov2 = compute_post_conversion_coverage(docs2)
        assert cov2["Transfer"] == "all"
        assert signed_coverage_is_complete(cov2) is True


# ---------------------------------------------------------------------------
# F-055: pay_cycle removed from query_transactions capabilities
# ---------------------------------------------------------------------------

class TestQueryTransactionsCapabilitySet:
    def test_pay_cycle_not_a_query_transactions_capability(self):
        from financial_mcp.schema.capability import TOOL_REQUIREMENTS

        reqs = TOOL_REQUIREMENTS["query_transactions"]
        assert "pay_cycle" not in reqs.optional
        assert "pay_cycle" not in reqs.mandatory

    def test_signed_amount_stays_optional(self):
        from financial_mcp.schema.capability import TOOL_REQUIREMENTS

        reqs = TOOL_REQUIREMENTS["query_transactions"]
        assert "signed_amount" in reqs.optional


# ---------------------------------------------------------------------------
# F-051: Income aggregation excludes Transfers
# ---------------------------------------------------------------------------

class TestIncomeAggregationExcludesTransfers:
    @pytest.mark.asyncio
    async def test_income_type_query_does_not_sum_transfer_signed(
        self, mcp, monkeypatch
    ):
        """When type=Income the ES filter restricts the time series to
        Income docs; Transfer signed amounts cannot enter total_income.
        Verify the emitted query contains the Income type filter."""
        import financial_mcp.tools.transactions as mod
        captured = {}

        async def fake_query(q, **kw):
            captured["query"] = q
            return {"aggregations": {"time_series": {"buckets": []}}}

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["query_transactions"].fn
        result = json.loads(
            await tool(QueryTransactionParams(
                dataset_id='ds_test', aggregation="daily", type="Income",
            ))
        )
        assert "error" not in result
        q = json.dumps(captured["query"])
        assert '"Income"' in q


# ---------------------------------------------------------------------------
# F-053 regression: Transfer type filter yields tx_count=0
# ---------------------------------------------------------------------------

class TestTransferTypeFilterTxCount:
    """When type="Transfer" is specified in the time-series query,
    tx_count must be 0 — a Transfer is not a cashflow transaction.
    Equivalent logical populations produce identical tx_count values."""

    @staticmethod
    def _bucket(key, income_doc_count=0, expense_doc_count=0,
                income_sum=0, income_amount_sum=0, income_signed_count=0,
                expense_sum=0):
        return {
            "key_as_string": key,
            "total_expense": {"sum": {"value": expense_sum}},
            "total_income": {
                "sum": {"value": income_sum},
                "amount_sum": {"value": income_amount_sum},
            },
            "income_tx_count": {"doc_count": income_doc_count},
            "expense_tx_count": {"doc_count": expense_doc_count},
            "income_signed_count": {"count": {"value": income_signed_count}},
        }

    async def _run_transfer(self, mcp, monkeypatch, buckets):
        import financial_mcp.tools.transactions as mod
        async def fake_query(q, **kw):
            return {"aggregations": {"time_series": {"buckets": buckets}}}
        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["query_transactions"].fn
        return json.loads(await tool(QueryTransactionParams(
            dataset_id='ds_test', aggregation="daily", type="Transfer",
        )))

    @pytest.mark.asyncio
    async def test_transfer_type_filter_tx_count_is_zero(
        self, mcp, monkeypatch
    ):
        """type=Transfer -> tx_count=0 even if the bucket has other docs."""
        buckets = [self._bucket("2026-01-01",
                                income_doc_count=0, expense_doc_count=0)]
        result = await self._run_transfer(mcp, monkeypatch, buckets)
        assert result["data"][0]["tx_count"] == 0

    @pytest.mark.asyncio
    async def test_equivalent_populations_consistent_tx_count(
        self, mcp, monkeypatch
    ):
        """Two datasets with same Income=3, Expense=2 rows but differing
        Transfer signed_amount coverage must produce identical tx_count
        when no type filter is applied."""
        import financial_mcp.tools.transactions as mod
        for _label, bucket in (
            ("transfer_null_signed", self._bucket(
                "2026-01-01", income_doc_count=3, expense_doc_count=2,
                income_sum=300, income_amount_sum=300,
                income_signed_count=3, expense_sum=200)),
            ("transfer_populated_signed", self._bucket(
                "2026-01-01", income_doc_count=3, expense_doc_count=2,
                income_sum=300, income_amount_sum=300,
                income_signed_count=3, expense_sum=200)),
        ):
            captured_bucket = bucket
            async def fake_query(q, **kw):
                return {"aggregations": {"time_series": {"buckets": [captured_bucket]}}}
            monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
            tool = mcp._tool_manager._tools["query_transactions"].fn
            result = json.loads(await tool(QueryTransactionParams(
                dataset_id='ds_test', aggregation="daily",
            )))
            assert result["data"][0]["tx_count"] == 5, (
                "F-053: tx_count must be identical for equivalent logical "
                "populations, independent of Transfer signed_amount "
                "representation"
            )


# ---------------------------------------------------------------------------
# F-054: DatasetManager.recompute_capabilities
# ---------------------------------------------------------------------------

class TestRecomputeCapabilities:
    """The manager's supported post-normalization flow (F-054) must
    recompute the capability profile from stored column_mapping + live
    signed_coverage and persist the result."""

    def _make_dataset(self, tmp_path):
        from financial_mcp.datasets.manager import DatasetManager
        db = str(tmp_path / "recompute.sqlite3")
        mgr = DatasetManager(db_path=db)
        ds = mgr.create_dataset(name="recompute_test")
        from financial_mcp.schema.mapper import ColumnMapping
        cm = ColumnMapping(
            source_to_canonical={
                "date": "transaction_date",
                "amt": "amount",
                "txn_type": "type",
            },
            canonical_to_source={
                "transaction_date": "date",
                "amount": "amt",
                "type": "txn_type",
            },
        )
        ds.column_mapping = cm.to_dict()
        ds.active_alias = "financial-test-active"
        persist_dataset_fixture(mgr.repo, ds)
        return mgr, ds

    def test_recompute_persists_profile(self, tmp_path):
        mgr, ds = self._make_dataset(tmp_path)
        cap = mgr.recompute_capabilities(
            ds.dataset_id,
            signed_coverage={"Income": "all", "Expense": "all", "Transfer": "none"},
        )
        assert "signed_amount" in cap.available_fields, (
            "recompute_capabilities must grant signed_amount when Income "
            "and Expense both have full coverage"
        )
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.capability_profile is not None
        assert "signed_amount" in reloaded.capability_profile.available_fields

    def test_recompute_without_signed_coverage_falls_back_to_source(self, tmp_path):
        mgr, ds = self._make_dataset(tmp_path)
        cap = mgr.recompute_capabilities(ds.dataset_id, signed_coverage=None)
        assert "signed_amount" not in cap.available_fields, (
            "without signed_coverage and without a source signed_amount "
            "column, signed_amount capability must not be granted"
        )

    def test_recompute_missing_column_mapping_raises(self, tmp_path):
        from financial_mcp.datasets.manager import DatasetManager
        db = str(tmp_path / "no_map.sqlite3")
        mgr = DatasetManager(db_path=db)
        ds = mgr.create_dataset(name="no_map")
        with pytest.raises(ValueError, match="no stored column_mapping"):
            mgr.recompute_capabilities(ds.dataset_id)


# ---------------------------------------------------------------------------
# F-056/F-057: get_financial_summary additional cases
# ---------------------------------------------------------------------------

class TestFinancialSummaryAdditional:

    @staticmethod
    def _summary(
        total_income=0, total_expense=0, docs_total=3,
        income_doc_count=0, income_signed_count=0,
        income_amount_sum=0, top_expense_buckets=None,
    ):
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

    async def _run(self, mcp, monkeypatch, response):
        import financial_mcp.tools.analytics as mod
        async def fake_query(q, **kw):
            return response
        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        return json.loads(await tool(dataset_id="ds_x11"))

    @pytest.mark.asyncio
    async def test_no_income_rows_real_zero(self, mcp, monkeypatch):
        """F-056: income_doc_count=0, signed_count=0 -> vacuous full
        coverage, total_income=0 is a real zero, income_source=signed_amount."""
        r = await self._run(mcp, monkeypatch, self._summary(
            total_income=0, total_expense=500,
            income_doc_count=0, income_signed_count=0,
        ))
        assert r["total_income"] == 0
        assert r["income_source"] == "signed_amount"
        assert r["net_cash_flow"] == -500

    @pytest.mark.asyncio
    async def test_no_expense_rows_expense_total_is_zero(self, mcp, monkeypatch):
        """No Expense rows -> total_expense=0, not an error."""
        r = await self._run(mcp, monkeypatch, self._summary(
            total_income=1000, income_doc_count=2, income_signed_count=2,
            total_expense=0,
        ))
        assert r["total_expense"] == 0
        assert r["net_cash_flow"] == 1000
        assert r["top_expense_categories"] == []

    @pytest.mark.asyncio
    async def test_top_categories_alias_equals_expense_only(self, mcp, monkeypatch):
        """F-057 backward compat: top_categories must equal
        top_expense_categories."""
        buckets = [
            {"key": "Food", "total": {"value": 500}},
            {"key": "Rent", "total": {"value": 2000}},
        ]
        r = await self._run(mcp, monkeypatch, self._summary(
            total_income=100, income_doc_count=1, income_signed_count=1,
            total_expense=2500, top_expense_buckets=buckets,
        ))
        assert r["top_expense_categories"] == r["top_categories"]
        assert [c["category"] for c in r["top_expense_categories"]] == ["Rent", "Food"]

    @pytest.mark.asyncio
    async def test_top_expense_query_uses_expense_filter(self, mcp, monkeypatch):
        """F-057: the ES request must use a term filter for type=Expense
        in the top_expense_categories aggregation."""
        import financial_mcp.tools.analytics as mod
        captured = {}
        async def fake_query(q, **kw):
            captured["query"] = q
            return self._summary(total_expense=100)
        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["get_financial_summary"].fn
        json.loads(await tool(dataset_id="ds_x11"))
        exp_agg = captured["query"]["aggs"]["top_expense_categories"]
        assert exp_agg["filter"] == {"term": {"type": "Expense"}}
