"""Unsafe row setup helpers for tests that construct legacy/crash states."""

import json

from financial_mcp.datasets.models import Dataset
from financial_mcp.datasets.repository import DatasetRepository


def persist_dataset_fixture(repo: DatasetRepository, dataset: Dataset) -> None:
    """Persist a complete fixture row, bypassing production lifecycle APIs."""
    profile = (
        json.dumps(dataset.capability_profile.model_dump())
        if dataset.capability_profile is not None else "null"
    )
    with repo.conn:
        repo.conn.execute(
            """UPDATE datasets
                 SET dataset_name=?, description=?, status=?, source_filename=?,
                     file_path=?, currency=?, allow_subunit=?, locale=?, column_mapping=?,
                     value_type_hints=?, capability_profile=?, active_index=?,
                     active_alias=?, document_count=?, created_at=?, updated_at=?,
                     last_ingested_at=?
               WHERE dataset_id=?""",
            (
                dataset.dataset_name,
                dataset.description,
                dataset.status,
                dataset.source_filename,
                dataset.file_path,
                dataset.currency,
                int(dataset.allow_subunit),
                dataset.locale,
                json.dumps(dataset.column_mapping),
                json.dumps(dataset.value_type_hints),
                profile,
                dataset.active_index,
                dataset.active_alias,
                dataset.document_count,
                dataset.created_at,
                dataset.updated_at,
                dataset.last_ingested_at,
                dataset.dataset_id,
            ),
        )
