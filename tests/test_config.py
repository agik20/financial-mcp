"""Tests that financial_mcp.config loads .env from a deterministic project path.

The .env file is loaded from ``_PROJECT_ROOT`` (derived from config.py's own
location), not from the process cwd.  These tests verify the actual
configuration-loading behaviour without relying on or mutating the
developer's real .env file.

Approach:
- Copy the real ``financial_mcp/config.py`` into an isolated temp package tree
- Execute it in a subprocess with controlled environment variables
- All .env files are written to unique test-owned directories (never the
  developer's project root or a shared parent)
"""

import os
import shutil
import subprocess
import sys

import pytest


# ---------------------------------------------------------------------------
# Static / structural checks (no subprocess, no .env mutation)
# ---------------------------------------------------------------------------

class TestEnvFilePathDerivation:
    """The .env path must be derived from config.py's location, not cwd."""

    def test_env_file_is_in_project_root(self):
        """_ENV_FILE points to the project root, one level above the
        financial_mcp/ package directory."""
        import financial_mcp.config as cfg

        expected = os.path.normpath(
            os.path.join(os.path.dirname(cfg.__file__), "..", ".env")
        )
        assert cfg._ENV_FILE == expected

    def test_env_file_not_in_cwd(self, tmp_path, monkeypatch):
        """Changing cwd does not change the _ENV_FILE constant."""
        import financial_mcp.config as cfg

        original_cwd = os.getcwd()
        try:
            monkeypatch.chdir(str(tmp_path))
            # The constant was computed at import time from config.py's path;
            # it must not be affected by a later cwd change.
            assert not cfg._ENV_FILE.startswith(str(tmp_path))
        finally:
            os.chdir(original_cwd)

    def test_config_module_calls_load_dotenv_with_explicit_path(self):
        """config.py must call load_dotenv with an explicit dotenv_path
        and override=False, not bare load_dotenv()."""
        import financial_mcp.config as cfg

        with open(
            os.path.join(os.path.dirname(cfg.__file__), "config.py"),
            encoding="utf-8",
        ) as f:
            src = f.read()

        assert "load_dotenv(dotenv_path=" in src
        assert "override=False" in src
        # Bare load_dotenv() with no args must NOT be present
        assert "load_dotenv()" not in src


# ---------------------------------------------------------------------------
# Hermetic subprocess checks — copies real config.py into a temp tree
# ---------------------------------------------------------------------------


def _make_isolated_tree(root: str) -> None:
    """Copy the real financial_mcp/config.py into *root* under a distinct
    package name (``_cfg_test_pkg``) so ``__file__`` in the subprocess
    resolves to the temp copy, not the installed package.

    The subprocess runs with PYTHONPATH pointing at *root* and imports
    ``_cfg_test_pkg.config``.
    """
    src = os.path.join(
        os.path.dirname(__file__), "..", "financial_mcp", "config.py"
    )
    pkg_dir = os.path.join(root, "_cfg_test_pkg")
    os.makedirs(pkg_dir, exist_ok=True)
    with open(os.path.join(pkg_dir, "__init__.py"), "w") as f:
        f.write("")
    shutil.copyfile(src, os.path.join(pkg_dir, "config.py"))


