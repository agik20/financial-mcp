"""Tests for the prompt templates in financial_mcp.server."""

import pytest

from financial_mcp.server import cashflow_check, monthly_report


@pytest.fixture
def dataset_prompt(monkeypatch):
    """Isolate prompt-format tests from capability registry state."""
    monkeypatch.setattr(
        "financial_mcp.server.check_prompt_capability",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "financial_mcp.server._coverage_months",
        lambda dataset_id: None,
    )
    return "ds_test"


class TestMonthlyReport:
    def test_invalid_month_raises(self, dataset_prompt):
        for bad in ("2026-13", "2026-00", "2026-32", "jan-26", "2026"):
            with pytest.raises(ValueError, match="YYYY-MM"):
                monthly_report(bad, dataset_id=dataset_prompt)

    def test_empty_month_uses_current_month(self, dataset_prompt):
        prompt = monthly_report(dataset_id=dataset_prompt)
        assert "bulan ini" in prompt
        assert "get_financial_summary" in prompt
        assert dataset_prompt in prompt

    def test_valid_month_uses_correct_range(self, dataset_prompt):
        prompt = monthly_report("2026-02", dataset_id=dataset_prompt)
        assert "start_date='2026-02-01'" in prompt
        assert "end_date='2026-02-28'" in prompt

    def test_february_2024_leap(self, dataset_prompt):
        prompt = monthly_report("2024-02", dataset_id=dataset_prompt)
        assert "end_date='2024-02-29'" in prompt

    def test_april_30_day_month(self, dataset_prompt):
        prompt = monthly_report("2026-04", dataset_id=dataset_prompt)
        assert "end_date='2026-04-30'" in prompt

    def test_december_end_of_year(self, dataset_prompt):
        prompt = monthly_report("2026-12", dataset_id=dataset_prompt)
        assert "start_date='2026-12-01'" in prompt
        assert "end_date='2026-12-31'" in prompt

    def test_prompt_mentions_tools(self, dataset_prompt):
        prompt = monthly_report("2026-01", dataset_id=dataset_prompt)
        assert "query_transactions" in prompt
        assert "get_spending_by_category" in prompt
        assert "aggregation='daily'" in prompt
        assert dataset_prompt in prompt

    def test_unicode_digits_rejected(self, dataset_prompt):
        """F-011: the regex uses an explicit ASCII digit class [0-9].
        Arabic-Indic digits must not pass."""
        for bad in ("٢٠٢٦-٠٢", "٢٠٢٦-١٢", "２０２６-０２"):
            with pytest.raises(ValueError, match="YYYY-MM"):
                monthly_report(bad, dataset_id=dataset_prompt)


class TestCashflowCheck:
    def test_no_balance_reference(self, dataset_prompt):
        prompt = cashflow_check(dataset_prompt)
        assert "saldo" not in prompt

    def test_mentions_cashflow_concepts(self, dataset_prompt):
        prompt = cashflow_check(dataset_prompt)
        lower = prompt.lower()
        assert "arus kas" in lower or "cashflow" in lower or "cash flow" in lower

    def test_mentions_income_and_expense(self, dataset_prompt):
        prompt = cashflow_check(dataset_prompt)
        assert "pemasukan" in prompt
        assert "pengeluaran" in prompt

    def test_transfers_described_as_internal(self, dataset_prompt):
        prompt = cashflow_check(dataset_prompt)
        assert "transfer" in prompt.lower()
        assert "internal" in prompt.lower() or "antar akun" in prompt.lower()
