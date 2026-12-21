"""Tests that financial_mcp.config loads .env from a deterministic project path.

The .env file is loaded from ``_PROJECT_ROOT`` (derived from config.py's own
location), not from the process cwd.  These tests verify the actual
configuration-loading behaviour without relying on a developer's real .env.
"""

import os
import subprocess
import sys

import pytest


# ---------------------------------------------------------------------------
# Static / structural checks (no subprocess)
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
# Behavioural checks via subprocess (import isolation)
# ---------------------------------------------------------------------------

class TestEnvLoadingSubprocess:
    """Run import + load in a subprocess to test actual .env discovery
    without polluting the test process environment."""

    @staticmethod
    def _run_script(script: str, env: dict, cwd: str = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_missing_env_file_does_not_crash(self, tmp_path):
        """Importing config when no .env exists must succeed silently."""
        script = (
            "import financial_mcp.config as c; "
            "print('OK', c.ES_HOST)"
        )
        # Use a cwd with no .env file
        env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
        result = self._run_script(script, env, cwd=str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "OK" in result.stdout

    def test_env_file_values_loaded(self, tmp_path):
        """Values from a .env file at the project root are picked up
        when the corresponding shell env var is absent."""
        # Write a .env next to the financial_mcp/ package
        import financial_mcp.config as cfg
        env_path = cfg._ENV_FILE
        backup_content = None
        had_file = os.path.exists(env_path)
        if had_file:
            with open(env_path, encoding="utf-8") as f:
                backup_content = f.read()
        try:
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("ES_HOST=http://from-dotenv-test:9200\n")
            script = "import financial_mcp.config as c; print(c.ES_HOST)"
            env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
            result = self._run_script(script, env)
            assert result.returncode == 0, result.stderr
            assert "http://from-dotenv-test:9200" in result.stdout
        finally:
            if had_file and backup_content is not None:
                with open(env_path, "w", encoding="utf-8") as f:
                    f.write(backup_content)
            elif not had_file:
                os.unlink(env_path)

    def test_shell_env_overrides_dotenv(self, tmp_path):
        """An existing shell env var takes precedence over a .env value."""
        import financial_mcp.config as cfg
        env_path = cfg._ENV_FILE
        backup_content = None
        had_file = os.path.exists(env_path)
        if had_file:
            with open(env_path, encoding="utf-8") as f:
                backup_content = f.read()
        try:
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("ES_HOST=http://from-dotenv:9200\n")
            script = "import financial_mcp.config as c; print(c.ES_HOST)"
            env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST",)}
            env["ES_HOST"] = "http://from-shell:9200"
            result = self._run_script(script, env)
            assert result.returncode == 0, result.stderr
            assert "http://from-shell:9200" in result.stdout
        finally:
            if had_file and backup_content is not None:
                with open(env_path, "w", encoding="utf-8") as f:
                    f.write(backup_content)
            elif not had_file:
                os.unlink(env_path)

    def test_no_env_var_leakage_between_imports(self, tmp_path):
        """A fresh subprocess must not inherit .env values from a
        previous in-process import (no module-level state leakage)."""
        script1 = "import financial_mcp.config as c; print(c.ES_HOST)"
        env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
        r1 = self._run_script(script1, env)
        r2 = self._run_script(script1, env)
        assert r1.returncode == 0
        assert r2.returncode == 0
        # Both runs must produce the same output (default or .env value)
        assert r1.stdout.strip() == r2.stdout.strip()
