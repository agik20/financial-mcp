"""Phase 9.3 — F4 / B1: SQLite registry database path resolution.

Covers the B1 acceptance points:
1. Platform-specific writable application data directory default.
2. FINANCIAL_MCP_DB_PATH override.
3. Explicit constructor db_path beats the environment.
4. Backward compatibility with a repository-root datasets.sqlite3.
5. No silent creation of an empty DB when a legacy DB exists.
6. Explicit legacy discovery/migration behavior (scripts/migrate_legacy_db.py).
7. Read-only mode=ro (never immutable=1).
8. Source checkout vs installed wheel behavior.
"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from financial_mcp.datasets.db_path import (
    ENV_VAR,
    LegacyDatabaseFoundError,
    default_data_dir,
    check_legacy_database,
    legacy_repo_root_db_path,
    resolve_db_path,
    sqlite_readonly_uri,
)
from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.repository import DatasetRepository, default_db_path

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)


def _patch_default_dir(monkeypatch, tmp_path):
    """Point the platform default at a temp dir (no real user dirs)."""
    target = tmp_path / "appdata" / "datasets.sqlite3"
    monkeypatch.setattr(
        "financial_mcp.datasets.db_path._default_platform_db_path",
        lambda: target,
    )
    return target


# -- 1. platform default ---------------------------------------------------

def test_default_is_platform_app_data_dir(monkeypatch, tmp_path):
    target = _patch_default_dir(monkeypatch, tmp_path)
    resolved = resolve_db_path()
    assert resolved == str(target)
    # Never inside the package / site-packages (F4 root cause).
    assert Path(resolved).parent != Path(__file__).resolve().parent.parent
    assert "site-packages" not in resolved


def test_default_data_dir_platform_branches(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert default_data_dir() == tmp_path / "Local" / "FinancialMCP"

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert default_data_dir().name == "financial-mcp"
    assert "Library" in str(default_data_dir())

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert default_data_dir() == tmp_path / "xdg" / "financial-mcp"


# -- 2/3. env override and precedence --------------------------------------

def test_env_var_overrides_default(monkeypatch, tmp_path):
    env_db = tmp_path / "env" / "custom.sqlite3"
    monkeypatch.setenv(ENV_VAR, str(env_db))
    assert resolve_db_path() == str(env_db)


def test_explicit_overrides_env(monkeypatch, tmp_path):
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "env.sqlite3"))
    explicit = str(tmp_path / "explicit.sqlite3")
    assert resolve_db_path(explicit) == explicit


def test_manager_explicit_db_path_beats_env(monkeypatch, tmp_path):
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "env.sqlite3"))
    explicit = str(tmp_path / "explicit.sqlite3")
    mgr = DatasetManager(db_path=explicit)
    try:
        assert mgr.repo.db_path == explicit
        assert Path(explicit).exists()
        assert not (tmp_path / "env.sqlite3").exists()
    finally:
        mgr.repo.close()


def test_env_var_is_used_when_no_explicit(monkeypatch, tmp_path):
    env_db = tmp_path / "env" / "custom.sqlite3"
    monkeypatch.setenv(ENV_VAR, str(env_db))
    repo = DatasetRepository()
    try:
        assert repo.db_path == str(env_db)
        assert env_db.exists()
    finally:
        repo.close()


def test_relative_env_var_resolved_against_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(ENV_VAR, "rel.sqlite3")
    assert resolve_db_path() == str(tmp_path / "rel.sqlite3")


# -- 4/5. legacy compatibility ---------------------------------------------

def test_legacy_repo_root_path_points_at_repo_root():
    assert legacy_repo_root_db_path() == REPO_ROOT / "datasets.sqlite3"


def test_legacy_db_blocks_silent_empty_default(monkeypatch, tmp_path):
    """B1.5: legacy DB exists + default missing -> refuse, do not create."""
    target = _patch_default_dir(monkeypatch, tmp_path)
    legacy = tmp_path / "legacy" / "datasets.sqlite3"
    monkeypatch.setattr(
        "financial_mcp.datasets.db_path.legacy_repo_root_db_path",
        lambda: legacy,
    )
    legacy.parent.mkdir(parents=True)
    DatasetRepository(str(legacy)).close()  # real legacy registry exists

    with pytest.raises(LegacyDatabaseFoundError) as excinfo:
        DatasetRepository()
    assert excinfo.value.legacy_path == str(legacy)
    assert excinfo.value.resolved_path == str(target)
    # Nothing was created at the default location.
    assert not target.exists()


def test_legacy_db_does_not_block_when_default_already_exists(monkeypatch, tmp_path):
    target = _patch_default_dir(monkeypatch, tmp_path)
    legacy = tmp_path / "legacy" / "datasets.sqlite3"
    monkeypatch.setattr(
        "financial_mcp.datasets.db_path.legacy_repo_root_db_path",
        lambda: legacy,
    )
    legacy.parent.mkdir(parents=True)
    DatasetRepository(str(legacy)).close()
    DatasetRepository(str(target)).close()  # operator already has a default DB

    repo = DatasetRepository()
    try:
        assert repo.db_path == str(target)
    finally:
        repo.close()


def test_legacy_db_does_not_block_explicit_or_env(monkeypatch, tmp_path):
    legacy = tmp_path / "legacy" / "datasets.sqlite3"
    monkeypatch.setattr(
        "financial_mcp.datasets.db_path.legacy_repo_root_db_path",
        lambda: legacy,
    )
    legacy.parent.mkdir(parents=True)
    DatasetRepository(str(legacy)).close()

    explicit = str(tmp_path / "new" / "explicit.sqlite3")
    DatasetRepository(explicit).close()
    assert Path(explicit).exists()

    env_db = tmp_path / "new" / "env.sqlite3"
    monkeypatch.setenv(ENV_VAR, str(env_db))
    DatasetRepository().close()
    assert env_db.exists()


def test_no_legacy_db_allows_fresh_default(monkeypatch, tmp_path):
    target = _patch_default_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "financial_mcp.datasets.db_path.legacy_repo_root_db_path",
        lambda: tmp_path / "does-not-exist" / "datasets.sqlite3",
    )
    repo = DatasetRepository()
    try:
        assert repo.db_path == str(target)
        assert target.exists()
        assert target.parent.is_dir()
    finally:
        repo.close()


# -- 7. read-only ----------------------------------------------------------

def test_read_only_uses_mode_ro_not_immutable(tmp_path):
    db = tmp_path / "ro.sqlite3"
    DatasetRepository(str(db)).close()

    ro = DatasetRepository(str(db), read_only=True)
    try:
        assert ro.conn.execute("SELECT 1").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            ro.conn.execute(
                "INSERT INTO _meta (key, value) VALUES ('x', 'y')"
            )
    finally:
        ro.close()


def test_read_only_missing_db_does_not_create(tmp_path):
    db = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        DatasetRepository(str(db), read_only=True)
    assert not db.exists()


@pytest.mark.parametrize("leaf", ["a # b.sqlite3", "sp ace.sqlite3", "帳簿.sqlite3"])
def test_read_only_path_uri_handles_special_characters(tmp_path, leaf):
    db = tmp_path / leaf
    DatasetRepository(str(db)).close()
    repo = DatasetRepository(str(db), read_only=True)
    try:
        assert repo.conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0] == 0
    finally:
        repo.close()


def test_read_only_uri_percent_encodes_query_and_fragment_characters(tmp_path):
    uri = sqlite_readonly_uri(str(tmp_path / "name ? #.sqlite3"))
    assert "%3F" in uri
    assert "%23" in uri
    assert uri.endswith("?mode=ro")


def test_manager_read_only_missing_db_does_not_create(tmp_path):
    db = tmp_path / "missing" / "registry.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        DatasetManager(db_path=str(db), read_only=True)
    assert not db.parent.exists()


def test_read_only_sees_concurrent_writer(tmp_path):
    """mode=ro (not immutable=1): a live DB shared with a writer is visible."""
    db = tmp_path / "live.sqlite3"
    writer = DatasetRepository(str(db))
    ro = DatasetRepository(str(db), read_only=True)
    try:
        writer.create_dataset(dataset_name="a")
        assert len(ro.list_datasets()) == 1
        writer.create_dataset(dataset_name="b")
        assert len(ro.list_datasets()) == 2
    finally:
        ro.close()
        writer.close()


# -- 8. source checkout vs installed wheel ---------------------------------

def test_source_checkout_default_not_in_repo():
    assert "site-packages" not in resolve_db_path()
    assert resolve_db_path() != str(REPO_ROOT / "datasets.sqlite3")


def test_installed_wheel_layout_resolves_to_user_dir(tmp_path):
    """Simulate an installed wheel: package under site-packages, no repo DB."""
    site = tmp_path / "site-packages"
    pkg = site / "financial_mcp"
    pkg.mkdir(parents=True)
    # The wheel layout has no repo-root datasets.sqlite3 next to site-packages.
    assert not (site.parent / "datasets.sqlite3").exists()
    assert not (site / "datasets.sqlite3").exists()
    assert "site-packages" not in resolve_db_path()


def test_subprocess_installed_style_default(tmp_path):
    """Installed-wheel layout: package copy under site-packages, no legacy DB.

    A fresh interpreter imports the copied package, so the legacy
    repository-root path resolves inside the fake site-packages (where no
    ``datasets.sqlite3`` exists) and the default resolves to the per-user
    data directory — the server never touches the source checkout DB.
    """
    import shutil

    site = tmp_path / "site-packages"
    site.mkdir()
    shutil.copytree(
        REPO_ROOT / "financial_mcp",
        site / "financial_mcp",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    env = {k: v for k, v in os.environ.items() if k != ENV_VAR}
    env["PYTHONPATH"] = str(site)
    env["LOCALAPPDATA"] = str(tmp_path / "Local")
    env["XDG_DATA_HOME"] = str(tmp_path / "xdg")
    env["HOME"] = str(tmp_path / "home")
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "from financial_mcp.datasets.repository import default_db_path; "
            "print(default_db_path())",
        ],
        capture_output=True, text=True, env=env, cwd=str(tmp_path),
    )
    assert out.returncode == 0, out.stderr
    resolved = out.stdout.strip()
    assert str(tmp_path) in resolved
    assert "site-packages" not in resolved
    assert not (site / "datasets.sqlite3").exists()


def test_legacy_detection_is_disabled_for_installed_layout(monkeypatch, tmp_path):
    site = tmp_path / "site-packages"
    module_file = site / "financial_mcp" / "datasets" / "db_path.py"
    module_file.parent.mkdir(parents=True)
    module_file.touch()
    (site / "datasets.sqlite3").touch()
    monkeypatch.setattr("financial_mcp.datasets.db_path.__file__", str(module_file))
    check_legacy_database(str(tmp_path / "user" / "datasets.sqlite3"), explicit=False)


# -- 6. explicit legacy discovery / migration ------------------------------

def test_migrate_script_discover_and_migrate(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "migrate_legacy_db", REPO_ROOT / "scripts" / "migrate_legacy_db.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    legacy = tmp_path / "legacy" / "datasets.sqlite3"
    target = tmp_path / "appdata" / "datasets.sqlite3"
    legacy.parent.mkdir(parents=True)
    src = DatasetRepository(str(legacy))
    src.create_dataset(dataset_name="kept", currency="IDR")
    src.close()

    # discovery: migration required, nothing created
    assert mod.needs_migration(legacy, target)
    assert mod.main(["--discover", "--legacy", str(legacy), "--target", str(target)]) == 2
    assert not target.exists()

    # migration: copies, source untouched
    assert mod.main(["--migrate", "--legacy", str(legacy), "--target", str(target)]) == 0
    assert target.exists() and legacy.exists()
    dst = DatasetRepository(str(target), read_only=True)
    try:
        names = [d.dataset_name for d in dst.list_datasets()]
    finally:
        dst.close()
    assert names == ["kept"]

    # after migration: discovery says no migration needed, default opens target
    assert mod.main(["--discover", "--legacy", str(legacy), "--target", str(target)]) == 0
    assert not mod.needs_migration(legacy, target)


def test_migrate_refuses_overwrite_even_with_legacy_force_argument(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "migrate_legacy_db2", REPO_ROOT / "scripts" / "migrate_legacy_db.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    legacy = tmp_path / "legacy" / "datasets.sqlite3"
    target = tmp_path / "appdata" / "datasets.sqlite3"
    legacy.parent.mkdir(parents=True)
    DatasetRepository(str(legacy)).close()
    target.parent.mkdir(parents=True)
    existing = DatasetRepository(str(target))
    existing.create_dataset(dataset_name="existing")
    existing.close()

    assert mod.migrate(legacy, target, force=False) == 1
    ro = DatasetRepository(str(target), read_only=True)
    try:
        assert [d.dataset_name for d in ro.list_datasets()] == ["existing"]
    finally:
        ro.close()
    assert mod.migrate(legacy, target, force=True) == 1
    ro = DatasetRepository(str(target), read_only=True)
    try:
        assert [d.dataset_name for d in ro.list_datasets()] == ["existing"]
    finally:
        ro.close()


def test_migrate_failure_preserves_source_and_does_not_publish_target(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "migrate_legacy_db_failure", REPO_ROOT / "scripts" / "migrate_legacy_db.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    source = tmp_path / "legacy # 帳簿.sqlite3"
    source.write_bytes(b"not a sqlite database")
    original = source.read_bytes()
    target = tmp_path / "destination" / "copy.sqlite3"
    assert mod.migrate(source, target) == 1
    assert source.read_bytes() == original
    assert not target.exists()
    assert not list(target.parent.glob("*.migrate-tmp"))
