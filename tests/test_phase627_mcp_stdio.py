"""Phase 6.2.7 — MCP stdio transport integration verification.

Starts the real ``financial_mcp.server`` as a subprocess and talks to it
through the official MCP Python SDK stdio client
(``mcp.client.stdio.stdio_client`` + ``mcp.ClientSession``).

Isolation: each test copies the package into ``tmp_path`` and runs
``python -m financial_mcp.server`` with ``cwd``/``PYTHONPATH`` pointing at
that copy and ``FINANCIAL_MCP_DB_PATH`` set to the test's own
``tmp_path/srv/datasets.sqlite3`` (Phase 9.3 / F4: the registry default is
now a per-user application data directory and is overridable via env, so
the server never touches the project database).

AC01 subprocess start + MCP initialize handshake
AC02 tool discovery via the client
AC03 healthy dataset: list_datasets / get_dataset_info / get_dataset_capabilities
AC04 malformed persisted profile -> protocol-level error, no partial list
AC05 Pydantic-invalid persisted profile -> fails closed
AC06 server + session stay usable after an error
AC07 prompt discovery + healthy monthly_report prompt
AC08 corrupted monthly_report prompt -> error, session recovers
AC09 clean session/process shutdown, no orphan, cleanup on failure
"""
from tests.dataset_fixture import persist_dataset_fixture

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import CapabilityStatus
from tests.profile_factory import make_profile

_PKG_DIR = Path(__file__).resolve().parent.parent / "financial_mcp"

#: Duplicates protocol stdout to argv[2] while launching the real server.
_LAUNCHER = (
    "import io, os, runpy, sys\n"
    "class Tee(io.RawIOBase):\n"
    " def __init__(self, fd, path):\n"
    "  self.fd = os.dup(fd); self.capture = open(path, 'ab', buffering=0)\n"
    " def writable(self): return True\n"
    " def fileno(self): return self.fd\n"
    " def write(self, data):\n"
    "  raw = bytes(data); self.capture.write(raw); os.write(self.fd, raw); return len(raw)\n"
    " def flush(self): self.capture.flush()\n"
    "sys.stdout = io.TextIOWrapper(Tee(sys.stdout.fileno(), sys.argv[2]), "
    "encoding='utf-8', write_through=True); "
    "open(sys.argv[1], 'w').write(str(os.getpid())); "
    "runpy.run_module('financial_mcp.server', run_name='__main__')"
)

_REQUEST_TIMEOUT = timedelta(seconds=30)
_PROCESS_STOP_TIMEOUT = 15.0


def _seed_healthy(mgr: DatasetManager, name: str) -> str:
    ds = mgr.create_dataset(name=name, source_filename="x.csv", currency="IDR")
    prof = make_profile(
        ds.dataset_id,
        available_fields=["transaction_date", "amount", "transaction_type"],
        tools={
            "query_transactions": CapabilityStatus(status="supported"),
            "get_spending_by_category": CapabilityStatus(status="supported"),
            "get_financial_summary": CapabilityStatus(status="supported"),
        },
        prompts={"monthly_report": CapabilityStatus(status="supported")},
        transaction_month_coverage=["2025-01"],
        coverage_computed=True,
    )
    fresh = mgr.get_dataset(ds.dataset_id)
    fresh.capability_profile = prof
    persist_dataset_fixture(mgr.repo, fresh)
    return ds.dataset_id


def _corrupt(db_path: Path, dataset_id: str, raw: str) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE datasets SET capability_profile = ? WHERE dataset_id = ?",
            (raw, dataset_id),
        )
        conn.commit()
    finally:
        conn.close()


def _tool_text(result) -> str:
    return "".join(getattr(c, "text", "") for c in result.content)


def _raw_metadata_error_frame(path: Path) -> dict:
    """Read the server's captured JSON-RPC error line from stdio."""
    for line in path.read_text(encoding="utf-8").splitlines():
        frame = json.loads(line)
        error = frame.get("error")
        data = error.get("data") if isinstance(error, dict) else None
        if isinstance(data, dict) and data.get("error") == "dataset_metadata_corrupt":
            return frame
    raise AssertionError("raw JSON-RPC metadata error response was not captured")


def _assert_no_leak(message: str, root: Path) -> None:
    """Client-facing errors must not expose internals."""
    assert "Traceback" not in message
    assert str(root) not in message
    assert str(root).replace("\\", "/") not in message
    assert "sqlite" not in message.lower()
    assert "SELECT " not in message


