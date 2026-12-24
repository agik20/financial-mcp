"""Pydantic models for dataset metadata and capability profiles."""

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Dataset lifecycle states
# ---------------------------------------------------------------------------

class DatasetStatus(str):
    """Enum-like class for dataset lifecycle states."""

    CREATED = "created"
    PROFILING = "profiling"
    MAPPING_REQUIRED = "mapping_required"
    VALIDATED = "validated"
    INGESTING = "ingesting"
    ACTIVE = "active"
    FAILED = "failed"
    DELETING = "deleting"
    DELETED = "deleted"

    @classmethod
    def all(cls) -> List[str]:
        return [s for s in vars(cls) if s.isupper() and not s.startswith("_")]


# ---------------------------------------------------------------------------
# Capability profile
# ---------------------------------------------------------------------------

class CapabilityStatus(BaseModel):
    """Capability status for a single tool or prompt."""

    status: str = Field(description="supported | partial | unsupported")
    missing_capabilities: List[str] = Field(default_factory=list)
    reason: Optional[str] = None


class CapabilityProfile(BaseModel):
    """Persisted capability profile for a dataset.

    Stored as JSON in SQLite; describes which tools/prompts are usable
    given the fields actually available and their quality.
    """

    dataset_id: str
    available_fields: List[str] = Field(default_factory=list)
    missing_fields: List[str] = Field(default_factory=list)
    tools: Dict[str, CapabilityStatus] = Field(default_factory=dict)
    prompts: Dict[str, CapabilityStatus] = Field(default_factory=dict)
    # L3: list of "YYYY-MM" month strings present in transaction data.
    # Used by monthly_report to warn about months with no data.
    # Backward-compatible: profiles created before this field was added
    # deserialise to an empty list (no coverage data).
    transaction_month_coverage: List[str] = Field(default_factory=list)
    computed_at: str = ""
    notes: str = ""

    def tool_status(self, tool_name: str) -> CapabilityStatus:
        return self.tools.get(tool_name, CapabilityStatus(status="unsupported", reason="not evaluated"))

    def prompt_status(self, prompt_name: str) -> CapabilityStatus:
        return self.prompts.get(prompt_name, CapabilityStatus(status="unsupported", reason="not evaluated"))

    def has_field(self, field: str) -> bool:
        return field in self.available_fields

    def missing_cap(self, capability: str) -> bool:
        return capability not in self.available_fields


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------

class Dataset(BaseModel):
    """A registered dataset in the metadata store."""

    dataset_id: str = Field(description="Permanent system-generated ID, e.g. ds_<hex>")
    dataset_name: str
    description: str = ""
    status: str = DatasetStatus.CREATED

    # Source file
    source_filename: Optional[str] = None
    file_path: Optional[str] = None

    # Per-dataset configuration (persisted as JSON in DB)
    currency: str = ""
    #: When True, the dataset's currency supports subunit precision
    #: (e.g. USD cents, IDR with decimals).  The capability system
    #: gates "amounts_parseable" on the amount column's type hint:
    #: "decimal" hints are rejected unless this flag is set.
    allow_subunit: bool = False
    column_mapping: Dict[str, Any] = Field(default_factory=dict)
    #: F4 fix: source column name -> profiler value_type_hint (e.g. "numeric",
    #: "date", "decimal", "unknown") captured at first profiling.  Used by
    #: recompute_capabilities so the decimal type-hint gate works on live
    #: recomputation paths, where no CSV file is re-profiled.
    value_type_hints: Dict[str, str] = Field(default_factory=dict)
    capability_profile: Optional[CapabilityProfile] = None

    # Elasticsearch state
    active_index: Optional[str] = None
    active_alias: Optional[str] = None
    document_count: int = 0

    # Timestamps
    created_at: str = ""
    updated_at: str = ""
    last_ingested_at: Optional[str] = None

    @classmethod
    def new_id(cls) -> str:
        import secrets
        return f"ds_{secrets.token_hex(8)}"

    @classmethod
    def new(cls, dataset_name: str = "", **kwargs) -> "Dataset":
        """Construct a new Dataset with a freshly generated dataset_id."""
        kwargs.setdefault("dataset_id", cls.new_id())
        return cls(dataset_name=dataset_name, **kwargs)


class IngestionRecord(BaseModel):
    """One ingestion attempt for a dataset."""

    ingestion_id: str = ""
    dataset_id: str
    source_filename: str = ""
    file_hash: str = ""
    staging_index: str = ""
    previous_index: Optional[str] = None
    document_count: int = 0
    status: str = "in_progress"  # in_progress | completed | failed
    error_message: Optional[str] = None
    created_at: str = ""
    completed_at: Optional[str] = None
