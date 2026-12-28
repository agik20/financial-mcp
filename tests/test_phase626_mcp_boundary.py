"""Phase 6.2.6 — MCP error boundary verification.

Exercises the *registered* FastMCP server (``financial_mcp.server.mcp``)
through its in-process protocol invocation methods:

- ``await mcp.call_tool(name, arguments)`` for tools
- ``await mcp.get_prompt(name, arguments)`` for prompts

AC01 list_datasets via MCP returns the registry
AC02 corrupted profile → MCP-visible error, no partial list, server recovers
AC03 corrupted profile distinguishable from dataset-not-found
AC04 Pydantic-invalid persisted profile → MCP error, not success
AC05 server instance keeps working after an MCP error
AC06 monthly_report prompt: healthy → prompt, corrupted → error
"""
from tests.dataset_fixture import persist_dataset_fixture

import json
import sqlite3

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.exceptions import McpError

import financial_mcp.server as srv
import financial_mcp.tools.capability_guard as cg
import financial_mcp.tools.datasets as tds
from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import CapabilityStatus
from tests.profile_factory import make_profile


def _manager_for(tmp_path, monkeypatch) -> DatasetManager:
    mgr = DatasetManager(db_path=str(tmp_path / "phase626.sqlite3"))
    monkeypatch.setattr(tds, "_manager", lambda: mgr)
    monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
    return mgr


def _healthy_dataset(mgr: DatasetManager, name="healthy") -> str:
    ds = mgr.create_dataset(name=name, source_filename="x.csv", currency="IDR")
    prof = make_profile(
        ds.dataset_id,
        tools={
            "query_transactions": CapabilityStatus(status="supported"),
            "get_spending_by_category": CapabilityStatus(status="supported"),
            "get_financial_summary": CapabilityStatus(status="supported"),
        },
        prompts={"monthly_report": CapabilityStatus(status="supported")},
        transaction_month_coverage=["2025-01"],
        coverage_computed=True,
    )
    fresh = mgr.get_dataset(ds.dataset_id)
    fresh.capability_profile = prof
    persist_dataset_fixture(mgr.repo, fresh)
    return ds.dataset_id


def _corrupt(tmp_path, dataset_id: str, raw: str) -> None:
    conn = sqlite3.connect(str(tmp_path / "phase626.sqlite3"))
    try:
        conn.execute(
            "UPDATE datasets SET capability_profile = ? WHERE dataset_id = ?",
            (raw, dataset_id),
        )
        conn.commit()
    finally:
        conn.close()


def _tool_text(result) -> str:
    """Extract the text payload from an MCP call_tool result."""
    content = result[0] if isinstance(result, tuple) else result
    return content[0].text if content else ""


