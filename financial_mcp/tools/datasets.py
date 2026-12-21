"""MCP dataset management tools.

Exposes the :class:`DatasetManager` operations as MCP tools so an LLM
client can register, inspect, and manage datasets without shell access.
All tools are dataset-scoped — no global mutable state.
"""

import json
from typing import Optional

from mcp.server.fastmcp import FastMCP

from financial_mcp.datasets.manager import DatasetManager, DatasetNotFound
from financial_mcp.datasets.models import Dataset, IngestionRecord


def _manager() -> DatasetManager:
    return DatasetManager()


def _to_json(obj) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, default=str)


def register_dataset_tools(mcp: FastMCP) -> None:
    """Register dataset management tools on *mcp*."""

    @mcp.tool()
    async def create_dataset(
        name: str,
        description: str = "",
        source_filename: str = "",
        currency: str = "IDR",
    ) -> str:
        """Register a new dataset.

        A permanent system-generated ``dataset_id`` (e.g. ``ds_a1b2c3d4``)
        is created and returned.  The dataset starts in ``created`` status
        and must be profiled, mapped, validated, and ingested before it
        becomes ``active``.

        Args:
            name: Human-readable dataset name (required, non-empty).
            description: Optional free-text description.
            source_filename: The source CSV/JSON filename this dataset
                originates from.
            currency: ISO currency code.  Defaults to ``IDR``.  Do not
                omit — the currency must be explicitly documented per
                dataset; it is never inferred from the CSV.

        Returns:
            JSON with the new dataset's full metadata including its
            permanent ``dataset_id``.
        """
        mgr = _manager()
        ds = mgr.create_dataset(
            name=name,
            description=description,
            source_filename=source_filename or None,
            currency=currency,
        )
        return _to_json({
            "created": True,
            "dataset": {
                "dataset_id": ds.dataset_id,
                "dataset_name": ds.dataset_name,
                "status": ds.status,
                "currency": ds.currency,
                "created_at": ds.created_at,
            },
            "message": (
                f"Dataset {ds.dataset_id} created. "
                "Next steps: profile the source file, resolve any ambiguous "
                "column mappings, validate, then ingest."
            ),
        })

    @mcp.tool()
    async def list_datasets(include_deleted: bool = False) -> str:
        """List all registered datasets (excludes deleted by default).

        Args:
            include_deleted: When True, also return datasets in ``deleted``
                status.

        Returns:
            JSON array of dataset summaries.
        """
        mgr = _manager()
        datasets = mgr.list_datasets(include_deleted=include_deleted)
        return _to_json({
            "count": len(datasets),
            "datasets": [
                {
                    "dataset_id": d.dataset_id,
                    "dataset_name": d.dataset_name,
                    "status": d.status,
                    "currency": d.currency,
                    "document_count": d.document_count,
                    "active_alias": d.active_alias,
                    "last_ingested_at": d.last_ingested_at,
                }
                for d in datasets
            ],
        })

    @mcp.tool()
    async def get_dataset_info(dataset_id: str) -> str:
        """Get full metadata for a dataset by its permanent ID.

        Args:
            dataset_id: The dataset ID (e.g. ``ds_a1b2c3d4``).

        Returns:
            JSON with all dataset fields including capability profile
            when available.
        """
        mgr = _manager()
        try:
            ds = mgr.get_dataset(dataset_id)
        except DatasetNotFound:
            return _to_json({
                "error": f"dataset {dataset_id!r} not found",
                "hint": "Use list_datasets to see available dataset IDs.",
            })
        return _to_json({
            "dataset": {
                "dataset_id": ds.dataset_id,
                "dataset_name": ds.dataset_name,
                "description": ds.description,
                "status": ds.status,
                "source_filename": ds.source_filename,
                "file_path": ds.file_path,
                "currency": ds.currency,
                "column_mapping": ds.column_mapping,
                "active_index": ds.active_index,
                "active_alias": ds.active_alias,
                "document_count": ds.document_count,
                "created_at": ds.created_at,
                "updated_at": ds.updated_at,
                "last_ingested_at": ds.last_ingested_at,
                "capability_profile": (
                    ds.capability_profile.model_dump()
                    if ds.capability_profile
                    else None
                ),
            }
        })

    @mcp.tool()
    async def get_dataset_capabilities(dataset_id: str) -> str:
        """Get the capability profile for a dataset: which tools and
        prompts are supported, partially supported, or unsupported,
        and why.

        Args:
            dataset_id: The dataset ID to inspect.

        Returns:
            JSON with per-tool and per-prompt capability statuses.
        """
        mgr = _manager()
        try:
            ds = mgr.get_dataset(dataset_id)
        except DatasetNotFound:
            return _to_json({"error": f"dataset {dataset_id!r} not found"})

        if ds.capability_profile is None:
            return _to_json({
                "dataset_id": dataset_id,
                "error": "no capability profile yet — run ingestion first",
            })
        return _to_json({
            "dataset_id": dataset_id,
            "available_fields": ds.capability_profile.available_fields,
            "missing_fields": ds.capability_profile.missing_fields,
            "tools": {
                name: cs.model_dump()
                for name, cs in ds.capability_profile.tools.items()
            },
            "prompts": {
                name: cs.model_dump()
                for name, cs in ds.capability_profile.prompts.items()
            },
            "computed_at": ds.capability_profile.computed_at,
        })

    @mcp.tool()
    async def get_dataset_ingestion_history(dataset_id: str) -> str:
        """Get the ingestion history for a dataset.

        Args:
            dataset_id: The dataset ID to inspect.

        Returns:
            JSON array of ingestion records, most recent first.
        """
        mgr = _manager()
        try:
            ds = mgr.get_dataset(dataset_id)
        except DatasetNotFound:
            return _to_json({"error": f"dataset {dataset_id!r} not found"})
        history = mgr.ingestion_history(dataset_id)
        return _to_json({
            "dataset_id": dataset_id,
            "count": len(history),
            "records": [
                {
                    "ingestion_id": r.ingestion_id,
                    "status": r.status,
                    "document_count": r.document_count,
                    "staging_index": r.staging_index,
                    "previous_index": r.previous_index,
                    "created_at": r.created_at,
                    "completed_at": r.completed_at,
                    "error_message": r.error_message,
                }
                for r in history
            ],
        })

    @mcp.tool()
    async def update_dataset(
        dataset_id: str,
        name: str = "",
        description: str = "",
        currency: str = "",
    ) -> str:
        """Update mutable fields on an existing dataset.

        Only non-empty arguments are applied; empty strings are ignored
        so the call is safe to use with partial updates.

        Args:
            dataset_id: The dataset to update.
            name: New dataset name (applied when non-empty).
            description: New description (applied when non-empty).
            currency: New currency code (applied when non-empty).

        Returns:
            JSON with the updated dataset.
        """
        mgr = _manager()
        try:
            ds = mgr.get_dataset(dataset_id)
        except DatasetNotFound:
            return _to_json({"error": f"dataset {dataset_id!r} not found"})
        if name:
            ds.dataset_name = name
        if description:
            ds.description = description
        if currency:
            ds.currency = currency
        mgr.update_dataset(ds)
        return _to_json({
            "updated": True,
            "dataset_id": ds.dataset_id,
            "dataset_name": ds.dataset_name,
            "currency": ds.currency,
        })

    @mcp.tool()
    async def delete_dataset(dataset_id: str) -> str:
        """Mark a dataset as deleted.  Ingestion history is purged.

        A dataset that is currently ``ingesting`` cannot be deleted —
        the call returns an error explaining why.

        Args:
            dataset_id: The dataset to delete.

        Returns:
            JSON confirming the deletion or explaining why it was refused.
        """
        mgr = _manager()
        try:
            ds = mgr.get_dataset(dataset_id)
        except DatasetNotFound:
            return _to_json({"error": f"dataset {dataset_id!r} not found"})
        try:
            deleted = mgr.delete_dataset(dataset_id)
        except Exception as exc:
            return _to_json({
                "error": str(exc),
                "hint": "Wait for the ingestion to finish or fail before deleting.",
            })
        return _to_json({
            "deleted": True,
            "dataset_id": deleted.dataset_id,
            "status": deleted.status,
        })
