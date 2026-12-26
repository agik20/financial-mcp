"""Tests for branch-aware monthly_report capability evaluation.

Phase 6.2.2: monthly_report uses branch-specific tool dependencies:
- explicit month: query_transactions + get_spending_by_category
- no explicit month: get_financial_summary + get_spending_by_category

check_prompt_capability(dataset_id, "monthly_report", month=...) evaluates
only the selected branch's tools.  A partial/unsupported dependency in the
*unselected* branch does not degrade the result.
"""
from tests.dataset_fixture import persist_dataset_fixture

from typing import Dict

import pytest

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import CapabilityProfile, CapabilityStatus
from financial_mcp.tools.capability_guard import check_prompt_capability


@pytest.fixture
def mgr(tmp_path):
    """Standalone DatasetManager on a temp SQLite DB (no production ES)."""
    return DatasetManager(db_path=str(tmp_path / "test.sqlite3"))


def _profile_with_tool_statuses(
    dataset_id: str,
    tool_statuses: Dict[str, str],
) -> CapabilityProfile:
    """Build a CapabilityProfile with the given per-tool statuses.

    The prompts entry for monthly_report is computed as the *superset*
    status (union of all branches), matching what compute_profile would
    produce.  The branch-aware re-evaluation happens at check time.
    """
    tools = {
        name: CapabilityStatus(status=status, missing_capabilities=[])
        for name, status in tool_statuses.items()
    }
    # Superset prompt status
    superset = set(tool_statuses.values())
    if "unsupported" in superset:
        unavailable = sorted(n for n, s in tool_statuses.items() if s == "unsupported")
        prompts = {
            "monthly_report": CapabilityStatus(
                status="unsupported",
                missing_capabilities=[],
                reason=f"tools unavailable: {', '.join(unavailable)}",
            )
        }
    elif "partial" in superset:
        partial = sorted(n for n, s in tool_statuses.items() if s == "partial")
        prompts = {
            "monthly_report": CapabilityStatus(
                status="partial",
                missing_capabilities=[],
                reason=f"dependent tools partial: {', '.join(partial)}",
            )
        }
    else:
        prompts = {"monthly_report": CapabilityStatus(status="supported")}
    from tests.profile_factory import make_profile
    return make_profile(dataset_id, tools=tools, prompts=prompts)