class TestMcpToolBoundary:
    """AC01–AC05 through the registered FastMCP tool interface."""

    @pytest.mark.asyncio
    async def test_list_datasets_via_mcp(self, tmp_path, monkeypatch):
        mgr = _manager_for(tmp_path, monkeypatch)
        ds_id = _healthy_dataset(mgr)

        result = await srv.mcp.call_tool("list_datasets", {})
        payload = json.loads(_tool_text(result))
        assert payload["count"] == 1
        assert payload["datasets"][0]["dataset_id"] == ds_id

    @pytest.mark.asyncio
    async def test_list_datasets_corrupted_profile_errors(self, tmp_path, monkeypatch):
        mgr = _manager_for(tmp_path, monkeypatch)
        good_id = _healthy_dataset(mgr, name="good")
        bad_id = _healthy_dataset(mgr, name="bad")
        _corrupt(tmp_path, bad_id, "{broken json")

        with pytest.raises(ToolError) as exc_info:
            await srv.mcp.call_tool("list_datasets", {})
        msg = str(exc_info.value)
        assert bad_id in msg
        assert "capability profile" in msg
        assert "not found" not in msg

        # AC05: the same server instance still serves healthy calls.
        result = await srv.mcp.call_tool(
            "get_dataset_info", {"dataset_id": good_id},
        )
        payload = json.loads(_tool_text(result))
        assert payload["dataset"]["dataset_id"] == good_id

    @pytest.mark.asyncio
    async def test_get_dataset_info_corrupted_vs_missing(self, tmp_path, monkeypatch):
        mgr = _manager_for(tmp_path, monkeypatch)
        bad_id = _healthy_dataset(mgr, name="bad")
        _corrupt(tmp_path, bad_id, "{broken json")

        with pytest.raises(ToolError) as exc_info:
            await srv.mcp.call_tool("get_dataset_info", {"dataset_id": bad_id})
        assert bad_id in str(exc_info.value)
        assert "capability profile" in str(exc_info.value)

        result = await srv.mcp.call_tool(
            "get_dataset_info", {"dataset_id": "ds_missing"},
        )
        payload = json.loads(_tool_text(result))
        assert "not found" in payload["error"]
        assert "dataset" not in payload

    @pytest.mark.asyncio
    async def test_get_dataset_capabilities_corrupted_vs_missing(
        self, tmp_path, monkeypatch,
    ):
        mgr = _manager_for(tmp_path, monkeypatch)
        bad_id = _healthy_dataset(mgr, name="bad")
        _corrupt(tmp_path, bad_id, "{broken json")

        with pytest.raises(ToolError) as exc_info:
            await srv.mcp.call_tool(
                "get_dataset_capabilities", {"dataset_id": bad_id},
            )
        assert bad_id in str(exc_info.value)
        assert "capability profile" in str(exc_info.value)

        result = await srv.mcp.call_tool(
            "get_dataset_capabilities", {"dataset_id": "ds_missing"},
        )
        payload = json.loads(_tool_text(result))
        assert "not found" in payload["error"]
        assert "available_fields" not in payload

    @pytest.mark.asyncio
    async def test_pydantic_invalid_profile_errors(self, tmp_path, monkeypatch):
        mgr = _manager_for(tmp_path, monkeypatch)
        bad_id = _healthy_dataset(mgr, name="bad")
        invalid = {
            "dataset_id": bad_id,
            "available_fields": ["transaction_date", "amount"],
            "missing_fields": ["amount"],
        }
        _corrupt(tmp_path, bad_id, json.dumps(invalid))

        with pytest.raises(ToolError) as exc_info:
            await srv.mcp.call_tool(
                "get_dataset_capabilities", {"dataset_id": bad_id},
            )
        msg = str(exc_info.value)
        assert bad_id in msg
        assert "validation failed" in msg

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("column", "value", "metadata_field"),
        [
            ("capability_profile", "{broken", "capability_profile"),
            ("locale", "xx_XX", "locale"),
        ],
    )
    async def test_financial_tool_serializes_corrupt_metadata_without_es(
        self, tmp_path, monkeypatch, column, value, metadata_field,
    ):
        mgr = _manager_for(tmp_path, monkeypatch)
        bad_id = _healthy_dataset(mgr, name="query-corrupt")
        conn = sqlite3.connect(str(tmp_path / "phase626.sqlite3"))
        try:
            conn.execute(
                f"UPDATE datasets SET {column} = ? WHERE dataset_id = ?",
                (value, bad_id),
            )
            conn.commit()
        finally:
            conn.close()

        import financial_mcp.tools.analytics as analytics

        async def unexpected_es(*_args, **_kwargs):
            raise AssertionError("corrupt metadata must stop before Elasticsearch")

        monkeypatch.setattr(analytics, "query_elasticsearch", unexpected_es)
        tool = srv.mcp._tool_manager._tools["get_financial_summary"].fn
        payload = json.loads(await tool(bad_id))
        assert payload["error"] == "dataset_metadata_corrupt"
        assert payload["metadata_error"] is True
        assert payload["metadata_field"] == metadata_field
        assert payload["dataset_id"] == bad_id
        assert "validation failed" not in json.dumps(payload)


class TestMcpPromptBoundary:
    """AC06 through the registered FastMCP prompt interface."""

    @pytest.mark.asyncio
    async def test_monthly_report_healthy_prompt(self, tmp_path, monkeypatch):
        mgr = _manager_for(tmp_path, monkeypatch)
        ds_id = _healthy_dataset(mgr)

        result = await srv.mcp.get_prompt(
            "monthly_report", {"month": "2025-01", "dataset_id": ds_id},
        )
        text = " ".join(m.content.text for m in result.messages)
        assert "2025-01" in text
        assert "PERINGATAN" not in text

    @pytest.mark.asyncio
    async def test_monthly_report_corrupted_profile_errors(self, tmp_path, monkeypatch):
        mgr = _manager_for(tmp_path, monkeypatch)
        bad_id = _healthy_dataset(mgr, name="bad")
        _corrupt(tmp_path, bad_id, "{broken json")

        with pytest.raises(McpError) as exc_info:
            await srv.mcp.get_prompt(
                "monthly_report", {"month": "2025-01", "dataset_id": bad_id},
            )
        msg = str(exc_info.value)
        assert bad_id in msg
        assert "capability profile" in msg
        assert "2025-01" not in msg

        # AC05: healthy prompt still renders on the same server instance.
        good_id = _healthy_dataset(mgr, name="good")
        result = await srv.mcp.get_prompt(
            "monthly_report", {"month": "2025-01", "dataset_id": good_id},
        )
        assert "2025-01" in " ".join(m.content.text for m in result.messages)
