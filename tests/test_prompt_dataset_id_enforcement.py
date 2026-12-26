"""MCP prompt dataset_id validation through the registered FastMCP server."""

import pytest

import financial_mcp.server as server
import financial_mcp.tools.capability_guard as capability_guard
from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import CapabilityStatus
from financial_mcp.schema.capability import SOURCE_CANONICAL_ALL
from tests.dataset_fixture import persist_dataset_fixture
from tests.profile_factory import make_profile


PROMPT_ARGUMENTS = {
    "monthly_report": {"month": "2026-02"},
    "spending_analysis": {
        "start_date": "2026-02-01",
        "end_date": "2026-02-28",
    },
    "cashflow_check": {},
}

ALL_SUPPORTED_TOOLS = {
    name: CapabilityStatus(status="supported")
    for name in (
        "query_transactions",
        "get_spending_by_category",
        "get_financial_summary",
    )
}


@pytest.fixture
def manager(tmp_path, monkeypatch):
    mgr = DatasetManager(db_path=str(tmp_path / "prompt-guard.sqlite3"))
    monkeypatch.setattr(capability_guard._manager, "_inst", mgr, raising=False)
    yield mgr
    mgr.repo.close()


def _add_dataset(
    mgr: DatasetManager,
    name: str,
    tools: dict[str, CapabilityStatus] | None = None,
) -> str:
    dataset = mgr.create_dataset(name=name, source_filename="synthetic.csv")
    profile = make_profile(
        dataset.dataset_id,
        available_fields=SOURCE_CANONICAL_ALL,
        tools=tools or ALL_SUPPORTED_TOOLS,
        prompts={
            "monthly_report": CapabilityStatus(status="supported"),
            "spending_analysis": CapabilityStatus(status="supported"),
            "cashflow_check": CapabilityStatus(status="supported"),
        },
        transaction_month_coverage=["2026-01"],
        coverage_computed=True,
    )
    fresh = mgr.get_dataset(dataset.dataset_id)
    fresh.capability_profile = profile
    persist_dataset_fixture(mgr.repo, fresh)
    return dataset.dataset_id


def _prompt_text(result) -> str:
    return " ".join(message.content.text for message in result.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt_name,arguments", PROMPT_ARGUMENTS.items())
async def test_prompt_requires_dataset_id_in_fastmcp_schema(
    prompt_name, arguments,
):
    with pytest.raises(ValueError, match="dataset_id"):
        await server.mcp.get_prompt(prompt_name, arguments)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt_name,arguments", PROMPT_ARGUMENTS.items())
async def test_prompt_rejects_empty_dataset_id_through_fastmcp(
    manager, prompt_name, arguments,
):
    result = await server.mcp.get_prompt(
        prompt_name, {**arguments, "dataset_id": ""},
    )
    text = _prompt_text(result)
    assert "dataset_id must be a non-empty dataset ID" in text
    assert "Gunakan" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt_name,arguments", PROMPT_ARGUMENTS.items())
async def test_prompt_rejects_malformed_dataset_id_through_fastmcp(
    manager, prompt_name, arguments,
):
    result = await server.mcp.get_prompt(
        prompt_name, {**arguments, "dataset_id": "not-a-dataset"},
    )
    text = _prompt_text(result)
    assert "invalid dataset_id format" in text
    assert "Gunakan" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt_name,arguments", PROMPT_ARGUMENTS.items())
async def test_prompt_rejects_unknown_dataset_through_fastmcp(
    manager, prompt_name, arguments,
):
    result = await server.mcp.get_prompt(
        prompt_name, {**arguments, "dataset_id": "ds_unknown999"},
    )
    text = _prompt_text(result)
    assert "not found in the registry" in text
    assert "Gunakan" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt_name,arguments", PROMPT_ARGUMENTS.items())
async def test_prompt_accepts_valid_dataset_through_fastmcp(
    manager, prompt_name, arguments,
):
    dataset_id = _add_dataset(manager, f"valid-{prompt_name}")
    result = await server.mcp.get_prompt(
        prompt_name, {**arguments, "dataset_id": dataset_id},
    )
    text = _prompt_text(result)
    assert dataset_id in text
    assert "tidak dapat digenerate" not in text
    assert "transaction dataset" not in text.lower()


@pytest.mark.asyncio
async def test_monthly_report_keeps_branch_and_coverage_behavior(manager):
    branch_tools = {
        "query_transactions": CapabilityStatus(status="supported"),
        "get_spending_by_category": CapabilityStatus(status="supported"),
        "get_financial_summary": CapabilityStatus(status="unsupported"),
    }
    dataset_id = _add_dataset(
        manager, "monthly-branch", tools=branch_tools,
    )

    result = await server.mcp.get_prompt(
        "monthly_report",
        {"month": "2026-02", "dataset_id": dataset_id},
    )
    text = _prompt_text(result)

    assert "query_transactions" in text
    assert "get_spending_by_category" in text
    assert "get_financial_summary" not in text
    assert "PERINGATAN" in text
    assert "dataset_id='" + dataset_id + "'" in text