def _run_script(
    script: str, env: dict, cwd: str = None, timeout: int = 30
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _clean_env(**overrides: str) -> dict:
    """Build a subprocess env with ES_HOST/ES_API_KEY stripped, then apply
    *overrides*."""
    env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
    env.update(overrides)
    return env


class TestEnvLoadingHermetic:
    """All .env loading tests run against the real config.py in an isolated
    temp tree — the developer's .env is never touched."""

    def test_missing_env_file_does_not_crash(self, tmp_path):
        """Importing config when no .env exists must succeed silently."""
        _make_isolated_tree(str(tmp_path))
        env = _clean_env(PYTHONPATH=str(tmp_path))
        script = "import _cfg_test_pkg.config as c; print('OK', c.ES_HOST)"
        result = _run_script(script, env, cwd=str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "OK" in result.stdout
        assert "http://localhost:9200" in result.stdout

    def test_env_file_values_loaded(self, tmp_path):
        """Values from a .env at the project root are picked up when the
        corresponding shell env var is absent."""
        _make_isolated_tree(str(tmp_path))
        with open(os.path.join(str(tmp_path), ".env"), "w") as f:
            f.write("ES_HOST=http://from-dotenv-test:9200\n")
        env = _clean_env(PYTHONPATH=str(tmp_path))
        result = _run_script(
            "import _cfg_test_pkg.config as c; print(c.ES_HOST)",
            env, cwd=str(tmp_path),
        )
        assert result.returncode == 0, result.stderr
        assert "http://from-dotenv-test:9200" in result.stdout

    def test_shell_env_overrides_dotenv(self, tmp_path):
        """An existing shell env var takes precedence over a .env value."""
        _make_isolated_tree(str(tmp_path))
        with open(os.path.join(str(tmp_path), ".env"), "w") as f:
            f.write("ES_HOST=http://from-dotenv:9200\n")
        env = _clean_env(ES_HOST="http://from-shell:9200", PYTHONPATH=str(tmp_path))
        result = _run_script(
            "import _cfg_test_pkg.config as c; print(c.ES_HOST)",
            env, cwd=str(tmp_path),
        )
        assert result.returncode == 0, result.stderr
        assert "http://from-shell:9200" in result.stdout

    def test_shell_env_var_takes_precedence_no_env_file(self, tmp_path):
        """With no .env present, a shell-set ES_HOST overrides the default."""
        _make_isolated_tree(str(tmp_path))
        env = _clean_env(ES_HOST="http://shell-wins:9200", PYTHONPATH=str(tmp_path))
        result = _run_script(
            "import _cfg_test_pkg.config as c; print(c.ES_HOST)",
            env, cwd=str(tmp_path),
        )
        assert result.returncode == 0, result.stderr
        assert "http://shell-wins:9200" in result.stdout

    def test_default_env_value_when_no_es_host(self, tmp_path):
        """With no .env and no shell ES_HOST, the default is used."""
        _make_isolated_tree(str(tmp_path))
        env = _clean_env(PYTHONPATH=str(tmp_path))
        result = _run_script(
            "import _cfg_test_pkg.config as c; print(c.ES_HOST)",
            env, cwd=str(tmp_path),
        )
        assert result.returncode == 0, result.stderr
        assert "http://localhost:9200" in result.stdout

    def test_no_env_var_leakage_between_imports(self, tmp_path):
        """Two subprocess runs with the same temp tree produce the same result."""
        _make_isolated_tree(str(tmp_path))
        env = _clean_env(PYTHONPATH=str(tmp_path))
        script = "import _cfg_test_pkg.config as c; print(c.ES_HOST)"
        r1 = _run_script(script, env, cwd=str(tmp_path))
        r2 = _run_script(script, env, cwd=str(tmp_path))
        assert r1.returncode == 0, r1.stderr
        assert r2.returncode == 0, r2.stderr
        assert r1.stdout.strip() == r2.stdout.strip()

    def test_cwd_independence(self, tmp_path):
        """Subprocess launched from a different cwd still loads the temp
        tree's .env, not the real project's."""
        _make_isolated_tree(str(tmp_path))
        with open(os.path.join(str(tmp_path), ".env"), "w") as f:
            f.write("ES_HOST=http://cwd-independent:9200\n")
        env = _clean_env(PYTHONPATH=str(tmp_path))
        # Run from the parent of the temp tree, not the temp tree itself
        result = _run_script(
            "import _cfg_test_pkg.config as c; print(c.ES_HOST)",
            env, cwd=str(tmp_path.parent),
        )
        assert result.returncode == 0, result.stderr
        assert "http://cwd-independent:9200" in result.stdout

    def test_grandparent_env_not_loaded(self, tmp_path):
        """A .env in a directory two levels above the package root is NOT
        loaded.  config.py checks only ``_ENV_FILE`` (one level up from
        the package dir), never walks up to grandparent or higher.

        Structure (all inside a unique test-owned dir — no shared parent):
            tmp_path/
              .env                ← decoy grandparent, must NOT be loaded
              parent/
                _cfg_test_pkg/
                  config.py       ← copied real config.py
        """
        parent = tmp_path / "parent"
        _make_isolated_tree(str(parent))
        # Decoy .env at grandparent level (tmp_path)
        with open(str(tmp_path / ".env"), "w") as f:
            f.write("ES_HOST=http://should-not-load:9200\n")
        env = _clean_env(PYTHONPATH=str(parent))
        result = _run_script(
            "import _cfg_test_pkg.config as c; print(c.ES_HOST)",
            env, cwd=str(parent),
        )
        assert result.returncode == 0, result.stderr
        # Must be the default — the grandparent .env is not loaded
        assert "http://should-not-load:9200" not in result.stdout
        assert "http://localhost:9200" in result.stdout
