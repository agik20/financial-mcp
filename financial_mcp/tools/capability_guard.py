"""Capability guard shared by dataset-aware MCP tools and prompts.

Every financial tool/prompt first checks the dataset's capability profile
and refuses (or degrades) operations that lack their required fields.
The guard is a pure function — no global state, no ES call — so it is
safe to import from anywhere.
"""

import json
from typing import Any, Dict, Optional

from mcp.types import CallToolResult, TextContent

from financial_mcp.datasets.manager import DatasetManager, DatasetNotFound
from financial_mcp.datasets.models import Dataset, DatasetStatus
from financial_mcp.datasets.repository import (
    CorruptDatasetRowError,
    CorruptLocaleError,
)
from financial_mcp.es_client import DATASET_ID_RE

__all__ = [
    "DatasetRequirementError",
    "check_optional_filter_capability",
    "check_prompt_capability",
    "check_tool_capability",
    "guard_response",
    "require_dataset",
]


class DatasetRequirementError(Exception):
    """Expected dataset selection or lifecycle failure at the query gate."""

    def __init__(
        self,
        code: str,
        tool_name: str,
        message: str,
        dataset_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> None:
        self.code = code
        self.tool_name = tool_name
        self.message = message
        self.dataset_id = dataset_id
        self.status = status
        super().__init__(message)

    def as_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "error": self.code,
            "tool": self.tool_name,
            "message": self.message,
        }
        if self.dataset_id is not None:
            payload["dataset_id"] = self.dataset_id
        if self.status is not None:
            payload["status"] = self.status
        return payload


def metadata_corruption_payload(exc: CorruptDatasetRowError) -> Dict[str, Any]:
    """Return a stable MCP payload without exposing stored values/details."""
    return {
        "error": "dataset_metadata_corrupt",
        "metadata_error": True,
        "dataset_id": exc.dataset_id,
        "metadata_field": "locale" if isinstance(exc, CorruptLocaleError)
        else "capability_profile",
        "message": f"Dataset {exc.dataset_id!r} has corrupt metadata and cannot be queried.",
    }


def structured_error_result(payload: Dict[str, Any]) -> CallToolResult:
    """Build an MCP error result with readable and machine-readable JSON."""
    return CallToolResult(
        content=[TextContent(
            type="text",
            text=json.dumps(payload, indent=2, ensure_ascii=False),
        )],
        structuredContent=payload,
        isError=True,
    )


def dataset_error_result(
    exc: DatasetRequirementError | CorruptDatasetRowError,
) -> CallToolResult:
    """Return a structured MCP tool error without leaking corrupt values."""
    payload = (
        exc.as_payload()
        if isinstance(exc, DatasetRequirementError)
        else metadata_corruption_payload(exc)
    )
    return structured_error_result(payload)


def _manager() -> DatasetManager:
    """Return a lazily-initialised DatasetManager (one per process)."""
    if not hasattr(_manager, "_inst"):
        _manager._inst = DatasetManager()  # type: ignore[attr-defined]
    return _manager._inst  # type: ignore[attr-defined]


def require_dataset(
    dataset_id: Optional[str],
    tool_name: str,
) -> Dataset:
    """Enforce an explicit, registry-verified dataset before a financial query.

    Returns the validated dataset or raises a typed expected failure.
    Corrupt persisted metadata propagates as ``CorruptDatasetRowError``.

    Phase 6.1.1: eliminates the empty-``dataset_id`` global-alias bypass.
    Every financial query must name a concrete dataset; there is no
    implicit global-alias fallback.  Eligible states are ``created`` and
    ``active``: a never-ingested ``created`` dataset has no data, but
    querying its alias legitimately returns an empty result set — that is
    an empty dataset, not a missing one.  States mid-lifecycle
    (``profiling``, ``mapping_required``, ``validated``, ``ingesting``,
    ``failed``, ``deleting``) are rejected as ``dataset_not_active``
    because their data is incomplete or in flux; ``deleted`` datasets are
    rejected as ``dataset_not_found``.
    """
    raw = dataset_id if dataset_id is not None else ""
    if not raw.strip():
        raise DatasetRequirementError(
            "dataset_id_required", tool_name,
            "dataset_id must be a non-empty dataset ID. Use list_datasets "
            "to discover available datasets and pass the chosen ID explicitly.",
        )
    if not DATASET_ID_RE.match(raw):
        raise DatasetRequirementError(
            "invalid_dataset_id", tool_name,
            f"invalid dataset_id format: {raw!r}. Expected "
            "ds_<3-40 lowercase alphanumerics/underscores>.", dataset_id=raw,
        )
    try:
        ds = _manager().get_dataset(raw)
    except DatasetNotFound:
        raise DatasetRequirementError(
            "dataset_not_found", tool_name,
            f"dataset {raw!r} not found in the registry. Use list_datasets "
            "to see available dataset IDs.", dataset_id=raw,
        ) from None
    if ds.status == DatasetStatus.DELETED:
        raise DatasetRequirementError(
            "dataset_not_found", tool_name,
            f"dataset {ds.dataset_id!r} has been deleted and can no longer be queried.",
            dataset_id=ds.dataset_id,
        )
    if ds.status not in (DatasetStatus.CREATED, DatasetStatus.ACTIVE):
        raise DatasetRequirementError(
            "dataset_not_active", tool_name,
            f"dataset {ds.dataset_id!r} is in status {ds.status!r} and is not eligible for queries.",
            dataset_id=ds.dataset_id, status=str(ds.status),
        )
    return ds


