"""FastMCP server entry-point for the financial-transactions MCP.

Registers twelve MCP tools (four financial query tools and eight
dataset-management tools) and three prompts, then runs the server over
stdio when executed directly::

    python -m financial_mcp.server
"""

import calendar
import re
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Optional

from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData, GetPromptResult

from financial_mcp.datasets.repository import (
    CorruptDatasetRowError,
)
from financial_mcp.datasets.models import Dataset
from financial_mcp.runtime import RuntimeHeartbeat
from financial_mcp.tools.analytics import register_analytics_tools
from financial_mcp.tools.capability_guard import (
    check_prompt_capability,
    metadata_corruption_payload,
)
from financial_mcp.tools.datasets import register_dataset_tools
from financial_mcp.tools.transactions import register_transaction_tools

# Create the FastMCP instance
@asynccontextmanager
async def _mcp_lifespan(_server: FastMCP) -> AsyncIterator[dict[str, object]]:
    async with RuntimeHeartbeat():
        yield {}


class FinancialFastMCP(FastMCP):
    """Preserve typed metadata errors through FastMCP prompt wrappers.

    FastMCP 1.26 wraps prompt exceptions in ValueError twice. Recover only
    our structured metadata error from that exception context so the low-level
    MCP server can serialize the original ErrorData to JSON-RPC.
    """

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> GetPromptResult:
        try:
            return await super().get_prompt(name, arguments)
        except ValueError as exc:
            metadata_error = _find_metadata_error(exc)
            if metadata_error is not None:
                raise metadata_error from None
            raise


def _find_metadata_error(exc: BaseException) -> McpError | None:
    """Find our typed metadata failure in FastMCP's wrapper chain."""
    cause: BaseException | None = exc
    visited: set[int] = set()
    while cause is not None and id(cause) not in visited:
        visited.add(id(cause))
        if isinstance(cause, McpError):
            data = cause.error.data
            if (
                cause.error.code == -32603
                and isinstance(data, dict)
                and data.get("error") == "dataset_metadata_corrupt"
                and data.get("metadata_error") is True
                and isinstance(data.get("dataset_id"), str)
                and data.get("metadata_field") in Dataset.model_fields
                and isinstance(data.get("message"), str)
                and set(data)
                == {
                    "error",
                    "metadata_error",
                    "dataset_id",
                    "metadata_field",
                    "message",
                }
            ):
                return cause
        cause = cause.__cause__ or cause.__context__
    return None


mcp = FinancialFastMCP("financial-transactions", lifespan=_mcp_lifespan)

# Register tools
register_transaction_tools(mcp)
register_analytics_tools(mcp)
register_dataset_tools(mcp)


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------
_MONTH_RE = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")


def _prompt_capability_guard(
    dataset_id: str, prompt_name: str, month: str = "",
):
    """Fail closed with an MCP error when persisted metadata is corrupt."""
    try:
        return check_prompt_capability(dataset_id, prompt_name, month=month)
    except CorruptDatasetRowError as exc:
        raise _prompt_metadata_error(exc) from None


def _prompt_metadata_error(exc: CorruptDatasetRowError) -> McpError:
    """Build a sanitized, machine-identifiable prompt metadata error.

    FastMCP's prompt wrapper catches ``McpError`` and re-raises ``ValueError``
    using only its text. Include the stable error code and safe field/cause
    category in that text so the MCP client's protocol error remains
    identifiable after that wrapper; keep the structured data for runtimes
    that preserve it.
    """
    payload = metadata_corruption_payload(exc)
    field = str(payload["metadata_field"])
    safe_field = field.replace("_", " ")
    if exc.reason.startswith("validation failed"):
        safe_cause = "validation failed"
    elif exc.reason.startswith("malformed JSON"):
        safe_cause = "malformed JSON"
    else:
        safe_cause = "invalid stored value"
    message = (
        f"dataset_metadata_corrupt: {safe_field} for dataset "
        f"{exc.dataset_id!r} is corrupt ({safe_cause}); "
        "prompt generation was refused"
    )
    return McpError(ErrorData(code=-32603, message=message, data=payload))


def _coverage_months(dataset_id: str) -> Optional[set]:
    """Return the set of ``YYYY-MM`` strings stored in
    ``transaction_month_coverage`` for *dataset_id*.

    Phase 6.2.4 (Defect A) — the three coverage states are distinguished
    by the explicit ``coverage_computed`` flag, not by list emptiness:

    - ``None``      → ``coverage_computed`` is False (producer never ran,
                      legacy profile, no profile, or lookup failed) →
                      UNKNOWN.  No no-data warning is emitted.
    - ``set()``     → ``coverage_computed`` is True and the list is empty →
                      CONFIRMED_EMPTY (the producer ran, no valid dates).
    - non-empty set → ``coverage_computed`` is True and months are present
                      → KNOWN.
    """
    from financial_mcp.tools.capability_guard import _manager

    ds = _manager().get_dataset(dataset_id)
    cap = ds.capability_profile
    if cap is None:
        return None  # profile not computed yet → unknown
    # Explicit computed-state discriminator: no empty-list ambiguity.
    if not getattr(cap, "coverage_computed", False):
        return None  # UNKNOWN — producer never ran
    return set(cap.transaction_month_coverage)