class TestBranchAwareMonthlyReport:
    """Branch-aware capability evaluation for monthly_report.

    Each test uses the ``mgr`` fixture and monkeypatches the guard's
    manager singleton so ``check_prompt_capability`` sees the same DB.
    """

    # ------------------------------------------------------------------
    # 1. All selected-branch deps supported → guard is None
    # ------------------------------------------------------------------
    def test_all_supported_explicit_month(self, mgr, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
        ds = mgr.create_dataset(name="branch-test")
        prof = _profile_with_tool_statuses(ds.dataset_id, {
            "query_transactions": "supported",
            "get_spending_by_category": "supported",
            "get_financial_summary": "supported",
        })
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)
        guard = check_prompt_capability(ds.dataset_id, "monthly_report", month="2026-01")
        assert guard is None, f"expected None, got {guard}"

    # ------------------------------------------------------------------
    # 2. get_financial_summary partial + explicit month → no degradation
    #    (summary is in the unselected branch)
    # ------------------------------------------------------------------
    def test_summary_partial_explicit_month_no_degradation(self, mgr, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
        ds = mgr.create_dataset(name="branch-test")
        prof = _profile_with_tool_statuses(ds.dataset_id, {
            "query_transactions": "supported",
            "get_spending_by_category": "supported",
            "get_financial_summary": "partial",
        })
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)
        guard = check_prompt_capability(ds.dataset_id, "monthly_report", month="2026-01")
        assert guard is None, (
            f"explicit-month branch must not be degraded by "
            f"get_financial_summary partial status; got {guard}"
        )

    # ------------------------------------------------------------------
    # 3. get_financial_summary partial + no month → degradation appears
    #    (summary IS in the selected branch)
    # ------------------------------------------------------------------
    def test_summary_partial_no_month_degradation(self, mgr, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
        ds = mgr.create_dataset(name="branch-test")
        prof = _profile_with_tool_statuses(ds.dataset_id, {
            "query_transactions": "supported",
            "get_spending_by_category": "supported",
            "get_financial_summary": "partial",
        })
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)
        guard = check_prompt_capability(ds.dataset_id, "monthly_report", month="")
        assert guard is not None, "expected guard (partial), got None"
        assert guard.get("status") == "partial", f"got {guard}"
        assert guard.get("prompt") == "monthly_report"

    # ------------------------------------------------------------------
    # 4. query_transactions partial + explicit month → degradation appears
    # ------------------------------------------------------------------
    def test_query_partial_explicit_month_degradation(self, mgr, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
        ds = mgr.create_dataset(name="branch-test")
        prof = _profile_with_tool_statuses(ds.dataset_id, {
            "query_transactions": "partial",
            "get_spending_by_category": "supported",
            "get_financial_summary": "supported",
        })
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)
        guard = check_prompt_capability(ds.dataset_id, "monthly_report", month="2026-01")
        assert guard is not None, "expected guard (partial), got None"
        assert guard.get("status") == "partial", f"got {guard}"

    # ------------------------------------------------------------------
    # 5. query_transactions partial + no month → no degradation
    #    (query is in the unselected branch)
    # ------------------------------------------------------------------
    def test_query_partial_no_month_no_degradation(self, mgr, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
        ds = mgr.create_dataset(name="branch-test")
        prof = _profile_with_tool_statuses(ds.dataset_id, {
            "query_transactions": "partial",
            "get_spending_by_category": "supported",
            "get_financial_summary": "supported",
        })
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)
        guard = check_prompt_capability(ds.dataset_id, "monthly_report", month="")
        assert guard is None, (
            f"no-month branch must not be degraded by "
            f"query_transactions partial status; got {guard}"
        )

    # ------------------------------------------------------------------
    # 6. get_spending_by_category unavailable → both branches degrade
    #    (shared dependency in both branches)
    # ------------------------------------------------------------------
    def test_spending_unavailable_both_branches_degrade(self, mgr, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
        ds = mgr.create_dataset(name="branch-test")
        prof = _profile_with_tool_statuses(ds.dataset_id, {
            "query_transactions": "supported",
            "get_spending_by_category": "unsupported",
            "get_financial_summary": "supported",
        })
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)
        guard_explicit = check_prompt_capability(
            ds.dataset_id, "monthly_report", month="2026-01"
        )
        assert guard_explicit is not None, "expected guard, got None"
        assert guard_explicit.get("status") == "unsupported", f"got {guard_explicit}"
        guard_nomonth = check_prompt_capability(ds.dataset_id, "monthly_report")
        assert guard_nomonth is not None, "expected guard, got None"
        assert guard_nomonth.get("status") == "unsupported", f"got {guard_nomonth}"

    # ------------------------------------------------------------------
    # 7. Invalid month → ValueError (preserved behavior)
    # ------------------------------------------------------------------
    def test_invalid_month_raises(self, mgr, monkeypatch):
        from financial_mcp.server import monthly_report
        for bad in ("2026-13", "2026-00", "2026-32", "jan-26", "2026"):
            with pytest.raises(ValueError, match="YYYY-MM"):
                monthly_report(bad, dataset_id="ds_validtest")

    # ------------------------------------------------------------------
    # 8. Empty dataset_id → canonical required-ID guard
    # ------------------------------------------------------------------
    def test_empty_dataset_id_is_rejected(self):
        guard = check_prompt_capability("", "monthly_report", month="2026-01")
        assert guard is not None
        assert guard.get("status") == "unsupported"
        assert guard.get("error") == "dataset_id_required"

    # ------------------------------------------------------------------
    # 9. Unknown dataset → dataset_not_found (canonical status gate)
    # ------------------------------------------------------------------
    def test_unknown_dataset_returns_not_found(self, mgr, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
        guard = check_prompt_capability(
            "ds_nonexistent", "monthly_report", month="2026-01"
        )
        assert guard is not None
        assert guard.get("status") == "unsupported", f"got {guard}"
        assert guard.get("error") == "dataset_not_found", f"got {guard}"


# ---------------------------------------------------------------------------
# Prompt-handler-level tests: verify the actual monthly_report function
# cannot bypass the status gate.
# ---------------------------------------------------------------------------

class TestMonthlyReportPromptHandler:
    """End-to-end tests for the actual monthly_report handler."""

    def test_ingesting_dataset_rejected(self, mgr, monkeypatch):
        import financial_mcp.tools.capability_guard as cg
        from financial_mcp.datasets.models import DatasetStatus
        monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
        ds = mgr.create_dataset(name="ingesting-test")
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.INGESTING
        from financial_mcp.server import monthly_report
        result = monthly_report("2026-01", dataset_id=ds.dataset_id)
        assert "tidak dapat digenerate" in result, (
            f"expected 'tidak dapat digenerate' for INGESTING dataset, "
            f"got: {result[:200]}"
        )

    def test_active_dataset_supported(self, mgr, monkeypatch):
        """A fully-supported ACTIVE dataset produces a valid prompt."""
        import financial_mcp.tools.capability_guard as cg
        from financial_mcp.datasets.models import DatasetStatus
        monkeypatch.setattr(cg._manager, "_inst", mgr, raising=False)
        ds = mgr.create_dataset(name="active-test")
        mgr.mark_validated(ds.dataset_id)
        mgr.ingest_start(ds.dataset_id)
        mgr.mark_active(ds.dataset_id, "idx_test", "ds_test_alias", 100)
        assert mgr.get_dataset(ds.dataset_id).status == DatasetStatus.ACTIVE
        prof = _profile_with_tool_statuses(ds.dataset_id, {
            "query_transactions": "supported",
            "get_spending_by_category": "supported",
            "get_financial_summary": "supported",
        })
        ds.capability_profile = prof
        persist_dataset_fixture(mgr.repo, ds)
        from financial_mcp.server import monthly_report
        result = monthly_report("2026-01", dataset_id=ds.dataset_id)
        assert "tidak dapat digenerate" not in result
        assert "2026-01" in result


# ---------------------------------------------------------------------------
# Pre-computed superset status tests (the profile itself)
# ---------------------------------------------------------------------------

class TestSupersetProfileStatus:
    """The pre-computed prompts['monthly_report'] is the superset status
    (union of both branches)."""

    def test_superset_partial_when_summary_partial(self):
        prof = _profile_with_tool_statuses("ds_x", {
            "query_transactions": "supported",
            "get_spending_by_category": "supported",
            "get_financial_summary": "partial",
        })
        assert prof.prompt_status("monthly_report").status == "partial"

    def test_superset_supported_when_all_supported(self):
        prof = _profile_with_tool_statuses("ds_x", {
            "query_transactions": "supported",
            "get_spending_by_category": "supported",
            "get_financial_summary": "supported",
        })
        assert prof.prompt_status("monthly_report").status == "supported"

    def test_superset_unsupported_when_spending_unsupported(self):
        prof = _profile_with_tool_statuses("ds_x", {
            "query_transactions": "supported",
            "get_spending_by_category": "unsupported",
            "get_financial_summary": "supported",
        })
        assert prof.prompt_status("monthly_report").status == "unsupported"
