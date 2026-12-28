"""Public response shapes for the local dashboard API."""

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


ServiceState = Literal["ok", "degraded", "unavailable"]
CapabilityState = Literal["supported", "partial", "unsupported"]


class ErrorResponse(BaseModel):
    code: str
    error: str


class ServiceHealth(BaseModel):
    status: ServiceState
    error_code: Optional[str] = None
    message: Optional[str] = None
    cluster_status: Optional[str] = None


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    checked_at: str
    dashboard: ServiceHealth
    sqlite: ServiceHealth
    elasticsearch: ServiceHealth
    metadata: ServiceHealth = Field(default_factory=lambda: ServiceHealth(status="ok"))
    corrupt_dataset_count: int = 0
    upload_max_bytes: int


class DatasetCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    source_filename: str = Field(default="", max_length=255)
    currency: str = Field(default="IDR", pattern=r"^[A-Z]{3}$")
    allow_subunit: bool = False
    locale: Optional[Literal["id_ID", "en_US"]] = None


class DatasetResponse(BaseModel):
    dataset_id: str
    dataset_name: str
    description: str
    status: str
    currency: str
    allow_subunit: bool
    locale: Optional[Literal["id_ID", "en_US"]] = None
    document_count: int
    active_index: Optional[str] = None
    active_alias: Optional[str] = None
    last_ingested_at: Optional[str] = None
    created_at: str
    updated_at: str
    capability_status: Optional[CapabilityState] = None
    capability_profile: Optional[dict[str, Any]] = None


class IngestionResponse(BaseModel):
    ingestion_id: str
    dataset_id: str
    source_filename: str
    file_hash: str
    staging_index: str
    previous_index: Optional[str] = None
    previous_alias: Optional[str] = None
    document_count: int
    status: str
    error_code: Optional[str] = None
    failure_summary: Optional[str] = None
    capability_status: str
    capability_error_code: Optional[str] = None
    capability_failure_summary: Optional[str] = None
    created_at: str
    completed_at: Optional[str] = None


class IndexResponse(BaseModel):
    health: str
    status: str
    index: str
    uuid: str
    primary_shards: Optional[int] = None
    replica_shards: Optional[int] = None
    docs_count: Optional[int] = None
    docs_deleted: Optional[int] = None
    store_size_bytes: Optional[int] = None
    primary_store_size_bytes: Optional[int] = None
    active_alias_targets: list[str] = Field(default_factory=list)


class RuntimeInstanceResponse(BaseModel):
    pid: int
    runtime_instance_id: str
    version: str
    started_at: str
    heartbeat_at: str
    uptime_seconds: float
    heartbeat_age_seconds: float
    process_alive: bool
    status: Literal["active", "stale"]


class RuntimeResponse(BaseModel):
    status: Literal["active", "stale", "not_observed"]
    observed_at: str
    heartbeat_timeout_seconds: float
    instances: list[RuntimeInstanceResponse]
    note: str


class MappingIssueResponse(BaseModel):
    canonical: str
    issue: str
    detail: str


class MappingResolutionResponse(BaseModel):
    source_columns: list[str]
    automatic_mapping: dict[str, str]
    required_canonical_fields: list[str]
    allowed_canonical_fields: list[str]
    issues: list[MappingIssueResponse]


class OperationResponse(BaseModel):
    operation_id: str
    dataset_id: str
    status: Literal[
        "queued",
        "running",
        "mapping_required",
        "completed",
        "failed",
        "needs_investigation",
    ]
    created_at: str
    updated_at: str
    source_filename: str
    ingestion_id: Optional[str] = None
    document_count: Optional[int] = None
    error_code: Optional[str] = None
    message: Optional[str] = None
    mapping_resolution: Optional[MappingResolutionResponse] = None