@mcp.prompt()
def monthly_report(month: str = "", *, dataset_id: str) -> str:
    """Generate a monthly financial report for a specific dataset.

    Args:
        month: Month in ``YYYY-MM`` format.  When empty the current
            month is used.
        dataset_id: The explicit dataset to report on.

    Returns:
        A prompt string instructing the LLM to call the appropriate
        MCP tools, with the month's date range applied to *every* query
        so all-time aggregates are never mixed into a monthly report.

        When *month* is supplied and the dataset's
        ``transaction_month_coverage`` does not include that month, a
        PERINGATAN note is appended to the prompt telling the LLM not
        to fabricate numbers.

    Raises:
        ValueError: when *month* is not empty and not a valid
            ``YYYY-MM`` month.
    """
    # Validate month first so an invalid month raises before any ES work,
    # regardless of dataset state.
    if month:
        if not _MONTH_RE.fullmatch(month):
            raise ValueError("month must be in YYYY-MM format")

    # Phase 6.2.2: pass the validated month so branch-specific capability
    # evaluation uses only the selected branch's tool dependencies.
    guard = _prompt_capability_guard(dataset_id, "monthly_report", month=month)
    if guard is not None and guard.get("status") == "unsupported":
        return (
            f"Laporan bulanan untuk dataset {dataset_id!r} tidak dapat "
            f"digenerate: {guard.get('message', '')} "
            f"Missing capabilities: {guard.get('missing_capabilities', [])}. "
            f"Jalankan audit_capabilities setelah ingest terlebih dahulu."
        )
    partial_guard = guard  # non-None and partial → append limitation note
    ds_hint = f" (dataset_id='{dataset_id}')"
    ds_param = f", dataset_id='{dataset_id}'"
    _partial_note = ""
    if partial_guard is not None:
        _partial_note = (
            f" CATATAN: dataset ini hanya secara parsial mendukung "
            f"laporan bulanan — kemampuan yang tidak tersedia: "
            f"{partial_guard.get('missing_capabilities', [])}. "
            f"Bagian laporan yang membutuhkan kemampuan tersebut "
            f"harus dihapus secara eksplisit; jangan mengarang data."
        )
    if month:
        year, mon = int(month[:4]), int(month[5:7])
        start = f"{month}-01"
        end = f"{month}-{calendar.monthrange(year, mon)[1]:02d}"
        # L3: no-data-month warning — one coverage read per invocation.
        # Phase 6.2.5 (Defect A): CONFIRMED_EMPTY (coverage_computed=True,
        # months == set()) warns for every month; UNKNOWN (None) never warns.
        _month_no_data_note = ""
        try:
            _coverage = _coverage_months(dataset_id)
        except CorruptDatasetRowError as exc:
            raise _prompt_metadata_error(exc) from None
        if _coverage is not None and month not in _coverage:
            if _coverage:
                _coverage_detail = (
                    f"transaction_month_coverage tidak mencakup {month}"
                )
            else:
                _coverage_detail = (
                    "transaction_month_coverage terkonfirmasi kosong — "
                    "producer berjalan dan tidak menemukan bulan transaksi valid"
                )
            _month_no_data_note = (
                f"\nPERINGATAN: bulan {month} tidak memiliki data dalam "
                f"dataset ini ({_coverage_detail}). Hasil query untuk bulan "
                f"ini akan kosong; jangan mengarang angka."
            )
        return (
            f"Buatkan laporan keuangan bulanan untuk periode {month}"
            f"{ds_hint}. "
            f"PENTING: semua query harus menggunakan rentang bulan "
            f"{start} sampai {end} — jangan gunakan data all-time untuk "
            f"laporan bulanan.{ds_param} "
            f"Gunakan tool query_transactions dengan start_date='{start}' "
            f"end_date='{end}' aggregation='daily'{ds_param}, "
            f"lalu get_spending_by_category dengan start_date='{start}' "
            f"end_date='{end}'{ds_param} untuk breakdown per kategori. "
            f"Tampilkan total pemasukan, pengeluaran, net, dan "
            f"kategori terbesar untuk bulan {month} saja."
            f"{_partial_note}{_month_no_data_note}"
        )
    now = datetime.now()
    _cur = now.strftime('%Y-%m')
    _start = f"{_cur}-01"
    _last_day = calendar.monthrange(now.year, now.month)[1]
    _end = f"{_cur}-{_last_day:02d}"
    return (
        f"Buatkan laporan keuangan bulan ini ({_start} s.d. {_end})"
        f"{ds_hint}. "
        f"PENTING: semua query harus menggunakan rentang "
        f"{_start} sampai {_end} — jangan gunakan data all-time "
        f"untuk laporan bulanan.{ds_param} "
        f"Gunakan get_financial_summary{ds_param} untuk overview, "
        f"lalu get_spending_by_category dengan start_date='{_start}' "
        f"end_date='{_end}'{ds_param} untuk detail per kategori bulan "
        f"ini. Jangan menampilkan angka all-time di laporan ini."
        f"{_partial_note}"
    )


