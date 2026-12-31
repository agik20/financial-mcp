from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_unit_test_network_and_storage(monkeypatch, tmp_path, request):
    """Keep ordinary unit tests from inheriting real ES or user SQLite state."""
    is_integration = request.node.get_closest_marker("integration") is not None
    if is_integration:
        yield
        return

    monkeypatch.setenv("FINANCIAL_MCP_ES_INTEGRATION", "0")
    monkeypatch.setenv("ES_HOST", "http://127.0.0.1:1")
    monkeypatch.setenv("ES_API_KEY", "")
    monkeypatch.setenv(
        "FINANCIAL_MCP_DB_PATH",
        str(tmp_path / "unit-isolated.sqlite3"),
    )

    import financial_mcp.config as config
    import financial_mcp.es_client as es_client

    monkeypatch.setattr(config, "ES_HOST", "http://127.0.0.1:1")
    monkeypatch.setattr(config, "ES_API_KEY", None)
    monkeypatch.setattr(es_client, "ES_HOST", "http://127.0.0.1:1")
    monkeypatch.setattr(es_client, "ES_API_KEY", None)
    yield


@pytest.fixture
def reference_csv_paths() -> dict[str, Path]:
    fixture_dir = Path(__file__).parent / "fixtures"
    return {
        "daily": fixture_dir / "daily_household.csv",
        "finance_b": fixture_dir / "finance_b.csv",
        "financ_c": fixture_dir / "financ_c.csv",
    }
