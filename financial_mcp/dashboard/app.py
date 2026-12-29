"""FastAPI operations dashboard, isolated from the MCP stdio process."""

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from sysconfig import get_path
from typing import Any, Callable, Iterator, Literal, Optional
from urllib.parse import urlsplit

from elasticsearch import Elasticsearch
from elasticsearch.exceptions import NotFoundError
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import FormData, UploadFile as StarletteUploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from financial_mcp.dashboard.schemas import (
    DatasetCreateRequest,
    DatasetResponse,
    ErrorResponse,
    HealthResponse,
    IndexResponse,
    IngestionResponse,
    MappingResolutionResponse,
    OperationResponse,
    RuntimeResponse,
    RuntimeInstanceResponse,
    ServiceHealth,
)
from financial_mcp.datasets.manager import DatasetManager, DatasetNotFound
from financial_mcp.datasets.repository import (
    CorruptDatasetRowError,
    CorruptLocaleError,
)
from financial_mcp.datasets.models import Dataset, IngestionRecord
from financial_mcp.es_client import create_es_client, dataset_alias
from financial_mcp.ingest import MappingRequired, ingest_dataset_csv
from financial_mcp.runtime import (
    discover_runtime_instances,
    heartbeat_timeout_seconds,
    is_process_alive,
)
from financial_mcp.schema.aliases import ALIAS_TABLE
from financial_mcp.schema.mapper import (
    REQUIRED_CANONICAL,
    ColumnMapping,
    auto_map,
    resolve_ambiguities,
)
from financial_mcp.schema.profiler import profile_file

logger = logging.getLogger(__name__)

_SOURCE_FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"
_PACKAGED_FRONTEND_DIR = (
    Path(get_path("data")) / "share" / "financial-mcp" / "frontend"
)
FRONTEND_DIR = (
    _SOURCE_FRONTEND_DIR
    if (_SOURCE_FRONTEND_DIR / "index.html").is_file()
    else _PACKAGED_FRONTEND_DIR
)
_UPLOAD_MAX_BYTES = int(os.getenv("FINANCIAL_MCP_MAX_UPLOAD_BYTES", str(25 * 1024 * 1024)))
_MULTIPART_OVERHEAD_BYTES = 1024 * 1024
_UPLOAD_REQUEST_MAX_BYTES = _UPLOAD_MAX_BYTES + _MULTIPART_OVERHEAD_BYTES
_UPLOAD_CHUNK_BYTES = 64 * 1024
_MAX_CONCURRENT_UPLOADS = 2
_MAX_PENDING_INGESTIONS = 8
_MAX_RETAINED_OPERATIONS = 1000
_UPLOAD_BODY_TIMEOUT_SECONDS = 120
_UPLOAD_DIRECTORY_RE = re.compile(
    r"^financial-mcp-dashboard-(\d+)-([0-9a-f]{32})$"
)
_UPLOAD_FILE_RE = re.compile(r"^upload-[A-Za-z0-9_-]{8}\.csv$")
_SAFE_UPLOAD_NAME_RE = re.compile(r"[\x00-\x1f\x7f]")
_SIZE_RE = re.compile(
    r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kmgtpe]?b)?\s*$",
    re.IGNORECASE,
)

if _UPLOAD_MAX_BYTES <= 0:
    raise ValueError("FINANCIAL_MCP_MAX_UPLOAD_BYTES must be positive")


class DashboardOperationError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 422) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


@dataclass
class _Operation:
    operation_id: str
    dataset_id: str
    source_filename: str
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
    ingestion_id: Optional[str] = None
    document_count: Optional[int] = None
    error_code: Optional[str] = None
    message: Optional[str] = None
    mapping_resolution: Optional[dict[str, Any]] = None