def _contains_message(exc: BaseException, needle: str) -> bool:
    """True when *needle* appears in *exc* or any nested exception group."""
    if needle in str(exc):
        return True
    subs = getattr(exc, "exceptions", None) or ()
    return any(_contains_message(sub, needle) for sub in subs)


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, timeout=15,
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_pid_gone(pid: int, timeout: float = _PROCESS_STOP_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        await asyncio.sleep(0.1)
    return not _pid_alive(pid)


@asynccontextmanager
async def _stdio_server(tmp_path: Path, seed):
    """Start the real server subprocess against an isolated temp DB.

    *seed* is a callable ``(mgr, db_path) -> dict`` that prepares the
    temporary registry and returns values for the test to use.
    """
    root = tmp_path / "srv"
    root.mkdir()
    shutil.copytree(
        _PKG_DIR, root / "financial_mcp",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    db_path = root / "datasets.sqlite3"

    mgr = DatasetManager(db_path=str(db_path))
    try:
        ids = seed(mgr, db_path)
    finally:
        mgr.repo.close()

    pidfile = tmp_path / "server.pid"
    protocol_capture = root / "protocol.jsonl"
    errlog_path = tmp_path / "server.stderr.log"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", _LAUNCHER, str(pidfile), str(protocol_capture)],
        cwd=str(root),
        env={
            **os.environ,
            "PYTHONPATH": str(root),
            "FINANCIAL_MCP_DB_PATH": str(db_path),
        },
    )
    errlog = open(errlog_path, "w", encoding="utf-8")
    try:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(
                read, write, read_timeout_seconds=_REQUEST_TIMEOUT,
            ) as session:
                init = await session.initialize()
                yield session, ids, root, pidfile, init
    finally:
        errlog.close()


async def _read_pid(pidfile: Path) -> int:
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text().strip())
        await asyncio.sleep(0.05)
    raise AssertionError("server did not record its PID")