@mcp.prompt()
def spending_analysis(
    start_date: str, end_date: str, dataset_id: str,
) -> str:
    """Analyze spending patterns between two dates for a specific dataset.

    The date range is applied to both the weekly-aggregation query and the
    category breakdown, so the report is scoped to the requested period
    — not all-time.

    Args:
        start_date: Start date in ``YYYY-MM-DD`` format.
        end_date: End date in ``YYYY-MM-DD`` format.
        dataset_id: The explicit dataset to analyze.

    Returns:
        A prompt string for the LLM to call weekly-aggregation and
        category tools, both scoped to the requested date range.
    """
    guard = _prompt_capability_guard(dataset_id, "spending_analysis")
    if guard is not None and guard.get("status") == "unsupported":
        return (
            f"Analisis pengeluaran untuk dataset {dataset_id!r} tidak dapat "
            f"digenerate: {guard.get('message', '')} "
            f"Missing capabilities: {guard.get('missing_capabilities', [])}."
        )
    partial_guard = guard
    _partial_note = ""
    if partial_guard is not None:
        _partial_note = (
            f" CATATAN: dataset ini hanya secara parsial mendukung "
            f"analisis pengeluaran — kemampuan yang tidak tersedia: "
            f"{partial_guard.get('missing_capabilities', [])}. "
            f"Bagian analisis yang membutuhkan kemampuan tersebut "
            f"harus dihapus secara eksplisit; jangan mengarang data."
        )
    ds_hint = f" (dataset_id='{dataset_id}')"
    ds_param = f", dataset_id='{dataset_id}'"
    return (
        f"Analisis pola pengeluaran dari {start_date} sampai {end_date}"
        f"{ds_hint}. "
        f"PENTING: kedua query harus menggunakan rentang tanggal "
        f"{start_date} sampai {end_date} — jangan analisis all-time "
        f"untuk laporan periode.{ds_param} "
        f"Gunakan query_transactions dengan start_date='{start_date}' "
        f"end_date='{end_date}' aggregation='weekly'{ds_param} "
        f"untuk tren mingguan, "
        f"dan get_spending_by_category dengan start_date='{start_date}' "
        f"end_date='{end_date}'{ds_param} untuk breakdown kategori. "
        f"Identifikasi kategori terbesar dan berikan rekomendasi."
        f"{_partial_note}"
    )


@mcp.prompt()
def cashflow_check(dataset_id: str) -> str:
    """Quick cashflow health check for a specific dataset.

    Args:
        dataset_id: The explicit dataset to check.

    Returns:
        A prompt string instructing the LLM to call summary and
        monthly-trend tools, scoped to the requested dataset.
    """
    guard = _prompt_capability_guard(dataset_id, "cashflow_check")
    if guard is not None and guard.get("status") == "unsupported":
        return (
            f"Pengecekan cashflow untuk dataset {dataset_id!r} tidak dapat "
            f"digenerate: {guard.get('message', '')} "
            f"Missing capabilities: {guard.get('missing_capabilities', [])}."
        )
    partial_guard = guard
    _partial_note = ""
    if partial_guard is not None:
        _partial_note = (
            f" CATATAN: dataset ini hanya secara parsial mendukung "
            f"periksa cashflow — kemampuan yang tidak tersedia: "
            f"{partial_guard.get('missing_capabilities', [])}. "
            f"Bagian analisis yang membutuhkan kemampuan tersebut "
            f"harus dihapus secara eksplisit; jangan mengarang data."
        )
    ds_hint = f" (dataset_id='{dataset_id}')"
    ds_param = f", dataset_id='{dataset_id}'"
    return (
        f"Lakukan pengecekan kesehatan arus kas (cashflow){ds_hint}. "
        f"Gunakan get_financial_summary{ds_param} untuk total pemasukan, "
        f"total pengeluaran, dan arus kas bersih, "
        f"lalu query_transactions dengan start_date=end_date kosong "
        f"aggregation='monthly'{ds_param} untuk tren arus kas bulanan. "
        f"PENTING: tren bulanan adalah all-time (seluruh riwayat), "
        f"bukan hanya bulan terakhir. "
        f"Analisis distribusi pengeluaran per kategori "
        f"dan identifikasi pola pengeluaran yang tidak biasa. "
        f"Transfer antar akun adalah pergerakan internal, "
        f"bukan pemasukan atau pengeluaran. "
        f"Catatan: catatan transaksi tidak memuat informasi "
        f"keseimbangan (balance) akun, sehingga balance aktual "
        f"tidak dapat disimpulkan dari data transaksi. "
        f"Identifikasi bulan dengan pengeluaran tertinggi."
        f"{_partial_note}"
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    mcp.run(transport="stdio")
