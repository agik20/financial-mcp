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
from mcp.types import CallToolResult, ErrorData
from mcp.shared.exceptions import McpError

import financial_mcp.server as srv
import financial_mcp.tools.capability_guard as cg
import financial_mcp.tools.datasets as tds
from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import CapabilityStatus
from financial_mcp.datasets.repository import CorruptCapabilityProfileError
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


def _corrupt(
    tmp_path, dataset_id: str, raw: str,
    column: str = "capability_profile",
) -> None:
    allowed = {
        "capability_profile",
        "locale",
        "column_mapping",
        "value_type_hints",
    }
    if column not in allowed:
        raise ValueError(f"unsupported test column: {column}")
    conn = sqlite3.connect(str(tmp_path / "phase626.sqlite3"))
    try:
        conn.execute(
            f"UPDATE datasets SET {column} = ? WHERE dataset_id = ?",
            (raw, dataset_id),
        )
        conn.commit()
    finally:
        conn.close()


def _tool_text(result) -> str:
    """Extract the text payload from an MCP call_tool result."""
    if isinstance(result, CallToolResult):
        return result.content[0].text if result.content else ""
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
    @pytest.mark.parametrize(
        ("column", "raw"),
        [
            ("capability_profile", "{broken json"),
            ("locale", "xx_XX"),
            ("column_mapping", "{broken json"),
            ("value_type_hints", "{broken json"),
        ],
    )
    async def test_list_datasets_isolates_corrupt_profile_and_keeps_healthy_rows(
        self, tmp_path, monkeypatch, column, raw,
    ):
        mgr = _manager_for(tmp_path, monkeypatch)
        good_id = _healthy_dataset(mgr, name="good")
        bad_id = _healthy_dataset(mgr, name="bad")
        _corrupt(tmp_path, bad_id, raw, column)

        result = await srv.mcp.call_tool("list_datasets", {})
        assert not isinstance(result, CallToolResult) or not result.isError
        payload = json.loads(_tool_text(result))
        assert payload["count"] == 1
        assert payload["datasets"][0]["dataset_id"] == good_id
        assert payload["metadata_errors"][0]["dataset_id"] == bad_id
        assert payload["metadata_errors"][0]["metadata_field"] == column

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

        corrupt = await srv.mcp.call_tool(
            "get_dataset_info", {"dataset_id": bad_id},
        )
        assert isinstance(corrupt, CallToolResult)
        assert corrupt.isError is True
        assert corrupt.structuredContent["error"] == "dataset_metadata_corrupt"
        assert corrupt.structuredContent["dataset_id"] == bad_id
        assert corrupt.structuredContent["metadata_field"] == "capability_profile"

        result = await srv.mcp.call_tool(
            "get_dataset_info", {"dataset_id": "ds_missing"},
        )
        assert isinstance(result, CallToolResult)
        assert result.isError is True
        payload = result.structuredContent
        assert "not found" in payload["error"]
        assert "dataset" not in payload

    @pytest.mark.asyncio
    async def test_get_dataset_capabilities_corrupted_vs_missing(
        self, tmp_path, monkeypatch,
    ):
        mgr = _manager_for(tmp_path, monkeypatch)
        bad_id = _healthy_dataset(mgr, name="bad")
        _corrupt(tmp_path, bad_id, "{broken json")

        corrupt = await srv.mcp.call_tool(
            "get_dataset_capabilities", {"dataset_id": bad_id},
        )
        assert isinstance(corrupt, CallToolResult)
        assert corrupt.isError is True
        assert corrupt.structuredContent["dataset_id"] == bad_id
        assert corrupt.structuredContent["metadata_field"] == "capability_profile"

        result = await srv.mcp.call_tool(
            "get_dataset_capabilities", {"dataset_id": "ds_missing"},
        )
        assert isinstance(result, CallToolResult)
        assert result.isError is True
        payload = result.structuredContent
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

        result = await srv.mcp.call_tool(
            "get_dataset_capabilities", {"dataset_id": bad_id},
        )
        assert isinstance(result, CallToolResult)
        assert result.isError is True
        assert result.structuredContent["dataset_id"] == bad_id
        assert result.structuredContent["metadata_field"] == "capability_profile"
        assert "validation failed" not in json.dumps(result.structuredContent)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("column", "value", "metadata_field"),
        [
            ("capability_profile", "{broken", "capability_profile"),
            ("locale", "xx_XX", "locale"),
            ("column_mapping", "{broken", "column_mapping"),
            ("value_type_hints", "{broken", "value_type_hints"),
        ],
    )
    async def test_financial_tool_serializes_corrupt_metadata_without_es(
        self, tmp_path, monkeypatch, column, value, metadata_field,
    ):
        mgr = _manager_for(tmp_path, monkeypatch)
        bad_id = _healthy_dataset(mgr, name="query-corrupt")
        _corrupt(tmp_path, bad_id, value, column)

        import financial_mcp.tools.analytics as analytics

        async def unexpected_es(*_args, **_kwargs):
            raise AssertionError("corrupt metadata must stop before Elasticsearch")

        monkeypatch.setattr(analytics, "query_elasticsearch", unexpected_es)
        tool = srv.mcp._tool_manager._tools["get_financial_summary"].fn
        result = await tool(bad_id)
        assert isinstance(result, CallToolResult)
        assert result.isError is True
        payload = result.structuredContent
        assert payload["error"] == "dataset_metadata_corrupt"
        assert payload["metadata_error"] is True
        assert payload["metadata_field"] == metadata_field
        assert payload["dataset_id"] == bad_id
        assert "validation failed" not in json.dumps(payload)


