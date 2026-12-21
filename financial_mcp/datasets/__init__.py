"""Single-user multi-dataset registry: SQLite-backed metadata layer.

Modules:
- models.py     — Pydantic models: Dataset, IngestionRecord, CapabilityProfile
- lifecycle.py  — state machine with validated transitions
- repository.py — SQLite CRUD + schema versioning
- manager.py    — high-level operations (create, update, delete, history)
"""
from financial_mcp.datasets.models import (
    CapabilityProfile,
    Dataset,
    DatasetStatus,
    IngestionRecord,
)
from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.repository import DatasetRepository

__all__ = [
    "CapabilityProfile",
    "Dataset",
    "DatasetStatus",
    "DatasetManager",
    "DatasetRepository",
    "IngestionRecord",
]