class TestStdioTransport:
    """AC01–AC09 over real stdio JSON-RPC."""

    @pytest.mark.asyncio
    async def test_initialize_and_discovery(self, tmp_path):
        """AC01 + AC02: handshake, tool discovery, prompt discovery."""

        def seed(mgr, db):
            return {"good": _seed_healthy(mgr, "good")}

        async with _stdio_server(tmp_path, seed) as (session, ids, root, _, init):
            # AC01: initialize() completed inside the helper; verify the
            # server reported capabilities and identity.
            assert init.serverInfo.name == "financial-transactions"
            assert init.capabilities.tools is not None
            assert init.capabilities.prompts is not None

            # AC02: tool discovery through the client, not the registry.
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert {"list_datasets", "get_dataset_info",
                    "get_dataset_capabilities"} <= names

            # AC07 (discovery half): prompt listing.
            prompts = await session.list_prompts()
            assert "monthly_report" in {p.name for p in prompts.prompts}

    @pytest.mark.asyncio
    async def test_healthy_dataset_tools_and_prompt(self, tmp_path):
        """AC03 + AC07: healthy dataset tools and monthly_report prompt."""

        def seed(mgr, db):
            return {"good": _seed_healthy(mgr, "good")}

        async with _stdio_server(tmp_path, seed) as (session, ids, root, _, _init):
            good_id = ids["good"]

            r = await session.call_tool("list_datasets", {})
            assert not r.isError
            payload = json.loads(_tool_text(r))
            assert payload["count"] == 1
            assert payload["datasets"][0]["dataset_id"] == good_id

            r = await session.call_tool("get_dataset_info", {"dataset_id": good_id})
            assert not r.isError
            payload = json.loads(_tool_text(r))
            assert payload["dataset"]["dataset_id"] == good_id
            assert payload["dataset"]["dataset_name"] == "good"

            r = await session.call_tool(
                "get_dataset_capabilities", {"dataset_id": good_id},
            )
            assert not r.isError
            payload = json.loads(_tool_text(r))
            assert payload["dataset_id"] == good_id
            assert "transaction_date" in payload["available_fields"]
            assert payload["tools"]["query_transactions"]["status"] == "supported"

            pr = await session.get_prompt(
                "monthly_report", {"month": "2025-01", "dataset_id": good_id},
            )
            text = " ".join(m.content.text for m in pr.messages)
            assert "2025-01" in text
            assert good_id in text
            assert "PERINGATAN" not in text

    @pytest.mark.asyncio
    async def test_corrupt_profile_errors_and_recovery(self, tmp_path):
        """AC04 + AC06 + AC08: malformed profile, then recovery in-session."""

        def seed(mgr, db):
            good = _seed_healthy(mgr, "good")
            bad = _seed_healthy(mgr, "bad")
            _corrupt(db, bad, "{broken json")
            return {"good": good, "bad": bad}

        async with _stdio_server(tmp_path, seed) as (session, ids, root, _, _init):
            good_id, bad_id = ids["good"], ids["bad"]

            # Corrupt rows are isolated; healthy rows and attributable
            # metadata errors are returned together without failing the tool.
            r = await session.call_tool("list_datasets", {})
            assert not r.isError
            listing = json.loads(_tool_text(r))
            assert listing["count"] == 1
            assert listing["datasets"][0]["dataset_id"] == good_id
            assert listing["metadata_errors"][0]["dataset_id"] == bad_id
            assert listing["metadata_errors"][0]["metadata_field"] == "capability_profile"
            _assert_no_leak(_tool_text(r), root)

            r = await session.call_tool("get_dataset_info", {"dataset_id": bad_id})
            assert r.isError
            assert bad_id in _tool_text(r)
            _assert_no_leak(_tool_text(r), root)

            r = await session.call_tool(
                "get_dataset_capabilities", {"dataset_id": bad_id},
            )
            assert r.isError
            assert bad_id in _tool_text(r)

            # AC08: corrupted monthly_report prompt -> protocol error.
            with pytest.raises(McpError) as exc_info:
                await session.get_prompt(
                    "monthly_report", {"month": "2025-01", "dataset_id": bad_id},
                )
            assert exc_info.value.error.code == -32603
            pmsg = exc_info.value.error.message
            assert "dataset_metadata_corrupt" in pmsg
            assert bad_id in pmsg
            assert "capability profile" in pmsg
            assert "Buatkan laporan" not in pmsg  # no fabricated prompt
            _assert_no_leak(pmsg, root)
            raw_error = _raw_metadata_error_frame(root / "protocol.jsonl")
            assert raw_error["jsonrpc"] == "2.0"
            assert raw_error["error"]["code"] == -32603
            assert raw_error["error"]["data"]["dataset_id"] == bad_id
            assert raw_error["error"]["data"]["metadata_field"] == "capability_profile"
            assert "dataset_metadata_corrupt" in raw_error["error"]["message"]
            _assert_no_leak(json.dumps(raw_error), root)

            # AC06: same session/process still serves healthy requests.
            r = await session.call_tool("get_dataset_info", {"dataset_id": good_id})
            assert not r.isError
            assert json.loads(_tool_text(r))["dataset"]["dataset_id"] == good_id

            pr = await session.get_prompt(
                "monthly_report", {"month": "2025-01", "dataset_id": good_id},
            )
            assert "2025-01" in " ".join(m.content.text for m in pr.messages)

    @pytest.mark.asyncio
    async def test_pydantic_invalid_profile_fails_closed(self, tmp_path):
        """AC05: valid JSON that violates CapabilityProfile validation."""

        def seed(mgr, db):
            good = _seed_healthy(mgr, "good")
            bad = _seed_healthy(mgr, "bad")
            invalid = {
                "dataset_id": bad,
                "available_fields": ["transaction_date", "amount"],
                "missing_fields": ["amount"],  # overlap
            }
            _corrupt(db, bad, json.dumps(invalid))
            return {"good": good, "bad": bad}

        async with _stdio_server(tmp_path, seed) as (session, ids, root, _, _init):
            good_id, bad_id = ids["good"], ids["bad"]

            r = await session.call_tool(
                "get_dataset_capabilities", {"dataset_id": bad_id},
            )
            assert r.isError
            msg = _tool_text(r)
            assert bad_id in msg
            payload = r.structuredContent
            assert payload is not None
            assert payload["error"] == "dataset_metadata_corrupt"
            assert payload["metadata_field"] == "capability_profile"
            assert '"available_fields"' not in msg  # no persisted profile dump
            assert "status" not in payload  # no per-tool capability payload
            _assert_no_leak(msg, root)

            with pytest.raises(McpError) as prompt_exc:
                await session.get_prompt(
                    "monthly_report", {"month": "2025-01", "dataset_id": bad_id},
                )
            assert prompt_exc.value.error.code == -32603
            assert "dataset_metadata_corrupt" in prompt_exc.value.error.message
            assert prompt_exc.value.error.data["error"] == "dataset_metadata_corrupt"
            assert prompt_exc.value.error.data["metadata_field"] == "capability_profile"

            # Healthy dataset still works in the same session.
            r = await session.call_tool(
                "get_dataset_capabilities", {"dataset_id": good_id},
            )
            assert not r.isError

    @pytest.mark.asyncio
    async def test_process_lifecycle_and_cleanup(self, tmp_path):
        """AC09: clean shutdown, no orphan, cleanup on failure path."""

        def seed(mgr, db):
            return {"good": _seed_healthy(mgr, "good")}

        # Normal shutdown path.
        async with _stdio_server(tmp_path, seed) as (session, ids, root, pidfile, _init):
            pid = await _read_pid(pidfile)
            assert _pid_alive(pid)
            r = await session.call_tool("list_datasets", {})
            assert not r.isError

        assert await _wait_pid_gone(pid), "server process still alive after shutdown"

        # Failure path: an exception raised inside the context must still
        # terminate the server process.  anyio wraps it in an ExceptionGroup.
        fail_dir = tmp_path / "failcase"
        fail_dir.mkdir()
        pid2 = None
        with pytest.raises(BaseException) as exc_info:
            async with _stdio_server(fail_dir, seed) as (session, ids, root, pidfile, _init):
                pid2 = await _read_pid(pidfile)
                assert _pid_alive(pid2)
                raise RuntimeError("simulated failure")
        assert _contains_message(exc_info.value, "simulated failure")
        assert pid2 is not None
        assert await _wait_pid_gone(pid2), "server leaked after failure path"

        assert await _wait_pid_gone(pid2), "server leaked after failure path"

        # The temp DB is no longer held open by the server.
        conn = sqlite3.connect(str(fail_dir / "srv" / "datasets.sqlite3"))
        try:
            assert conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0] == 1
        finally:
            conn.close()
