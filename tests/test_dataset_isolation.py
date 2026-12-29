"""Phase 6.1.1 regression tests — dataset isolation enforcement.

These tests exercise :func:`require_dataset` through the real tool code
paths (no bypass fixture) against a real temp SQLite registry, and prove
that invalid dataset requests never reach Elasticsearch.
"""
from tests.dataset_fixture import persist_dataset_fixture

import json

import pytest
from mcp.types import CallToolResult

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import DatasetStatus


def _decode_tool_result(result):
    if isinstance(result, CallToolResult):
        assert result.isError is True
        assert result.structuredContent is not None
        return result.structuredContent
    return json.loads(result)


def _make_registry(tmp_path: str) -> DatasetManager:
    mgr = DatasetManager(db_path=f"{tmp_path}/registry.sqlite3")
    mgr.create_dataset(name="A", currency="IDR")
    return mgr


class TestRequireDatasetEnforcement:
    """require_dataset rejects invalid inputs without touching ES."""

    @pytest.fixture
    def tools(self, tmp_path):
        from mcp.server.fastmcp import FastMCP
        from financial_mcp.tools.transactions import register_transaction_tools
        from financial_mcp.tools.analytics import register_analytics_tools
        mcp = FastMCP("phase611-test")
        register_transaction_tools(mcp)
        register_analytics_tools(mcp)
        return mcp

    @pytest.fixture
    def es_spied(self, monkeypatch):
        """Replace query_elasticsearch on every financial tool module with a
        spy that fails the test the moment it is called."""
        import financial_mcp.tools.transactions as txn_mod
        import financial_mcp.tools.analytics as ana_mod

        calls = {"count": 0}

        async def fail_es(*a, **kw):
            calls["count"] += 1
            raise AssertionError("Elasticsearch must not be called for invalid dataset requests")

        monkeypatch.setattr(txn_mod, "query_elasticsearch", fail_es)
        monkeypatch.setattr(ana_mod, "query_elasticsearch", fail_es)
        return calls

    def _tool(self, mcp, name):
        return mcp._tool_manager._tools[name].fn

    # -- empty / whitespace / missing dataset_id -------------------------------

    @pytest.mark.asyncio
    async def test_empty_id_rejected_get_all_transactions(self, tools, tmp_path, es_spied):
        import financial_mcp.tools.capability_guard as cg
        mgr = _make_registry(str(tmp_path))
        mgr.repo.close()

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            fn = self._tool(tools, "get_all_transactions")
            result = _decode_tool_result(await fn(""))
            assert result["error"] == "dataset_id_required"
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    @pytest.mark.asyncio
    async def test_empty_id_rejected_query_transactions(self, tools, tmp_path, es_spied):
        import financial_mcp.tools.capability_guard as cg
        from financial_mcp.models import QueryTransactionParams
        mgr = _make_registry(str(tmp_path))
        mgr.repo.close()

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            fn = self._tool(tools, "query_transactions")
            result = _decode_tool_result(await fn(QueryTransactionParams()))
            assert result["error"] == "dataset_id_required"
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    @pytest.mark.asyncio
    async def test_empty_id_rejected_get_spending_by_category(self, tools, tmp_path, es_spied):
        import financial_mcp.tools.capability_guard as cg
        from financial_mcp.models import QueryTransactionParams
        mgr = _make_registry(str(tmp_path))
        mgr.repo.close()

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            fn = self._tool(tools, "get_spending_by_category")
            result = _decode_tool_result(await fn(QueryTransactionParams()))
            assert result["error"] == "dataset_id_required"
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    @pytest.mark.asyncio
    async def test_empty_id_rejected_get_financial_summary(self, tools, tmp_path, es_spied):
        import financial_mcp.tools.capability_guard as cg
        mgr = _make_registry(str(tmp_path))
        mgr.repo.close()

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            fn = self._tool(tools, "get_financial_summary")
            result = _decode_tool_result(await fn(""))
            assert result["error"] == "dataset_id_required"
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    @pytest.mark.asyncio
    async def test_whitespace_only_id_rejected(self, tools, tmp_path, es_spied):
        import financial_mcp.tools.capability_guard as cg
        mgr = _make_registry(str(tmp_path))
        mgr.repo.close()

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            fn = self._tool(tools, "get_all_transactions")
            result = _decode_tool_result(await fn("   "))
            assert result["error"] == "dataset_id_required"
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    # -- invalid format --------------------------------------------------------

    @pytest.mark.asyncio
    async def test_invalid_format_rejected(self, tools, tmp_path, es_spied):
        import financial_mcp.tools.capability_guard as cg
        mgr = _make_registry(str(tmp_path))
        mgr.repo.close()

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            fn = self._tool(tools, "get_all_transactions")
            result = _decode_tool_result(await fn("UPPERCASE_NOT_VALID"))
            assert result["error"] == "invalid_dataset_id"
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    @pytest.mark.asyncio
    async def test_unknown_dataset_rejected(self, tools, tmp_path, es_spied):
        import financial_mcp.tools.capability_guard as cg
        mgr = _make_registry(str(tmp_path))
        mgr.repo.close()

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            fn = self._tool(tools, "get_all_transactions")
            result = _decode_tool_result(await fn("ds_nonexistent"))
            assert result["error"] == "dataset_not_found"
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    # -- deleted / non-eligible dataset --------------------------------------

    def _deleted_dataset_id(self, tmp_path):
        mgr = _make_registry(str(tmp_path))
        ds = mgr.list_datasets()[0]
        ds.status = DatasetStatus.DELETED
        persist_dataset_fixture(mgr.repo, ds)
        mgr.repo.close()
        return ds.dataset_id

    @pytest.mark.asyncio
    async def test_deleted_dataset_rejected(self, tools, tmp_path, es_spied):
        import financial_mcp.tools.capability_guard as cg
        ds_id = self._deleted_dataset_id(str(tmp_path))

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            fn = self._tool(tools, "get_all_transactions")
            result = _decode_tool_result(await fn(ds_id))
            assert result["error"] == "dataset_not_found"
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    # -- eligible dataset routing ---------------------------------------------

    @pytest.mark.asyncio
    async def test_eligible_dataset_routes_to_its_alias(self, tools, tmp_path, es_spied, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        import financial_mcp.tools.transactions as txn_mod
        from financial_mcp.es_client import dataset_alias

        mgr = _make_registry(str(tmp_path))
        ds = mgr.list_datasets()[0]
        ds.status = DatasetStatus.ACTIVE
        ds.active_index = "financial-" + ds.dataset_id + "-20250101-000000"
        ds.active_alias = dataset_alias(ds.dataset_id)
        persist_dataset_fixture(mgr.repo, ds)
        mgr.repo.close()

        captured = {}

        async def fake_es(q, alias=""):
            captured["alias"] = alias
            return {"hits": {"total": {"value": 0}, "hits": []}}

        monkeypatch.setattr(txn_mod, "query_elasticsearch", fake_es)
        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        orig_guard = txn_mod.check_tool_capability
        txn_mod.check_tool_capability = lambda did, tool: None
        try:
            fn = self._tool(tools, "get_all_transactions")
            result = _decode_tool_result(await fn(ds.dataset_id))
            assert "data" in result
            assert captured["alias"] == dataset_alias(ds.dataset_id)
        finally:
            cg._manager = orig
            txn_mod.check_tool_capability = orig_guard

    # -- mid-lifecycle dataset not eligible -----------------------------------

    @pytest.mark.asyncio
    async def test_mid_lifecycle_dataset_rejected(self, tools, tmp_path, es_spied):
        import financial_mcp.tools.capability_guard as cg
        mgr = _make_registry(str(tmp_path))
        ds = mgr.list_datasets()[0]
        ds.status = DatasetStatus.PROFILING
        persist_dataset_fixture(mgr.repo, ds)
        mgr.repo.close()

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            fn = self._tool(tools, "get_all_transactions")
            result = _decode_tool_result(await fn(ds.dataset_id))
            assert result["error"] == "dataset_not_active"
            assert result["status"] == "profiling"
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    # -- global alias never queried ------------------------------------------

    @pytest.mark.asyncio
    async def test_global_alias_never_queried_on_empty_id(self, tools, tmp_path, es_spied):
        """Empty dataset_id must never route to financial-transactions-active."""
        import financial_mcp.tools.capability_guard as cg
        mgr = _make_registry(str(tmp_path))
        mgr.repo.close()

        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        try:
            for tool_name in ("get_all_transactions", "get_financial_summary"):
                fn = self._tool(tools, tool_name)
                result = _decode_tool_result(await fn(""))
                assert result["error"] == "dataset_id_required", (tool_name, result)
            assert es_spied["count"] == 0
        finally:
            cg._manager = orig

    # -- per-call dataset isolation -------------------------------------------

    @pytest.mark.asyncio
    async def test_dataset_switching_uses_each_call_s_own_id(self, tools, tmp_path, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        import financial_mcp.tools.transactions as txn_mod
        from financial_mcp.es_client import dataset_alias

        mgr = _make_registry(str(tmp_path))
        ds = mgr.list_datasets()[0]
        ds.status = DatasetStatus.ACTIVE
        ds.active_index = "financial-" + ds.dataset_id + "-20250101-000000"
        ds.active_alias = dataset_alias(ds.dataset_id)
        persist_dataset_fixture(mgr.repo, ds)
        mgr.repo.close()

        seen = []

        async def fake_es(q, alias=""):
            seen.append(alias)
            return {"hits": {"total": {"value": 0}, "hits": []}}

        monkeypatch.setattr(txn_mod, "query_elasticsearch", fake_es)
        orig = cg._manager
        cg._manager = lambda: _make_registry(str(tmp_path))
        orig_guard = txn_mod.check_tool_capability
        txn_mod.check_tool_capability = lambda did, tool: None
        try:
            fn = self._tool(tools, "get_all_transactions")
            await fn(ds.dataset_id)
            await fn("   ")  # must be rejected, not routed
            assert seen == [dataset_alias(ds.dataset_id)]
        finally:
            cg._manager = orig
            txn_mod.check_tool_capability = orig_guard
