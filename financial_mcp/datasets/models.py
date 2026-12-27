"""Pydantic models for dataset metadata and capability profiles."""

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, model_validator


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

    Coverage state model (Phase 6.2.4, Defect A):

    ============== ==================== ===============================
    State          coverage_computed    transaction_month_coverage
    ============== ==================== ===============================
    UNKNOWN        False                [] (default)
    CONFIRMED_EMPTY True                []
    KNOWN          True                 ["2025-01", "2025-02", ...]
    ============== ==================== ===============================

    Backward compatibility: profiles persisted before ``coverage_computed``
    existed deserialise with ``coverage_computed=False`` → UNKNOWN, which
    never emits a no-data warning (we do not know, so we do not claim).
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
    # Phase 6.2.4 (Defect A): explicit computed-state for the coverage
    # list.  False = UNKNOWN (producer never ran / legacy profile);
    # True = the producer ran and transaction_month_coverage is
    # authoritative (CONFIRMED_EMPTY when empty, KNOWN when non-empty).
    coverage_computed: bool = False
    computed_at: str = ""
    notes: str = ""

    @model_validator(mode="after")
    def _validate_field_partition(self) -> "CapabilityProfile":
        """Enforce the canonical field partition (Phase 6.2.4, Defect B).

        Invariants, checked against the authoritative
        :data:`~financial_mcp.schema.capability.SOURCE_CANONICAL_ALL`
        (imported lazily to avoid a circular import):

        1. ``available_fields`` ⊆ canonical and ``missing_fields`` ⊆ canonical
        2. ``available_fields`` ∩ ``missing_fields`` = ∅
        3. ``available_fields`` ∪ ``missing_fields`` = canonical

        Violations raise :class:`pydantic.ValidationError` at the model
        boundary — the profile is never silently coerced.
        """
        from financial_mcp.schema.capability import SOURCE_CANONICAL_ALL

        canonical = frozenset(SOURCE_CANONICAL_ALL)
        available = set(self.available_fields)
        missing = set(self.missing_fields)

        unknown = (available | missing) - canonical
        if unknown:
            raise ValueError(
                "capability profile contains unknown canonical fields: "
                f"{sorted(unknown)}"
            )
        overlap = available & missing
        if overlap:
            raise ValueError(
                "available_fields and missing_fields overlap: "
                f"{sorted(overlap)}"
            )
        union_gap = canonical - (available | missing)
        if union_gap:
            raise ValueError(
                "available_fields ∪ missing_fields does not cover the "
                f"canonical field set; missing: {sorted(union_gap)}"
            )
        return self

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

#: Supported monetary parsing locale tags (Phase 8.2).  Kept in sync
#: with ``financial_mcp.schema.normalizer._LOCALE_SEPARATORS``.
SUPPORTED_LOCALES: Tuple[str, ...] = ("id_ID", "en_US")


def validate_locale(value: Any) -> Optional[str]:
    """Validate a dataset locale tag.

    ``None`` is always accepted and means "legacy parsing".  Any other
    value must be one of :data:`SUPPORTED_LOCALES`; an unsupported value
    raises :class:`ValueError` — it is never inferred from currency and
    never silently coerced.
    """
    if value is None:
        return None
    if not isinstance(value, str) or value not in SUPPORTED_LOCALES:
        raise ValueError(
            f"unsupported dataset locale {value!r}; "
            f"supported: {list(SUPPORTED_LOCALES)} or None"
        )
    return value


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
    #: Phase 8.2: monetary parsing locale convention for this dataset's
    #: source amounts.  ``None`` means legacy parsing (pre-Phase 8.1
    #: behavior).  Only the supported locale tags are accepted; the
    #: value is never inferred from :attr:`currency`.
    locale: Optional[Literal["id_ID", "en_US"]] = None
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
    previous_alias: Optional[str] = None
    previous_document_count: int = 0
    previous_status: str = ""
    document_count: int = 0
    status: str = "in_progress"  # in_progress | completed | failed
    error_message: Optional[str] = None
    capability_status: Literal[
        "pending", "completed", "failed", "not_required"
    ] = "not_required"
    capability_error: Optional[str] = None
    created_at: str = ""
    completed_at: Optional[str] = None


class IngestionStartSnapshot(BaseModel):
    """Dataset state captured inside the transaction that starts ingestion."""

    status: str
    active_index: Optional[str] = None
    active_alias: Optional[str] = None
    document_count: int = 0