def check_tool_capability(
    dataset_id: str,
    tool_name: str,
) -> Optional[Dict[str, Any]]:
    """Return a structured guard dict, or ``None`` when the tool may run.

    * ``None`` — the tool is fully supported on this dataset.
    * ``{"status": "partial", ...}`` — the tool can still run; the caller
      must merge ``missing_capabilities`` and ``message`` into its
      response envelope so the LLM knows what is unavailable.
    * ``{"status": "unsupported", ...}`` — the tool must not run; the
      caller returns this dict directly (JSON-serialised by the tool).

    An unknown *dataset_id* also yields an ``unsupported`` guard so the
    tool never queries a global alias by accident.
    """
    if not dataset_id:
        return None  # global alias path — no profile to check

    mgr = _manager()
    try:
        dataset = mgr.get_dataset(dataset_id)
    except DatasetNotFound:
        return {
            "status": "unsupported",
            "tool": tool_name,
            "dataset_id": dataset_id,
            "missing_capabilities": [],
            "message": f"unknown dataset_id: {dataset_id!r}",
        }

    profile = dataset.capability_profile
    if profile is None:
        return {
            "status": "unsupported",
            "tool": tool_name,
            "dataset_id": dataset.dataset_id,
            "missing_capabilities": [],
            "message": (
                "No capability profile has been computed for this dataset. "
                "Ingest the dataset or run audit_capabilities first."
            ),
        }
    entry = profile.tool_status(tool_name)
    if entry.status == "supported":
        return None
    return {
        "status": entry.status,
        "tool": tool_name,
        "dataset_id": dataset.dataset_id,
        "missing_capabilities": entry.missing_capabilities,
        "message": entry.reason or "",
    }


def guard_response(guard: Optional[Dict[str, Any]], dataset_id: Optional[str]) -> Optional[str]:
    """Serialise a guard dict to the JSON string a tool should return.

    * ``None`` guard → returns ``None`` (supported → continue normally).
    * ``unsupported`` → returns the full guard JSON (caller returns it as the response).
    * ``partial`` → returns the guard JSON with a ``_merge_hint`` marker so the
      caller can merge ``missing_capabilities`` and ``message`` into its
      normal response instead of discarding them.
    """
    if guard is None:
        return None
    if guard.get("status") == "partial":
        merged = dict(guard)
        merged["_merge_hint"] = "merge into normal response; do not return this as the full response"
    return json.dumps(merged if guard.get("status") == "partial" else guard, indent=2, ensure_ascii=False)