class _OperationStore:
    """Process-local job state; durable attempt state remains in SQLite."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._operations: dict[str, _Operation] = {}
        self._active_datasets: set[str] = set()
        self._upload_reservations: dict[str, str] = {}
        self._active_uploads: set[str] = set()

    def admit_upload(
        self,
        dataset_id: str,
        reservation_id: str,
    ) -> Optional[str]:
        """Reserve dataset and queue capacity before reading an upload body."""
        with self._lock:
            if dataset_id in self._active_datasets:
                return "ingestion_already_running"
            pending = len(self._upload_reservations) + sum(
                item.status in ("queued", "running")
                for item in self._operations.values()
            )
            if pending >= _MAX_PENDING_INGESTIONS:
                return "ingestion_queue_full"
            if len(self._active_uploads) >= _MAX_CONCURRENT_UPLOADS:
                return "concurrent_upload_limit"
            self._upload_reservations[reservation_id] = dataset_id
            self._active_uploads.add(reservation_id)
            self._active_datasets.add(dataset_id)
            return None

    def accept_upload(
        self,
        reservation_id: str,
        operation: _Operation,
    ) -> None:
        with self._lock:
            dataset_id = self._upload_reservations.get(reservation_id)
            if dataset_id != operation.dataset_id:
                raise RuntimeError("upload admission reservation was lost")
            self._upload_reservations.pop(reservation_id)
            self._operations[operation.operation_id] = operation
            self._prune_terminal_operations()

    def release_upload(self, reservation_id: str) -> None:
        with self._lock:
            dataset_id = self._upload_reservations.pop(reservation_id, None)
            self._active_uploads.discard(reservation_id)
            if dataset_id is not None:
                self._active_datasets.discard(dataset_id)

    def update(self, operation_id: str, **changes: Any) -> None:
        with self._lock:
            operation = self._operations.get(operation_id)
            if operation is None:
                return
            for name, value in changes.items():
                setattr(operation, name, value)
            operation.updated_at = _now()
            if operation.status in (
                "mapping_required",
                "completed",
                "failed",
                "needs_investigation",
            ):
                self._active_datasets.discard(operation.dataset_id)
                self._prune_terminal_operations()

    def _prune_terminal_operations(self) -> None:
        """Bound process memory while retaining all queued/running work."""
        terminal = [
            operation_id
            for operation_id, operation in self._operations.items()
            if operation.status not in ("queued", "running")
        ]
        excess = len(self._operations) - _MAX_RETAINED_OPERATIONS
        for operation_id in terminal[:max(0, excess)]:
            self._operations.pop(operation_id, None)

    def get(self, operation_id: str) -> Optional[_Operation]:
        with self._lock:
            operation = self._operations.get(operation_id)
            if operation is None:
                return None
            return _Operation(**vars(operation))


def _is_loopback_address(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if value.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback


class _LocalSecurityMiddleware:
    """Enforce the loopback boundary and bound uploads before multipart parsing."""

    def __init__(self, app: Any, *, operation_store: _OperationStore) -> None:
        self.app = app
        self.operation_store = operation_store

    async def _reject(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Any],
        send: Callable[..., Any],
        status_code: int,
        code: str,
        message: str,
    ) -> None:
        response_headers = {
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "connect-src 'self'; img-src 'self' data:; font-src 'self'; "
                "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
            ),
        }
        if status_code in (400, 408, 413):
            response_headers["Connection"] = "close"
        response = JSONResponse(
            status_code=status_code,
            content=_error_response(code, message).model_dump(),
            headers=response_headers,
        )
        await response(scope, receive, send)

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Any],
        send: Callable[..., Any],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        raw_headers = scope.get("headers", [])
        host_values = [
            value for key, value in raw_headers if key.lower() == b"host"
        ]
        if len(host_values) != 1:
            await self._reject(
                scope,
                receive,
                send,
                403,
                "local_host_required",
                "A single loopback Host header is required.",
            )
            return
        host_header = host_values[0].decode("latin-1")
        try:
            host = urlsplit(f"//{host_header}")
            hostname = host.hostname
        except ValueError:
            hostname = None
            host = urlsplit("")
        server = scope.get("server")
        client = scope.get("client")
        if (
            hostname is None
            or host.username is not None
            or host.password is not None
            or not _is_loopback_address(hostname)
            or not isinstance(server, (tuple, list))
            or not server
            or not _is_loopback_address(server[0])
            or not isinstance(client, (tuple, list))
            or not client
            or not _is_loopback_address(client[0])
        ):
            await self._reject(
                scope,
                receive,
                send,
                403,
                "local_host_required",
                "Dashboard requests are accepted only over a loopback connection.",
            )
            return

        method = scope.get("method", "GET").upper()
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin_values = [
                value for key, value in raw_headers if key.lower() == b"origin"
            ]
            expected_origin = (
                f"{scope.get('scheme', 'http')}://{host_header}"
            ).lower()
            if (
                len(origin_values) != 1
                or origin_values[0].decode("latin-1").lower()
                != expected_origin
            ):
                await self._reject(
                    scope,
                    receive,
                    send,
                    403,
                    "cross_origin_request",
                    "A matching same-origin header is required for changes.",
                )
                return

        path = scope.get("path", "")
        segments = path.split("/")
        is_upload = (
            method == "POST"
            and len(segments) == 5
            and segments[1] == "api"
            and segments[2] == "datasets"
            and bool(segments[3])
            and segments[4] == "ingestions"
        )
        reservation_id: Optional[str] = None
        declared_length: Optional[int] = None
        if is_upload:
            lengths = [
                value for key, value in scope.get("headers", [])
                if key.lower() == b"content-length"
            ]
            if len(lengths) > 1:
                await self._reject(
                    scope,
                    receive,
                    send,
                    400,
                    "invalid_content_length",
                    "The upload request has an invalid content length.",
                )
                return
            if lengths:
                try:
                    raw_length = lengths[0].decode("ascii")
                    if not raw_length.isdecimal():
                        raise ValueError
                    declared_length = int(raw_length)
                except (UnicodeDecodeError, ValueError):
                    await self._reject(
                        scope,
                        receive,
                        send,
                        400,
                        "invalid_content_length",
                        "The upload request has an invalid content length.",
                    )
                    return
                if declared_length > _UPLOAD_REQUEST_MAX_BYTES:
                    await self._reject(
                        scope,
                        receive,
                        send,
                        413,
                        "upload_too_large",
                        "CSV exceeds the configured upload limit.",
                    )
                    return

            reservation_id = secrets.token_hex(16)
            admission_error = self.operation_store.admit_upload(
                segments[3],
                reservation_id,
            )
            if admission_error is not None:
                messages = {
                    "ingestion_already_running": (
                        409,
                        "An ingestion operation is already queued or running for this dataset.",
                    ),
                    "ingestion_queue_full": (
                        503,
                        "The local ingestion queue is full. Try again later.",
                    ),
                    "concurrent_upload_limit": (
                        503,
                        "The local upload capacity is full. Try again later.",
                    ),
                }
                status_code, admission_message = messages[admission_error]
                await self._reject(
                    scope,
                    receive,
                    send,
                    status_code,
                    admission_error,
                    admission_message,
                )
                return

        downstream_receive = receive
        if is_upload:
            request_body_ready = False
            try:
                request_body: deque[dict[str, Any]] = deque()
                received_bytes = 0
                deadline = (
                    asyncio.get_running_loop().time()
                    + _UPLOAD_BODY_TIMEOUT_SECONDS
                )
                while True:
                    remaining_time = deadline - asyncio.get_running_loop().time()
                    if remaining_time <= 0:
                        await self._reject(
                            scope,
                            receive,
                            send,
                            408,
                            "upload_receive_timeout",
                            "The upload request took too long to arrive.",
                        )
                        return
                    try:
                        asgi_message = await asyncio.wait_for(
                            receive(),
                            timeout=remaining_time,
                        )
                    except asyncio.TimeoutError:
                        await self._reject(
                            scope,
                            receive,
                            send,
                            408,
                            "upload_receive_timeout",
                            "The upload request took too long to arrive.",
                        )
                        return
                    if asgi_message.get("type") == "http.disconnect":
                        return
                    if asgi_message.get("type") != "http.request":
                        await self._reject(
                            scope,
                            receive,
                            send,
                            400,
                            "invalid_upload_body",
                            "The upload request body is invalid.",
                        )
                        return
                    received_bytes += len(asgi_message.get("body", b""))
                    if received_bytes > _UPLOAD_REQUEST_MAX_BYTES:
                        await self._reject(
                            scope,
                            receive,
                            send,
                            413,
                            "upload_too_large",
                            "CSV exceeds the configured upload request limit.",
                        )
                        return
                    request_body.append(asgi_message)
                    if not asgi_message.get("more_body", False):
                        break
                if (
                    declared_length is not None
                    and received_bytes != declared_length
                ):
                    await self._reject(
                        scope,
                        receive,
                        send,
                        400,
                        "invalid_content_length",
                        "The upload request length did not match its Content-Length.",
                    )
                    return

                async def replay_receive() -> dict[str, Any]:
                    if request_body:
                        return request_body.popleft()
                    return {"type": "http.disconnect"}

                downstream_receive = replay_receive
                request_body_ready = True
            finally:
                if not request_body_ready and reservation_id is not None:
                    self.operation_store.release_upload(reservation_id)

        async def checked_send(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                response_headers = list(message.get("headers", []))
                response_headers.extend([
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-frame-options", b"DENY"),
                    (
                        b"content-security-policy",
                        b"default-src 'self'; script-src 'self'; style-src 'self'; "
                        b"connect-src 'self'; img-src 'self' data:; font-src 'self'; "
                        b"base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
                    ),
                ])
                message["headers"] = response_headers
            await send(message)

        if reservation_id is not None:
            scope.setdefault("state", {})["dashboard_upload_reservation"] = (
                reservation_id
            )
        try:
            await self.app(scope, downstream_receive, checked_send)
        finally:
            if reservation_id is not None:
                self.operation_store.release_upload(reservation_id)


@contextmanager
def _manager_scope(
    factory: Callable[[], DatasetManager],
) -> Iterator[DatasetManager]:
    manager = factory()
    try:
        yield manager
    finally:
        manager.repo.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _response_body(response: Any) -> Any:
    return getattr(response, "body", response)


def _capability_status(
    dataset: Dataset,
) -> Optional[Literal["supported", "partial", "unsupported"]]:
    profile = dataset.capability_profile
    if profile is None:
        return None
    statuses = [
        item.status
        for item in [*profile.tools.values(), *profile.prompts.values()]
    ]
    if not statuses:
        return None
    if "unsupported" in statuses:
        return "unsupported"
    if "partial" in statuses:
        return "partial"
    return "supported"


def _dataset_response(dataset: Dataset) -> DatasetResponse:
    profile = dataset.capability_profile
    return DatasetResponse(
        dataset_id=dataset.dataset_id,
        dataset_name=dataset.dataset_name,
        description=dataset.description,
        status=dataset.status,
        currency=dataset.currency,
        allow_subunit=dataset.allow_subunit,
        locale=dataset.locale,
        document_count=dataset.document_count,
        active_index=dataset.active_index,
        active_alias=dataset.active_alias,
        last_ingested_at=dataset.last_ingested_at,
        created_at=dataset.created_at,
        updated_at=dataset.updated_at,
        capability_status=_capability_status(dataset),
        capability_profile=profile.model_dump() if profile is not None else None,
    )


def _ingestion_response(record: IngestionRecord) -> IngestionResponse:
    failed = record.status == "failed"
    capability_failed = record.capability_status == "failed"
    return IngestionResponse(
        ingestion_id=record.ingestion_id,
        dataset_id=record.dataset_id,
        source_filename=record.source_filename,
        file_hash=record.file_hash,
        staging_index=record.staging_index,
        previous_index=record.previous_index,
        previous_alias=record.previous_alias,
        document_count=record.document_count,
        status=record.status,
        error_code="ingestion_failed" if failed else None,
        failure_summary=(
            "Ingestion failed. Detailed error text is withheld because it may "
            "contain financial data."
            if failed
            else None
        ),
        capability_status=record.capability_status,
        capability_error_code=(
            "capability_recomputation_failed" if capability_failed else None
        ),
        capability_failure_summary=(
            "Capability recomputation failed. Detailed error text is withheld."
            if capability_failed
            else None
        ),
        created_at=record.created_at,
        completed_at=record.completed_at,
    )


def _safe_filename(filename: Optional[str]) -> str:
    candidate = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    candidate = _SAFE_UPLOAD_NAME_RE.sub("", candidate).strip()
    if not candidate:
        return "upload.csv"
    return candidate[:255]


def _create_upload_directory(root: Optional[Path] = None) -> Path:
    parent = root or Path(tempfile.gettempdir())
    parent.mkdir(parents=True, exist_ok=True)
    directory = parent / (
        f"financial-mcp-dashboard-{os.getpid()}-{secrets.token_hex(16)}"
    )
    directory.mkdir(mode=0o700)
    try:
        directory.chmod(0o700)
    except OSError:
        directory.rmdir()
        raise
    return directory


def _remove_generated_uploads(directory: Path) -> int:
    if (
        directory.is_symlink()
        or not directory.is_dir()
        or _UPLOAD_DIRECTORY_RE.fullmatch(directory.name) is None
    ):
        return 0
    removed = 0
    try:
        for entry in os.scandir(directory):
            if (
                _UPLOAD_FILE_RE.fullmatch(entry.name) is not None
                and entry.is_file(follow_symlinks=False)
            ):
                try:
                    Path(entry.path).unlink()
                    removed += 1
                except OSError as exc:
                    logger.warning(
                        "Could not remove an orphaned dashboard upload (%s)",
                        type(exc).__name__,
                    )
        directory.rmdir()
    except OSError as exc:
        logger.warning(
            "Could not clean dashboard upload directory (%s)",
            type(exc).__name__,
        )
    return removed


def _cleanup_orphan_upload_directories(
    root: Optional[Path] = None,
    *,
    pid_checker: Callable[[int], bool] = is_process_alive,
) -> int:
    parent = root or Path(tempfile.gettempdir())
    if not parent.is_dir():
        return 0
    removed = 0
    try:
        candidates = list(parent.iterdir())
    except OSError as exc:
        logger.warning(
            "Could not inspect dashboard upload directory root (%s)",
            type(exc).__name__,
        )
        return 0
    for directory in candidates:
        match = _UPLOAD_DIRECTORY_RE.fullmatch(directory.name)
        if (
            match is None
            or directory.is_symlink()
            or not directory.is_dir()
        ):
            continue
        try:
            process_id = int(match.group(1))
        except ValueError:
            continue
        if pid_checker(process_id):
            continue
        removed += _remove_generated_uploads(directory)
    return removed


async def _save_upload(
    file: StarletteUploadFile,
    directory: Path,
) -> tuple[Path, str, int]:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix="upload-",
        suffix=".csv",
        dir=directory,
    )
    upload_path = Path(temporary_name)
    digest = hashlib.sha256()
    total = 0
    stored = False
    try:
        with os.fdopen(descriptor, "wb") as destination:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > _UPLOAD_MAX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=_error_response(
                            "upload_too_large",
                            "CSV exceeds the configured upload limit.",
                        ).model_dump(),
                    )
                digest.update(chunk)
                destination.write(chunk)
        stored = True
        return upload_path, digest.hexdigest(), total
    finally:
        try:
            await file.close()
        finally:
            if not stored:
                try:
                    upload_path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning(
                        "Could not remove an incomplete dashboard upload (%s)",
                        type(exc).__name__,
                    )


class _DashboardMultipartParser(MultiPartParser):
    # Spool file parts to disk past 1 MiB instead of holding a second full
    # in-memory copy of a 25 MiB upload alongside the pre-parser buffer.
    spool_max_size = 1024 * 1024


async def _parse_upload_form(request: Request) -> FormData:
    parser = _DashboardMultipartParser(
        request.headers,
        request.stream(),
        max_files=1,
        max_fields=1,
        max_part_size=_MULTIPART_OVERHEAD_BYTES,
    )
    try:
        return await parser.parse()
    except MultiPartException as exc:
        raise HTTPException(
            status_code=400,
            detail=_error_response(
                "invalid_multipart",
                "The upload request is not valid multipart form data.",
            ).model_dump(),
        ) from exc


def _size_to_bytes(value: Any) -> Optional[int]:
    if not isinstance(value, str):
        return None
    match = _SIZE_RE.match(value)
    if not match:
        return None
    try:
        amount = Decimal(match.group(1))
    except InvalidOperation:
        return None
    unit = (match.group(2) or "b").lower()
    powers = {"b": 0, "kb": 1, "mb": 2, "gb": 3, "tb": 4, "pb": 5, "eb": 6}
    return int(amount * (1024 ** powers[unit]))


def _safe_mapping_resolution(
    profile: Any,
    mapping: ColumnMapping,
) -> dict[str, Any]:
    return {
        "source_columns": list(profile.header),
        "automatic_mapping": dict(mapping.source_to_canonical),
        "required_canonical_fields": list(REQUIRED_CANONICAL),
        "allowed_canonical_fields": list(ALIAS_TABLE),
        "issues": [
            {
                "canonical": issue.canonical,
                "issue": issue.issue,
                "detail": issue.detail,
            }
            for issue in mapping.issues
        ],
    }


def _resolve_user_mapping(
    csv_path: str,
    choices: dict[str, str],
) -> tuple[ColumnMapping, dict[str, str]]:
    profile = profile_file(csv_path)
    mapping = auto_map(profile)
    headers = set(profile.header)
    allowed = set(ALIAS_TABLE)

    for source, canonical in choices.items():
        if source not in headers:
            raise DashboardOperationError(
                "invalid_mapping_source",
                "A mapping choice refers to a source column that is not in this CSV.",
            )
        if canonical and canonical not in allowed:
            raise DashboardOperationError(
                "invalid_mapping_target",
                "A mapping choice refers to an unsupported canonical field.",
            )

    targets = [target for target in choices.values() if target]
    if len(targets) != len(set(targets)):
        raise DashboardOperationError(
            "duplicate_canonical_mapping",
            "Each canonical field can be assigned to at most one source column.",
        )
    mapping = resolve_ambiguities(mapping, choices)
    final_targets = list(mapping.source_to_canonical.values())
    if len(final_targets) != len(set(final_targets)):
        raise DashboardOperationError(
            "duplicate_canonical_mapping",
            "Each canonical field can be assigned to at most one source column.",
        )
    if not mapping.issues:
        mapping.auto = False
    hints = {
        column["name"]: column["value_type_hint"]
        for column in profile.columns
    }
    return mapping, hints


def _mapping_required_payload(exc: MappingRequired) -> dict[str, Any]:
    return _safe_mapping_resolution(exc.profile, exc.mapping)


def _durable_ingestion_state(
    manager_factory: Callable[[], DatasetManager],
    ingestion_id: Optional[str],
) -> Optional[tuple[IngestionRecord, Optional[Dataset]]]:
    """Read-only snapshot of the durable attempt; never mutates registry."""
    if not ingestion_id:
        return None
    try:
        with _manager_scope(manager_factory) as manager:
            record = manager.repo.get_ingestion(ingestion_id)
            if record is None:
                return None
            try:
                dataset: Optional[Dataset] = manager.get_dataset(record.dataset_id)
            except DatasetNotFound:
                dataset = None
            return record, dataset
    except Exception as exc:  # noqa: BLE001 — inspection is best-effort
        logger.warning(
            "Could not inspect durable ingestion state (%s)",
            type(exc).__name__,
        )
        return None


def _needs_investigation(
    store: _OperationStore,
    operation_id: str,
    *,
    ingestion_id: Optional[str],
    document_count: Optional[int],
    error_code: str,
    message: str,
) -> None:
    store.update(
        operation_id,
        status="needs_investigation",
        ingestion_id=ingestion_id,
        document_count=document_count,
        error_code=error_code,
        message=message,
    )


def _process_upload(
    app: FastAPI,
    *,
    operation_id: str,
    dataset_id: str,
    source_filename: str,
    upload_path: Path,
    file_hash: str,
    mapping_choices: Optional[dict[str, str]],
    ingestion_callable: Callable[..., Any],
) -> None:
    store: _OperationStore = app.state.operation_store
    manager_factory: Callable[[], DatasetManager] = app.state.manager_factory
    store.update(operation_id, status="running", message="Ingestion is running.")
    try:
        mapping: Optional[ColumnMapping] = None
        hints: Optional[dict[str, str]] = None
        if mapping_choices is not None:
            mapping, hints = _resolve_user_mapping(
                str(upload_path), mapping_choices,
            )
            if mapping.issues:
                store.update(
                    operation_id,
                    status="mapping_required",
                    error_code="mapping_required",
                    message="Resolve the remaining CSV mapping issues and upload again.",
                    mapping_resolution=_safe_mapping_resolution(
                        profile_file(str(upload_path)), mapping,
                    ),
                )
                return

        result = ingestion_callable(
            str(upload_path),
            dataset_id,
            mapping=mapping,
            file_hash=file_hash,
            source_filename=source_filename,
            value_type_hints=hints,
        )
        metadata_is_consistent = (
            result.success
            and result.ingestion_id is not None
            and result.metadata_persistence == "ok"
            and result.capability_recomputation == "ok"
            and result.metadata_consistency == "consistent"
        )
        if metadata_is_consistent:
            store.update(
                operation_id,
                status="completed",
                ingestion_id=result.ingestion_id,
                document_count=result.indexed_docs,
                message="Ingestion completed successfully.",
            )
            return

        durable = _durable_ingestion_state(manager_factory, result.ingestion_id)
        durable_record = durable[0] if durable is not None else None
        durable_dataset = durable[1] if durable is not None else None
        left_for_recovery = (
            isinstance(result.metadata_persistence, str)
            and result.metadata_persistence.startswith("left for recovery")
        )
        durable_open = (
            durable_record is not None and durable_record.status == "in_progress"
        )
        durable_ingesting = (
            durable_dataset is not None
            and durable_dataset.status == "ingesting"
        )
        if result.success:
            _needs_investigation(
                store,
                operation_id,
                ingestion_id=result.ingestion_id,
                document_count=result.indexed_docs,
                error_code="metadata_inconsistent",
                message=(
                    "Elasticsearch ingestion may have succeeded, but registry "
                    "metadata or capability state is not confirmed. Inspect "
                    "durable ingestion history before taking further action."
                ),
            )
        elif left_for_recovery or durable_open or durable_ingesting:
            _needs_investigation(
                store,
                operation_id,
                ingestion_id=result.ingestion_id,
                document_count=(
                    durable_record.document_count
                    if durable_record is not None
                    else result.indexed_docs
                ),
                error_code="ingestion_state_ambiguous",
                message=(
                    "The durable ingestion attempt is still open and the alias "
                    "outcome is ambiguous. Do not retry; inspect durable "
                    "ingestion history and reconcile manually."
                ),
            )
        else:
            store.update(
                operation_id,
                status="failed",
                ingestion_id=result.ingestion_id,
                error_code="ingestion_failed",
                message=(
                    "Ingestion failed. Inspect the durable ingestion history "
                    "for this dataset."
                ),
            )
    except MappingRequired as exc:
        store.update(
            operation_id,
            status="mapping_required",
            error_code="mapping_required",
            message="Resolve the CSV column mapping and upload the file again.",
            mapping_resolution=_mapping_required_payload(exc),
        )
    except DashboardOperationError as exc:
        store.update(
            operation_id,
            status="failed",
            error_code=exc.code,
            message=exc.message,
        )
    except Exception as exc:
        logger.warning(
            "Dashboard operation %s failed (%s)",
            operation_id,
            type(exc).__name__,
        )
        # Admission control guarantees one active attempt per dataset, so any
        # open durable record for this dataset belongs to this operation.
        latest: Optional[IngestionRecord] = None
        try:
            with _manager_scope(manager_factory) as manager:
                latest = manager.latest_ingestion(dataset_id)
        except Exception as inspect_exc:  # noqa: BLE001 — inspection is best-effort
            logger.warning(
                "Could not inspect durable ingestion history after worker "
                "failure (%s)",
                type(inspect_exc).__name__,
            )
        if latest is not None and latest.status == "in_progress":
            _needs_investigation(
                store,
                operation_id,
                ingestion_id=latest.ingestion_id,
                document_count=latest.document_count,
                error_code="ingestion_state_ambiguous",
                message=(
                    "The ingestion worker raised an error while the durable "
                    "attempt remained open. Do not retry; inspect durable "
                    "ingestion history and reconcile manually."
                ),
            )
        else:
            store.update(
                operation_id,
                status="failed",
                ingestion_id=latest.ingestion_id if latest is not None else None,
                error_code="ingestion_failed",
                message="Ingestion failed. Sensitive details are withheld.",
            )
    finally:
        try:
            upload_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "Could not remove temporary upload for operation %s (%s)",
                operation_id,
                type(exc).__name__,
            )


def _runtime_response() -> RuntimeResponse:
    timeout = heartbeat_timeout_seconds()
    instances = [
        RuntimeInstanceResponse.model_validate(item)
        for item in discover_runtime_instances(timeout_seconds=timeout)
    ]
    status: Literal["active", "stale", "not_observed"] = "not_observed"
    if instances:
        status = (
            "active"
            if any(item.status == "active" for item in instances)
            else "stale"
        )
    return RuntimeResponse(
        status=status,
        observed_at=_now(),
        heartbeat_timeout_seconds=timeout,
        instances=instances,
        note=(
            "Process heartbeat only; it does not verify the Claude Desktop "
            "MCP JSON-RPC session."
        ),
    )


def _alias_targets(client: Elasticsearch) -> dict[str, list[str]]:
    try:
        response = client.indices.get_alias(index="financial-*")
    except NotFoundError:
        return {}
    body = _response_body(response)
    result: dict[str, list[str]] = {}
    if not isinstance(body, dict):
        return result
    for index_name, data in body.items():
        aliases = data.get("aliases", {}) if isinstance(data, dict) else {}
        if isinstance(aliases, dict):
            for alias in aliases:
                result.setdefault(str(alias), []).append(str(index_name))
    return result


def _index_rows(
    client: Elasticsearch,
    datasets: list[Dataset],
) -> list[IndexResponse]:
    response = client.cat.indices(
        index="financial-*",
        format="json",
        h=(
            "health,status,index,uuid,pri,rep,docs.count,docs.deleted,"
            "store.size,pri.store.size"
        ),
    )
    body = _response_body(response)
    if not isinstance(body, list):
        raise ValueError("Elasticsearch returned an invalid index catalog")

    aliases = _alias_targets(client)
    active_targets: dict[str, list[str]] = {}
    for dataset in datasets:
        if dataset.status != "active":
            continue
        active_alias = dataset.active_alias or dataset_alias(dataset.dataset_id)
        for index_name in aliases.get(active_alias, []):
            active_targets.setdefault(index_name, []).append(
                f"{dataset.dataset_id}:{active_alias}"
            )

    rows: list[IndexResponse] = []
    for item in body:
        if not isinstance(item, dict) or not item.get("index"):
            continue
        index_name = str(item["index"])
        rows.append(
            IndexResponse(
                health=str(item.get("health", "unknown")),
                status=str(item.get("status", "unknown")),
                index=index_name,
                uuid=str(item.get("uuid", "")),
                primary_shards=_parse_int(item.get("pri")),
                replica_shards=_parse_int(item.get("rep")),
                docs_count=_parse_int(item.get("docs.count")),
                docs_deleted=_parse_int(item.get("docs.deleted")),
                store_size_bytes=_size_to_bytes(item.get("store.size")),
                primary_store_size_bytes=_size_to_bytes(
                    item.get("pri.store.size")
                ),
                active_alias_targets=active_targets.get(index_name, []),
            )
        )
    rows.sort(key=lambda row: row.index)
    return rows


def _parse_int(value: Any) -> Optional[int]:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _error_response(code: str, message: str) -> ErrorResponse:
    return ErrorResponse(code=code, error=message)


def create_app(
    *,
    manager_factory: Callable[[], DatasetManager] = DatasetManager,
    es_client_factory: Callable[[], Optional[Elasticsearch]] = create_es_client,
    ingestion_callable: Callable[..., Any] = ingest_dataset_csv,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        # A single ingestion worker keeps ingest.py's per-process manager
        # usage confined to one thread while HTTP requests remain responsive.
        _cleanup_orphan_upload_directories()
        upload_directory = _create_upload_directory()
        application.state.upload_directory = upload_directory
        application.state.ingestion_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="financial-mcp-ingestion",
        )
        try:
            yield
        finally:
            try:
                application.state.ingestion_executor.shutdown(
                    wait=True,
                    cancel_futures=False,
                )
            finally:
                _remove_generated_uploads(upload_directory)

    application = FastAPI(
        title="Financial MCP Operations Dashboard",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    operation_store = _OperationStore()
    application.state.operation_store = operation_store
    application.state.manager_factory = manager_factory
    application.add_middleware(
        _LocalSecurityMiddleware,
        operation_store=operation_store,
    )
    application.mount(
        "/static",
        StaticFiles(directory=str(FRONTEND_DIR)),
        name="static",
    )

    @application.exception_handler(RequestValidationError)
    async def invalid_request(
        _request: Request,
        _exc: RequestValidationError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=_error_response(
                "invalid_request",
                "Request parameters are invalid.",
            ).model_dump(),
        )

    @application.exception_handler(Exception)
    async def unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.warning(
            "Dashboard request failed unexpectedly (%s)",
            type(exc).__name__,
        )
        return JSONResponse(
            status_code=500,
            content=_error_response(
                "dashboard_error",
                "The dashboard request failed. Sensitive details are withheld.",
            ).model_dump(),
        )

    @application.get("/", include_in_schema=False)
    def frontend() -> FileResponse:
        return FileResponse(FRONTEND_DIR / "index.html")

    @application.get("/api/health", response_model=HealthResponse)
    def get_health() -> HealthResponse:
        checked_at = _now()
        sqlite_health = ServiceHealth(status="ok")
        es_health = ServiceHealth(status="ok")

        corrupt_count = 0
        try:
            with _manager_scope(manager_factory) as manager:
                _datasets, metadata_errors = manager.list_datasets_with_errors()
                corrupt_count = len(metadata_errors)
        except Exception as exc:
            logger.warning("Dashboard SQLite health check failed (%s)", type(exc).__name__)
            sqlite_health = ServiceHealth(
                status="unavailable",
                error_code="sqlite_unavailable",
                message="SQLite registry is unavailable.",
            )

        client: Optional[Elasticsearch] = None
        try:
            client = es_client_factory()
            if client is None:
                raise ConnectionError("Elasticsearch client unavailable")
            health = _response_body(
                client.options(request_timeout=5).cluster.health()
            )
            cluster_status = (
                str(health.get("status", "unknown"))
                if isinstance(health, dict)
                else "unknown"
            )
            es_health = ServiceHealth(
                status="ok" if cluster_status == "green" else "degraded",
                error_code=(
                    "elasticsearch_cluster_red"
                    if cluster_status == "red"
                    else None
                ),
                message=(
                    "Elasticsearch cluster reports red health."
                    if cluster_status == "red"
                    else None
                ),
                cluster_status=cluster_status,
            )
        except Exception as exc:
            logger.warning(
                "Dashboard Elasticsearch health check failed (%s)",
                type(exc).__name__,
            )
            es_health = ServiceHealth(
                status="unavailable",
                error_code="elasticsearch_unavailable",
                message="Elasticsearch is unavailable.",
            )
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception as exc:
                    logger.warning(
                        "Could not close Elasticsearch health client (%s)",
                        type(exc).__name__,
                    )

        overall: Literal["ok", "degraded"] = (
            "ok"
            if (
                sqlite_health.status == "ok"
                and es_health.status == "ok"
                and corrupt_count == 0
            )
            else "degraded"
        )
        return HealthResponse(
            status=overall,
            checked_at=checked_at,
            dashboard=ServiceHealth(status="ok"),
            sqlite=sqlite_health,
            elasticsearch=es_health,
            metadata=ServiceHealth(
                status="degraded" if corrupt_count else "ok",
                error_code="dataset_metadata_corrupt" if corrupt_count else None,
                message=(
                    "One or more dataset rows have corrupt metadata."
                    if corrupt_count else None
                ),
            ),
            corrupt_dataset_count=corrupt_count,
            upload_max_bytes=_UPLOAD_MAX_BYTES,
        )

    @application.get("/api/ready")
    def get_ready() -> JSONResponse:
        health = get_health()
        infrastructure_ready = (
            health.sqlite.status == "ok"
            and health.elasticsearch.status != "unavailable"
        )
        return JSONResponse(
            status_code=200 if infrastructure_ready else 503,
            content={
                "status": "ready" if infrastructure_ready else "not_ready",
                "checked_at": health.checked_at,
                "metadata": health.metadata.model_dump(),
                "corrupt_dataset_count": health.corrupt_dataset_count,
            },
        )

    @application.get("/api/datasets")
    def list_datasets() -> dict[str, Any]:
        # Corrupt locale/profile rows are isolated instead of poisoning the
        # whole listing; healthy datasets remain reachable and corrupt rows
        # are surfaced as explicit metadata errors.
        # Phase 9.2: two-source listing.  Corrupt rows are isolated and
        # classified from the raw identity projection (never reconstructed
        # into a Dataset), so a bad locale can never poison the healthy
        # listing and a corrupt row stays visible with its persisted
        # identity columns alongside its error.
        with _manager_scope(manager_factory) as manager:
            datasets, metadata_errors = manager.list_datasets_with_errors()
            identities = {
                row["dataset_id"]: row
                for row in manager.list_dataset_identities()
            }
        active = [dataset for dataset in datasets if dataset.status == "active"]
        payload: dict[str, Any] = {
            "count": len(datasets),
            "active_count": len(active),
            "active_document_count": sum(
                dataset.document_count for dataset in active
            ),
            "datasets": [_dataset_response(dataset).model_dump() for dataset in datasets],
        }
        if metadata_errors:
            error_entries = []
            for exc in metadata_errors:
                row = identities.get(exc.dataset_id, {})
                entry = {
                    "dataset_id": exc.dataset_id,
                    "dataset_name": row.get("dataset_name"),
                    "source_filename": row.get("source_filename"),
                    "status": row.get("status"),
                    "locale": row.get("locale"),
                    "metadata_field": (
                        "locale" if isinstance(exc, CorruptLocaleError)
                        else "capability_profile"
                    ),
                    "error": (
                        f"Dataset {exc.dataset_id!r} has corrupt metadata."
                    ),
                }
                error_entries.append(entry)
            payload["metadata_errors"] = error_entries
        return payload

    @application.post(
        "/api/datasets",
        response_model=DatasetResponse,
        status_code=201,
    )
    def create_dataset(payload: DatasetCreateRequest) -> DatasetResponse:
        try:
            with _manager_scope(manager_factory) as manager:
                dataset = manager.create_dataset(
                    name=payload.name.strip(),
                    description=payload.description,
                    source_filename=payload.source_filename or None,
                    currency=payload.currency,
                    allow_subunit=payload.allow_subunit,
                    locale=payload.locale,
                )
                return _dataset_response(dataset)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=_error_response("invalid_dataset", str(exc)).model_dump(),
            ) from exc

    @application.get(
        "/api/datasets/{dataset_id}/ingestions",
    )
    def get_dataset_ingestions(dataset_id: str) -> dict[str, Any]:
        with _manager_scope(manager_factory) as manager:
            try:
                manager.get_dataset(dataset_id)
            except DatasetNotFound as exc:
                raise HTTPException(
                    status_code=404,
                    detail=_error_response(
                        "dataset_not_found",
                        "Dataset was not found.",
                    ).model_dump(),
                ) from exc
            except CorruptDatasetRowError as exc:
                raise HTTPException(
                    status_code=409,
                    detail=_error_response(
                        "dataset_metadata_error",
                        f"Dataset {exc.dataset_id!r} has corrupt metadata.",
                    ).model_dump(),
                ) from exc
            records = manager.ingestion_history(dataset_id)
        return {
            "dataset_id": dataset_id,
            "count": len(records),
            "records": [
                _ingestion_response(record).model_dump() for record in records
            ],
        }

    @application.post(
        "/api/datasets/{dataset_id}/ingestions",
        response_model=OperationResponse,
        status_code=202,
        responses={
            400: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    async def submit_ingestion(
        dataset_id: str,
        request: Request,
    ) -> OperationResponse:
        reservation_id = getattr(
            request.state,
            "dashboard_upload_reservation",
            None,
        )
        if not isinstance(reservation_id, str):
            raise HTTPException(
                status_code=503,
                detail=_error_response(
                    "upload_admission_missing",
                    "The upload could not reserve local processing capacity.",
                ).model_dump(),
            )

        upload_path: Optional[Path] = None
        form: Optional[FormData] = None
        transferred_to_worker = False
        store: _OperationStore = application.state.operation_store
        try:
            form = await _parse_upload_form(request)
            file_value = form.get("file")
            if not isinstance(file_value, StarletteUploadFile):
                raise HTTPException(
                    status_code=400,
                    detail=_error_response(
                        "csv_required",
                        "Upload a file with a .csv extension.",
                    ).model_dump(),
                )
            upload_file = file_value
            mapping_value = form.get("mapping_choices")
            if mapping_value is not None and not isinstance(mapping_value, str):
                raise HTTPException(
                    status_code=422,
                    detail=_error_response(
                        "invalid_mapping",
                        "Mapping choices must be a JSON object.",
                    ).model_dump(),
                )

            source_filename = _safe_filename(upload_file.filename)
            if not source_filename.lower().endswith(".csv"):
                raise HTTPException(
                    status_code=400,
                    detail=_error_response(
                        "csv_required",
                        "Upload a file with a .csv extension.",
                    ).model_dump(),
                )

            choices: Optional[dict[str, str]] = None
            if mapping_value is not None:
                try:
                    parsed = json.loads(mapping_value)
                except json.JSONDecodeError as exc:
                    raise HTTPException(
                        status_code=422,
                        detail=_error_response(
                            "invalid_mapping",
                            "Mapping choices must be a JSON object.",
                        ).model_dump(),
                    ) from exc
                if (
                    not isinstance(parsed, dict)
                    or any(
                        not isinstance(key, str) or not isinstance(value, str)
                        for key, value in parsed.items()
                    )
                ):
                    raise HTTPException(
                        status_code=422,
                        detail=_error_response(
                            "invalid_mapping",
                            "Mapping choices must map source-column names to canonical names.",
                        ).model_dump(),
                    )
                choices = parsed

            with _manager_scope(manager_factory) as manager:
                try:
                    dataset = manager.get_dataset(dataset_id)
                except DatasetNotFound as exc:
                    raise HTTPException(
                        status_code=404,
                        detail=_error_response(
                            "dataset_not_found",
                            "Dataset was not found.",
                        ).model_dump(),
                    ) from exc
                except CorruptDatasetRowError as exc:
                    raise HTTPException(
                        status_code=409,
                        detail=_error_response(
                            "dataset_metadata_error",
                            f"Dataset {exc.dataset_id!r} has corrupt metadata.",
                        ).model_dump(),
                    ) from exc
                if (
                    choices is not None
                    and dataset.column_mapping
                    and not dataset.column_mapping.get("auto", False)
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=_error_response(
                            "manual_mapping_is_authoritative",
                            "This dataset has a persisted manual mapping. "
                            "Mapping changes require a separate supported workflow.",
                        ).model_dump(),
                    )

            upload_path, file_hash, _file_size = await _save_upload(
                upload_file,
                request.app.state.upload_directory,
            )
            assert upload_path is not None
            operation = _Operation(
                operation_id=f"op_{secrets.token_hex(16)}",
                dataset_id=dataset_id,
                source_filename=source_filename,
                status="queued",
                created_at=_now(),
                updated_at=_now(),
            )
            store.accept_upload(reservation_id, operation)
            executor: ThreadPoolExecutor = application.state.ingestion_executor
            try:
                future: Future[None] = executor.submit(
                    _process_upload,
                    application,
                    operation_id=operation.operation_id,
                    dataset_id=dataset_id,
                    source_filename=source_filename,
                    upload_path=upload_path,
                    file_hash=file_hash,
                    mapping_choices=choices,
                    ingestion_callable=ingestion_callable,
                )
            except RuntimeError as exc:
                store.update(
                    operation.operation_id,
                    status="failed",
                    error_code="worker_unavailable",
                    message="The ingestion worker is unavailable.",
                )
                raise HTTPException(
                    status_code=503,
                    detail=_error_response(
                        "worker_unavailable",
                        "The ingestion worker is unavailable.",
                    ).model_dump(),
                ) from exc
            future.add_done_callback(
                lambda completed: _finish_unexpected_worker_error(
                    store,
                    operation.operation_id,
                    completed,
                    upload_path,
                    manager_factory,
                )
            )
            transferred_to_worker = True
            return _operation_response(operation)
        except OSError as exc:
            logger.warning(
                "Could not store dashboard upload (%s)",
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=500,
                detail=_error_response(
                    "upload_failed",
                    "The uploaded CSV could not be stored for processing.",
                ).model_dump(),
            ) from exc
        finally:
            if not transferred_to_worker and upload_path is not None:
                try:
                    upload_path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning(
                        "Could not remove an unqueued dashboard upload (%s)",
                        type(exc).__name__,
                    )
            if form is not None:
                await form.close()

    @application.get("/api/datasets/{dataset_id}")
    def get_dataset(dataset_id: str) -> DatasetResponse:
        with _manager_scope(manager_factory) as manager:
            try:
                dataset = manager.get_dataset(dataset_id)
            except DatasetNotFound as exc:
                raise HTTPException(
                    status_code=404,
                    detail=_error_response(
                        "dataset_not_found",
                        "Dataset was not found.",
                    ).model_dump(),
                ) from exc
            except CorruptDatasetRowError as exc:
                raise HTTPException(
                    status_code=409,
                    detail=_error_response(
                        "dataset_metadata_error",
                        f"Dataset {exc.dataset_id!r} has corrupt metadata.",
                    ).model_dump(),
                ) from exc
        return _dataset_response(dataset)

    @application.get("/api/ingestions/{ingestion_id}")
    def get_ingestion(ingestion_id: str) -> IngestionResponse:
        with _manager_scope(manager_factory) as manager:
            record = manager.repo.get_ingestion(ingestion_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail=_error_response(
                    "ingestion_not_found",
                    "Ingestion attempt was not found.",
                ).model_dump(),
            )
        return _ingestion_response(record)

    @application.get("/api/elasticsearch/indices")
    def get_elasticsearch_indices() -> dict[str, Any]:
        with _manager_scope(manager_factory) as manager:
            datasets, _metadata_errors = manager.list_datasets_with_errors()
        client: Optional[Elasticsearch] = None
        try:
            client = es_client_factory()
            if client is None:
                raise ConnectionError("Elasticsearch client unavailable")
            indices = _index_rows(client, datasets)
            return {
                "physical_index_count": len(indices),
                "indices": [item.model_dump() for item in indices],
            }
        except Exception as exc:
            logger.warning(
                "Dashboard index catalog failed (%s)",
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=503,
                detail=_error_response(
                    "elasticsearch_unavailable",
                    "Elasticsearch index metadata is unavailable.",
                ).model_dump(),
            ) from exc
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception as exc:
                    logger.warning(
                        "Could not close Elasticsearch index client (%s)",
                        type(exc).__name__,
                    )

    @application.get("/api/mcp/runtime", response_model=RuntimeResponse)
    def get_mcp_runtime() -> RuntimeResponse:
        return _runtime_response()

    @application.get(
        "/api/jobs/{operation_id}",
        response_model=OperationResponse,
    )
    def get_job(operation_id: str) -> OperationResponse:
        operation = application.state.operation_store.get(operation_id)
        if operation is None:
            raise HTTPException(
                status_code=404,
                detail=_error_response(
                    "operation_not_found",
                    "This temporary dashboard job is no longer available. "
                    "Check durable ingestion history; an in-progress attempt "
                    "requires investigation and is never reconciled automatically.",
                ).model_dump(),
            )
        return _operation_response(operation)

    return application


def _finish_unexpected_worker_error(
    store: _OperationStore,
    operation_id: str,
    future: Future[None],
    upload_path: Path,
    manager_factory: Callable[[], DatasetManager],
) -> None:
    try:
        future.result()
    except Exception as exc:
        try:
            upload_path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            logger.warning(
                "Could not remove an interrupted dashboard upload (%s)",
                type(cleanup_error).__name__,
            )
        logger.warning(
            "Dashboard ingestion worker terminated unexpectedly for %s (%s)",
            operation_id,
            type(exc).__name__,
        )
        operation = store.get(operation_id)
        durable = _durable_ingestion_state(
            manager_factory,
            operation.ingestion_id if operation is not None else None,
        )
        durable_record = durable[0] if durable is not None else None
        if durable_record is not None and durable_record.status == "in_progress":
            _needs_investigation(
                store,
                operation_id,
                ingestion_id=durable_record.ingestion_id,
                document_count=durable_record.document_count,
                error_code="ingestion_state_ambiguous",
                message=(
                    "The ingestion worker stopped while the durable attempt "
                    "remained open. Do not retry; inspect durable ingestion "
                    "history and reconcile manually."
                ),
            )
        else:
            store.update(
                operation_id,
                status="failed",
                error_code="worker_failed",
                message="The ingestion worker stopped unexpectedly.",
            )


def _operation_response(operation: _Operation) -> OperationResponse:
    return OperationResponse(
        operation_id=operation.operation_id,
        dataset_id=operation.dataset_id,
        status=operation.status,  # type: ignore[arg-type]
        created_at=operation.created_at,
        updated_at=operation.updated_at,
        source_filename=operation.source_filename,
        ingestion_id=operation.ingestion_id,
        document_count=operation.document_count,
        error_code=operation.error_code,
        message=operation.message,
        mapping_resolution=(
            MappingResolutionResponse.model_validate(
                operation.mapping_resolution,
            )
            if operation.mapping_resolution is not None
            else None
        ),
    )


app = create_app()
