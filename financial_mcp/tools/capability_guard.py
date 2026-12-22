"""Capability guard shared by dataset-aware MCP tools and prompts.

Every financial tool/prompt first checks the dataset's capability profile
and refuses (or degrades) operations that lack their required fields.
The guard is a pure function — no global state, no ES call — so it is
safe to import from anywhere.
"""

import json
from typing import Any, Dict, Optional

from financial_mcp.datasets.manager import DatasetManager, DatasetNotFound
from financial_mcp.datasets.models import DatasetStatus
from financial_mcp.es_client import DATASET_ID_RE

__all__ = [
    "check_optional_filter_capability",
    "check_prompt_capability",
    "check_tool_capability",
    "guard_response",
    "require_dataset",
]


def _manager() -> DatasetManager:
    """Return a lazily-initialised DatasetManager (one per process)."""
    if not hasattr(_manager, "_inst"):
        _manager._inst = DatasetManager()  # type: ignore[attr-defined]
    return _manager._inst  # type: ignore[attr-defined]


def require_dataset(
    dataset_id: Optional[str],
    tool_name: str,
) -> Optional[Dict[str, Any]]:
    """Enforce an explicit, registry-verified dataset before a financial query.

    Returns ``None`` when *dataset_id* is valid and the dataset exists in
    an eligible (queryable) state, otherwise a structured error dict the
    caller should serialise and return without touching Elasticsearch.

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
        return {
            "error": "dataset_id_required",
            "tool": tool_name,
            "message": "dataset_id must be a non-empty dataset ID. Use "
                       "list_datasets to discover available datasets and "
                       "pass the chosen ID explicitly.",
        }
    if not DATASET_ID_RE.match(raw):
        return {
            "error": "invalid_dataset_id",
            "tool": tool_name,
            "dataset_id": raw,
            "message": f"invalid dataset_id format: {raw!r}. Expected "
                       "ds_<3-40 lowercase alphanumerics/underscores>.",
        }
    try:
        ds = _manager().get_dataset(raw)
    except DatasetNotFound:
        return {
            "error": "dataset_not_found",
            "tool": tool_name,
            "dataset_id": raw,
            "message": f"dataset {raw!r} not found in the registry. Use "
                       "list_datasets to see available dataset IDs.",
        }
    if ds.status == DatasetStatus.DELETED:
        return {
            "error": "dataset_not_found",
            "tool": tool_name,
            "dataset_id": ds.dataset_id,
            "message": f"dataset {ds.dataset_id!r} has been deleted and "
                       "can no longer be queried.",
        }
    if ds.status not in (DatasetStatus.CREATED, DatasetStatus.ACTIVE):
        return {
            "error": "dataset_not_active",
            "tool": tool_name,
            "dataset_id": ds.dataset_id,
            "status": ds.status,
            "message": f"dataset {ds.dataset_id!r} is in status "
                       f"{ds.status!r} and is not eligible for queries.",
        }
    return None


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
    except LookupError:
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
) -> Optional[Dict[str, Any]]:
    """Same contract as :func:`check_tool_capability` for prompts."""
    if not dataset_id:
        return None
    mgr = _manager()
    try:
        dataset = mgr.get_dataset(dataset_id)
    except LookupError:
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
    entry = profile.prompt_status(prompt_name)
    if entry.status == "supported":
        return None
    return {
        "status": entry.status,
        "prompt": prompt_name,
        "dataset_id": dataset.dataset_id,
        "missing_capabilities": entry.missing_capabilities,
        "message": entry.reason or "",
    }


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
    except LookupError:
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
