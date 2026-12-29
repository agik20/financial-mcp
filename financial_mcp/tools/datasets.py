"""MCP dataset management tools.

Exposes the :class:`DatasetManager` operations as MCP tools so an LLM
client can register, inspect, and manage datasets without shell access.
All tools are dataset-scoped — no global mutable state.
"""

import json
from typing import Any, Dict, Optional

from mcp.server.fastmcp import FastMCP

from financial_mcp.datasets.manager import DatasetManager, DatasetNotFound
from financial_mcp.datasets.lifecycle import InvalidTransition
from financial_mcp.datasets.repository import CorruptDatasetRowError
from financial_mcp.datasets.models import Dataset, IngestionRecord
from financial_mcp.es_client import dataset_alias, query_elasticsearch
from financial_mcp.tools.capability_guard import (
    metadata_corruption_payload,
    structured_error_result,
)


def _manager() -> DatasetManager:
    # Share one repository connection per process, matching the other MCP
    # dataset tools. Tests can inject an isolated manager through ``_inst``.
    inst = getattr(_manager, "_inst", None)
    if inst is not None:
        return inst
    _manager._inst = DatasetManager()  # type: ignore[attr-defined]
    return _manager._inst  # type: ignore[attr-defined]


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
        allow_subunit: bool = False,
        locale: Optional[str] = None,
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
            allow_subunit: F-058: when True the dataset's ES index uses
                ``scaled_float`` for monetary fields (sub-unit precision,
                e.g. 15907.28); when False the default ``long`` mapping
                is used.  This value is persisted and authoritative for
                future ingestion runs; changing it later requires a
                deliberate ``update_dataset`` call followed by a
                re-ingest (an existing index's mapping is not retroactively
                altered).
            locale: Phase 8.2: monetary parsing locale tag — ``"id_ID"``
                or ``"en_US"``.  Omitted/None means legacy parsing.  The
                persisted value is authoritative for every future
                ingestion run and is never inferred from currency.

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
            allow_subunit=allow_subunit,
            locale=locale,
        )
        return _to_json({
            "created": True,
            "dataset": {
                "dataset_id": ds.dataset_id,
                "dataset_name": ds.dataset_name,
                "status": ds.status,
                "currency": ds.currency,
                "allow_subunit": ds.allow_subunit,
                "locale": ds.locale,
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
        datasets, metadata_errors = mgr.list_datasets_with_errors(
            include_deleted=include_deleted
        )
        payload: Dict[str, Any] = {
            "count": len(datasets),
            "datasets": [
                {
                    "dataset_id": d.dataset_id,
                    "dataset_name": d.dataset_name,
                    "status": d.status,
                    "currency": d.currency,
                    "allow_subunit": d.allow_subunit,
                    "locale": d.locale,
                    "document_count": d.document_count,
                    "active_alias": d.active_alias,
                    "last_ingested_at": d.last_ingested_at,
                }
                for d in datasets
            ],
        }
        if metadata_errors:
            # Phase 9.2: classify corrupt rows from the raw identity
            # projection (never reconstructed into a Dataset) so the
            # persisted columns travel with the error.
            identities = {
                row["dataset_id"]: row
                for row in mgr.list_dataset_identities(
                    include_deleted=include_deleted
                )
            }
            payload["metadata_errors"] = [
                {
                    "dataset_id": exc.dataset_id,
                    "dataset_name": identities.get(exc.dataset_id, {}).get(
                        "dataset_name"
                    ),
                    "source_filename": identities.get(exc.dataset_id, {}).get(
                        "source_filename"
                    ),
                    "status": identities.get(exc.dataset_id, {}).get("status"),
                    "locale": identities.get(exc.dataset_id, {}).get("locale"),
                    "metadata_field": metadata_corruption_payload(exc)["metadata_field"],
                    "error": metadata_corruption_payload(exc)["message"],
                }
                for exc in metadata_errors
            ]
        return _to_json(payload)

    @mcp.tool()
    async def get_dataset_info(dataset_id: str) -> Any:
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
            return structured_error_result({
                "error": f"dataset {dataset_id!r} not found",
                "hint": "Use list_datasets to see available dataset IDs.",
            })
        except CorruptDatasetRowError as exc:
            return structured_error_result(metadata_corruption_payload(exc))
        return _to_json({
            "dataset": {
                "dataset_id": ds.dataset_id,
                "dataset_name": ds.dataset_name,
                "description": ds.description,
                "status": ds.status,
                "source_filename": ds.source_filename,
                "file_path": ds.file_path,
                "currency": ds.currency,
                "allow_subunit": ds.allow_subunit,
                "locale": ds.locale,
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
    async def get_dataset_capabilities(dataset_id: str) -> Any:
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
            return structured_error_result({
                "error": f"dataset {dataset_id!r} not found",
            })
        except CorruptDatasetRowError as exc:
            # Phase 9.2: corruption is a metadata error, not a missing
            # profile — never downgraded.
            return structured_error_result(metadata_corruption_payload(exc))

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
        except CorruptDatasetRowError as exc:
            # Phase 9.2: metadata corruption must not mask the durable
            # history record — it is independent and still inspectable.
            return _to_json({
                **metadata_corruption_payload(exc),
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
                    for r in mgr.repo.ingestion_history(dataset_id)
                ],
            })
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
        allow_subunit: Optional[bool] = None,
        locale: Optional[str] = None,
    ) -> str:
        """Update mutable fields on an existing dataset.

        Only non-empty arguments are applied; empty/None values are
        ignored so the call is safe to use with partial updates.

        Args:
            dataset_id: The dataset to update.
            name: New dataset name (applied when non-empty).
            description: New description (applied when non-empty).
            currency: New currency code (applied when non-empty).
            allow_subunit: F-058: explicit configuration update — applied
                when not None.  WARNING: changing this flag does NOT
                retroactively alter an existing index's ES mapping.  To
                apply a new value to the live index, re-ingest the dataset
                after the update (``run_ingest`` / reference script / CSV
                pipeline); until then the next ingestion will use the new
                value and SQLite will be consistent with the new index,
                while the old index keeps its old mapping.
            locale: Phase 8.2: monetary parsing locale tag — ``"id_ID"``
                or ``"en_US"``.  Omitted/None leaves the persisted value
                unchanged; an unsupported value is rejected.  Clearing an
                explicit locale is not supported in this phase.

        Returns:
            JSON with the updated dataset.
        """
        mgr = _manager()
        changes: Dict[str, Any] = {}
        if name:
            changes["dataset_name"] = name
        if description:
            changes["description"] = description
        if currency:
            changes["currency"] = currency
        if allow_subunit is not None:
            changes["allow_subunit"] = allow_subunit
        if locale is not None:
            changes["locale"] = locale
        try:
            ds = mgr.update_dataset(dataset_id, **changes)
        except DatasetNotFound:
            return _to_json({"error": f"dataset {dataset_id!r} not found"})
        except CorruptDatasetRowError as exc:
            # Phase 9.2: CorruptLocaleError is a ValueError but a corrupted
            # dataset must report a metadata error, never a validation
            # error that reads like an invalid argument.
            return _to_json({
                **metadata_corruption_payload(exc),
            })
        except ValueError as exc:
            return _to_json({"error": str(exc)})
        return _to_json({
            "updated": True,
            "dataset_id": ds.dataset_id,
            "dataset_name": ds.dataset_name,
            "currency": ds.currency,
            "allow_subunit": ds.allow_subunit,
            "locale": ds.locale,
        })

    @mcp.tool()
    async def recompute_capabilities(dataset_id: str) -> str:
        """Recompute and persist the capability profile for an ingested
        dataset using live post-conversion data (F-054 supported flow).

        The stored capability profile is derived from the source file
        structure at ingest time.  ``signed_amount`` coverage, however,
        is a canonical property of the converted documents actually in
        Elasticsearch: the converter derives signed_amount for Income and
        Expense rows even when the source has no signed-amount column,
        and Transfer rows may or may not carry one.  This tool queries
        the dataset's live alias to measure actual value coverage and
        updates the stored profile so tool/prompt guards reflect the
        canonical data the tools will really see.

        Safe to run repeatedly; idempotent.  Requires the dataset to
        have a current alias target (a completed ingestion).

        Args:
            dataset_id: The dataset to recompute.

        Returns:
            JSON with the updated per-tool / per-prompt statuses.
        """
        mgr = _manager()
        try:
            ds = mgr.get_dataset(dataset_id)
        except DatasetNotFound:
            return _to_json({"error": f"dataset {dataset_id!r} not found"})
        except CorruptDatasetRowError as exc:
            # Phase 9.2.1: corrupt persisted metadata is a metadata error,
            # never a missing profile.  Returned before any Elasticsearch
            # coverage query is issued — corrupt rows never reach ES.
            return _to_json({
                **metadata_corruption_payload(exc),
            })

        if not ds.active_alias:
            return _to_json({
                "error": "no active alias",
                "message": (
                    "Dataset has not been ingested (no active alias). "
                    "Ingest it first, then recompute capabilities."
                ),
            })

        # 1. Query live coverage from the indexed documents.
        #    filter(doc_count) gives the per-type population;
        #    value_count(signed_amount) gives how many rows actually
        #    carry a value.  Coverage per type:
        #      "all"     -> signed_count == pop (or pop == 0)
        #      "partial" -> 0 < signed_count < pop
        #      "none"    -> signed_count == 0 and pop > 0
        from financial_mcp.es_client import ElasticsearchQueryError

        coverage_query: dict = {
            "size": 0,
            "aggs": {
                f"pop_{t}": {"filter": {"term": {"type": t}}}
                for t in ("Income", "Expense", "Transfer")
            } | {
                f"sc_{t}": {
                    "filter": {"term": {"type": t}},
                    "aggs": {"count": {"value_count": {"field": "signed_amount"}}},
                }
                for t in ("Income", "Expense", "Transfer")
            },
        }
        try:
            data = await query_elasticsearch(coverage_query, alias=ds.active_alias)
        except ElasticsearchQueryError as e:
            return _to_json({"error": f"coverage query failed: {e.reason}"})

        def _cov_for(t: str) -> str:
            pop = data["aggregations"].get(f"pop_{t}", {}).get("doc_count", 0)
            sc = data["aggregations"].get(f"sc_{t}", {}).get("count", {})
            scv = sc.get("value", 0) or 0
            if pop == 0:
                return "all"  # vacuous: empty population
            if scv == 0:
                return "none"
            return "all" if scv >= pop else "partial"

        signed_coverage = {t: _cov_for(t) for t in ("Income", "Expense", "Transfer")}

        # 2. Recompute the profile via the manager's supported flow,
        #    passing the live-ES signed_amount coverage measured above.
        try:
            cap = mgr.recompute_capabilities(ds.dataset_id, signed_coverage=signed_coverage)
        except CorruptDatasetRowError as exc:
            return _to_json({
                **metadata_corruption_payload(exc),
            })
        except ValueError as e:
            return _to_json({"error": "no stored column_mapping", "message": str(e)})
        return _to_json({
            "dataset_id": ds.dataset_id,
            "signed_coverage": signed_coverage,
            "tools": {k: v.model_dump() for k, v in cap.tools.items()},
            "prompts": {k: v.model_dump() for k, v in cap.prompts.items()},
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
        except CorruptDatasetRowError as exc:
            # Phase 9.2: refuse to delete on corrupted metadata; the
            # durable ingestion history is preserved.
            return _to_json({
                **metadata_corruption_payload(exc),
                "hint": "Repair the corrupt dataset metadata before deleting.",
            })
        try:
            deleted = mgr.delete_dataset(dataset_id)
        except (ValueError, InvalidTransition) as exc:
            return _to_json({
                "error": str(exc),
                "hint": "Wait for the ingestion to finish or fail before deleting.",
            })
        return _to_json({
            "deleted": True,
            "dataset_id": deleted.dataset_id,
            "status": deleted.status,
        })
