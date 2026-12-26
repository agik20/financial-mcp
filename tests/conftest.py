from pathlib import Path

import pytest


@pytest.fixture
def reference_csv_paths() -> dict[str, Path]:
    fixture_dir = Path(__file__).parent / "fixtures"
    return {
        "daily": fixture_dir / "daily_household.csv",
        "finance_b": fixture_dir / "finance_b.csv",
        "financ_c": fixture_dir / "financ_c.csv",
    }
