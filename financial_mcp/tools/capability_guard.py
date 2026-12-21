"""Capability guard shared by dataset-aware MCP tools and prompts.

Every financial tool/prompt first checks the dataset's capability profile
and refuses (or degrades) operations that lack their required fields.
The guard is a pure function — no global state, no ES call — so it is
safe to import from anywhere.
"""

import json
from typing import Any, Dict, Optional

from financial_mcp.datasets.manager import DatasetManager


def _manager() -> DatasetManager:
    """Return a lazily-initialised DatasetManager (one per process)."""
    if not hasattr(_manager, "_inst"):
        _manager._inst = DatasetManager()  # type: ignore[attr-defined]
    return _manager._inst  # type: ignore[attr-defined]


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