def check_prompt_capability(
    dataset_id: str,
    prompt_name: str,
    month: str = "",
) -> Optional[Dict[str, Any]]:
    """Same contract as :func:`check_tool_capability` for prompts.

    L2: also gates on dataset status via :func:`require_dataset` so
    prompts are rejected for non-queryable statuses with a structured
    guard dict instead of a raw exception.

    *eligible* statuses: CREATED, ACTIVE
    *rejected* statuses: PROFILING, MAPPING_REQUIRED, VALIDATED,
        INGESTING, FAILED, DELETING, DELETED
    (see :func:`require_dataset` for the canonical guard logic)

    Phase 6.2.2 — branch-aware evaluation: when *month* is non-empty and
    the prompt has branch-specific tool requirements, only the selected
    branch's dependencies are evaluated.  An unavailable dependency in
    the *unselected* branch does not degrade the result.
    """
    # L2: canonical status gate — identical to the guard used by tools
    try:
        require_dataset(dataset_id, prompt_name)
    except DatasetRequirementError as status_error:
        # Normalise the canonical status-gate guard into the guard shape
        # the prompt handler understands ("status" key).  The raw
        # require_dataset dict uses "error" for the code; the handler
        # checks guard["status"] == "unsupported" to trigger the
        # rejection text.  Both error types (dataset_not_found and
        # dataset_not_active) map to "unsupported" — the handler
        # prints the "message" field either way.
        code = status_error.code
        return {
            "status": "unsupported",
            "prompt": prompt_name,
            "dataset_id": status_error.dataset_id or dataset_id,
            "error": code,
            "status_detail": status_error.status or "",
            "missing_capabilities": [],
            "message": status_error.message,
        }
    mgr = _manager()
    try:
        dataset = mgr.get_dataset(dataset_id)
    except DatasetNotFound:
        return {
            "status": "unsupported",
            "prompt": prompt_name,
            "dataset_id": dataset_id,
            "missing_capabilities": [],
            "message": f"unknown dataset_id: {dataset_id!r}",
        }
    profile = dataset.capability_profile
    if profile is None:
        return {
            "status": "unsupported",
            "prompt": prompt_name,
            "dataset_id": dataset.dataset_id,
            "missing_capabilities": [],
            "message": "No capability profile computed yet; ingest first.",
        }
    # Phase 6.2.2: branch-aware evaluation.  For prompts that have
    # branch-specific tool requirements, evaluate only the selected
    # branch's tools instead of the pre-computed superset status.
    entry = profile.prompt_status(prompt_name)
    branch_tools = _branch_tools(prompt_name, month, profile)
    if branch_tools is not None:
        entry = _evaluate_branch(entry, branch_tools, profile, dataset.dataset_id)
    if entry.status == "supported":
        return None
    return {
        "status": entry.status,
        "prompt": prompt_name,
        "dataset_id": dataset.dataset_id,
        "missing_capabilities": entry.missing_capabilities,
        "message": entry.reason or "",
    }


def _branch_tools(
    prompt_name: str,
    month: str,
    profile,
):
    """Return the branch-specific tool set for *prompt_name* when a
    branch is selected, or ``None`` when the prompt has no branch
    requirements (use the pre-computed entry as-is)."""
    from financial_mcp.schema.capability import PROMPT_REQUIREMENTS
    pret = PROMPT_REQUIREMENTS.get(prompt_name)
    if pret is None:
        return None
    if month:
        return pret.explicit_month_tools
    else:
        return pret.no_month_tools


def _evaluate_branch(
    entry,
    branch_tools,
    profile,
    dataset_id: str,
):
    """Re-evaluate *entry* considering only *branch_tools*.

    An unavailable dependency in the unselected branch does not degrade
    the result.  A shared dependency (in both branches) still degrades
    both.
    """
    if not branch_tools:
        return entry
    # Determine which tools in the branch are unavailable and why.
    statuses: Dict[str, str] = {}
    missing: list = []
    for tool_name in branch_tools:
        t_entry = profile.tool_status(tool_name)
        statuses[tool_name] = t_entry.status
        if t_entry.status != "supported":
            missing.extend(t_entry.missing_capabilities)
    if "unsupported" in statuses.values():
        unavailable = [t for t, s in statuses.items() if s == "unsupported"]
        return type(entry)(
            status="unsupported",
            missing_capabilities=sorted(set(missing)),
            reason=f"tools unavailable: {', '.join(sorted(unavailable))}",
        )
    if "partial" in statuses.values():
        partial = [t for t, s in statuses.items() if s == "partial"]
        return type(entry)(
            status="partial",
            missing_capabilities=sorted(set(missing)),
            reason=f"dependent tools partial: {', '.join(sorted(partial))}",
        )
    return type(entry)(
        status="supported",
        missing_capabilities=[],
        reason=entry.reason,
    )


def check_optional_filter_capability(
    dataset_id: str,
    filter_field: str,
) -> Optional[Dict[str, Any]]:
    """Check whether an *optional* filter (account, category, type, …)
    is safe to apply against the dataset.

    Used when a caller passes e.g. ``source_account`` to a dataset that
    has no account column — the filter must not silently run against
    missing data.
    """
    if not dataset_id:
        return None
    mgr = _manager()
    try:
        dataset = mgr.get_dataset(dataset_id)
    except DatasetNotFound:
        return None  # unknown dataset — the tool's own guard handles it
    profile = dataset.capability_profile
    if profile is None:
        return None
    if profile.has_field(filter_field):
        return None
    return {
        "status": "partial",
        "filter_field": filter_field,
        "dataset_id": dataset.dataset_id,
        "message": f"Filter '{filter_field}' is not available on this dataset; "
                   "the filter will be ignored or produce empty results.",
    }
