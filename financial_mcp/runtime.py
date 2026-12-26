"""Runtime heartbeat records for independently launched MCP processes."""

import asyncio
import errno
import json
import logging
import os
import tempfile
import uuid
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def runtime_directory() -> Path:
    configured = os.getenv("FINANCIAL_MCP_RUNTIME_DIR")
    if configured:
        return Path(configured).expanduser()
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "financial-mcp" / "runtime"
    return Path.home() / ".local" / "state" / "financial-mcp" / "runtime"


def heartbeat_timeout_seconds() -> float:
    raw = os.getenv("FINANCIAL_MCP_HEARTBEAT_TIMEOUT_SECONDS", "30")
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(
            "FINANCIAL_MCP_HEARTBEAT_TIMEOUT_SECONDS must be a positive number"
        ) from exc
    if value <= 0:
        raise ValueError(
            "FINANCIAL_MCP_HEARTBEAT_TIMEOUT_SECONDS must be a positive number"
        )
    return value


def heartbeat_interval_seconds() -> float:
    raw = os.getenv("FINANCIAL_MCP_HEARTBEAT_INTERVAL_SECONDS", "5")
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(
            "FINANCIAL_MCP_HEARTBEAT_INTERVAL_SECONDS must be a positive number"
        ) from exc
    if value <= 0 or value >= heartbeat_timeout_seconds():
        raise ValueError(
            "FINANCIAL_MCP_HEARTBEAT_INTERVAL_SECONDS must be positive and "
            "less than the heartbeat timeout"
        )
    return value


def _package_version() -> str:
    try:
        return version("financial-mcp")
    except PackageNotFoundError:
        return "unknown"


class RuntimeHeartbeat:
    """Create, refresh, and remove only this process instance's record."""

    def __init__(
        self,
        directory: Optional[Path] = None,
        *,
        interval_seconds: Optional[float] = None,
        process_id: Optional[int] = None,
        instance_id: Optional[str] = None,
        package_version: Optional[str] = None,
    ) -> None:
        self.directory = directory or runtime_directory()
        self.interval_seconds = (
            interval_seconds
            if interval_seconds is not None
            else heartbeat_interval_seconds()
        )
        if self.interval_seconds <= 0:
            raise ValueError("heartbeat interval must be positive")
        self.process_id = process_id if process_id is not None else os.getpid()
        self.instance_id = instance_id or uuid.uuid4().hex
        self.package_version = package_version or _package_version()
        self.started_at = _timestamp(_utcnow())
        self.path = self.directory / (
            f"mcp-{self.process_id}-{self.instance_id}.json"
        )
        self._task: Optional[asyncio.Task[None]] = None
        self._record_written = False

    async def __aenter__(self) -> "RuntimeHeartbeat":
        # Heartbeat is best-effort observability; failures must not block MCP startup.
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._write_record()
        except Exception as exc:  # noqa: BLE001 — best-effort observability only
            logger.warning(
                "Could not initialize MCP runtime heartbeat (%s)",
                type(exc).__name__,
            )
        self._task = asyncio.create_task(self._heartbeat_loop())
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        if self._task is not None:
            task = self._task
            self._task = None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning(
                    "MCP runtime heartbeat task failed (%s)",
                    type(exc).__name__,
                )
        if not self._record_written:
            return
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
            if (
                isinstance(record, dict)
                and record.get("runtime_instance_id") == self.instance_id
            ):
                self.path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001 — cleanup must never block shutdown
            logger.warning(
                "Could not remove this MCP runtime heartbeat record (%s)",
                type(exc).__name__,
            )

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                self._write_record()
            except Exception as exc:  # noqa: BLE001 — heartbeat must never kill the MCP
                logger.warning(
                    "Could not refresh MCP runtime heartbeat (%s)",
                    type(exc).__name__,
                )

    def _write_record(self) -> None:
        record = {
            "pid": self.process_id,
            "runtime_instance_id": self.instance_id,
            "started_at": self.started_at,
            "heartbeat_at": _timestamp(_utcnow()),
            "version": self.package_version,
        }
        temporary_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.directory,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as file:
                temporary_path = Path(file.name)
                json.dump(record, file, separators=(",", ":"))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary_path, self.path)
            self._record_written = True
        except OSError:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise


def is_process_alive(process_id: int) -> bool:
    """Check process liveness conservatively without terminating it."""
    if process_id <= 0:
        return False
    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        return True
    return True


def _parse_timestamp(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def discover_runtime_instances(
    directory: Optional[Path] = None,
    *,
    timeout_seconds: Optional[float] = None,
    now: Optional[datetime] = None,
    pid_checker: Callable[[int], bool] = is_process_alive,
) -> list[dict[str, Any]]:
    """Return heartbeat observations; stale files are never removed."""
    root = directory or runtime_directory()
    timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else heartbeat_timeout_seconds()
    )
    if timeout <= 0:
        raise ValueError("heartbeat timeout must be positive")
    current = (now or _utcnow()).astimezone(timezone.utc)
    if not root.is_dir():
        return []

    instances: list[dict[str, Any]] = []
    for path in sorted(root.glob("mcp-*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("Ignoring an unreadable MCP runtime heartbeat record")
            continue
        if not isinstance(record, dict):
            continue

        process_id = record.get("pid")
        instance_id = record.get("runtime_instance_id")
        started_at = _parse_timestamp(record.get("started_at"))
        heartbeat_at = _parse_timestamp(record.get("heartbeat_at"))
        if (
            not isinstance(process_id, int)
            or process_id <= 0
            or not isinstance(instance_id, str)
            or not instance_id
            or started_at is None
            or heartbeat_at is None
        ):
            continue

        heartbeat_age = max(0.0, (current - heartbeat_at).total_seconds())
        uptime = max(0.0, (current - started_at).total_seconds())
        process_alive = pid_checker(process_id)
        status = (
            "active"
            if process_alive and heartbeat_age <= timeout
            else "stale"
        )
        instances.append({
            "pid": process_id,
            "runtime_instance_id": instance_id,
            "version": str(record.get("version", "unknown")),
            "started_at": _timestamp(started_at),
            "heartbeat_at": _timestamp(heartbeat_at),
            "uptime_seconds": round(uptime, 1),
            "heartbeat_age_seconds": round(heartbeat_age, 1),
            "process_alive": process_alive,
            "status": status,
        })
    return instances