class TestMcpPromptBoundary:
    """AC06 through the registered FastMCP prompt interface."""

    def test_metadata_error_survives_fastmcp_exception_wrapping(self):
        original = srv._prompt_metadata_error(
            CorruptCapabilityProfileError(
                "ds_private", "validation failed (private validator details)",
            ),
        )

        def prompt_render():
            try:
                raise original
            except Exception as exc:
                raise ValueError(f"Error rendering prompt monthly_report: {exc}")

        try:
            try:
                prompt_render()
            except Exception as exc:
                raise ValueError(str(exc))
        except ValueError as wrapped:
            recovered = srv._find_metadata_error(wrapped)

        assert recovered is original
        assert original.error.code == -32603
        assert original.error.data["error"] == "dataset_metadata_corrupt"
        assert original.error.data["dataset_id"] == "ds_private"
        assert "private validator details" not in original.error.message

        unrelated = McpError(ErrorData(
            code=-32603,
            message="unrelated error",
            data={
                "error": "dataset_metadata_corrupt",
                "metadata_error": True,
                "dataset_id": "ds_other",
                "metadata_field": "capability_profile",
                "message": "safe message",
                "private_detail": "must not be forwarded",
            },
        ))
        assert srv._find_metadata_error(unrelated) is None
        assert srv._find_metadata_error(ValueError("unrelated prompt failure")) is None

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
    @pytest.mark.parametrize(
        ("column", "raw"),
        [
            ("capability_profile", "{broken json"),
            ("column_mapping", "{broken json"),
            ("value_type_hints", "{broken json"),
        ],
    )
    async def test_monthly_report_corrupted_metadata_errors(
        self, tmp_path, monkeypatch, column, raw,
    ):
        mgr = _manager_for(tmp_path, monkeypatch)
        bad_id = _healthy_dataset(mgr, name="bad")
        _corrupt(tmp_path, bad_id, raw, column)

        prompt = srv.mcp._prompt_manager.get_prompt("monthly_report")
        with pytest.raises(McpError) as direct_error:
            prompt.fn(month="2025-01", dataset_id=bad_id)
        assert bad_id in str(direct_error.value)

        with pytest.raises(McpError) as exc_info:
            await srv.mcp.get_prompt(
                "monthly_report", {"month": "2025-01", "dataset_id": bad_id},
            )
        error = exc_info.value.error
        msg = error.message
        assert error.code == -32603
        assert error.data["error"] == "dataset_metadata_corrupt"
        assert error.data["metadata_field"] == column
        assert bad_id in msg
        assert "dataset_metadata_corrupt" in msg
        assert "2025-01" not in msg

        # AC05: healthy prompt still renders on the same server instance.
        good_id = _healthy_dataset(mgr, name="good")
        result = await srv.mcp.get_prompt(
            "monthly_report", {"month": "2025-01", "dataset_id": good_id},
        )
        assert "2025-01" in " ".join(m.content.text for m in result.messages)
