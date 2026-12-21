"""Tests that financial_mcp.config loads .env from a deterministic project path.

The .env file is loaded from ``_PROJECT_ROOT`` (derived from config.py's own
location), not from the process cwd.  These tests verify the actual
configuration-loading behaviour without relying on or mutating the
developer's real .env file.

All subprocess-based tests use a minimal config stub in a temporary
directory tree, replicating the same ``load_dotenv`` derivation pattern
as the real ``financial_mcp/config.py``.
"""

import os
import subprocess
import sys
import textwrap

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
        assert "load_dotenv()" not in src


# ---------------------------------------------------------------------------
# Hermetic subprocess checks — no real .env is touched
# ---------------------------------------------------------------------------

# A minimal config stub that replicates the real config.py's
# load_dotenv derivation so the subprocess tests exercise the same
# pattern without importing the actual financial_mcp package.
_CONFIG_STUB = textwrap.dedent("""\
    import os
    from dotenv import load_dotenv

    _PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
    _ENV_FILE = os.path.join(_PROJECT_ROOT, ".env")

    load_dotenv(dotenv_path=_ENV_FILE, override=False)

    ES_HOST: str = os.getenv("ES_HOST", "http://localhost:9200")
""")

_INIT_STUB = ""


def _write_stub(root: str) -> None:
    """Create a minimal financial_mcp/ package stub under *root*."""
    pkg_dir = os.path.join(root, "financial_mcp")
    os.makedirs(pkg_dir, exist_ok=True)
    with open(os.path.join(pkg_dir, "__init__.py"), "w", encoding="utf-8") as f:
        f.write(_INIT_STUB)
    with open(os.path.join(pkg_dir, "config.py"), "w", encoding="utf-8") as f:
        f.write(_CONFIG_STUB)


def _run_script(script: str, env: dict, cwd: str = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )


class TestEnvLoadingHermetic:
    """All .env loading tests run against a temp tree — never the real .env."""

    def test_missing_env_file_does_not_crash(self, tmp_path):
        """Importing the stub config when no .env exists must succeed silently."""
        _write_stub(str(tmp_path))
        script = "import financial_mcp.config as c; print('OK', c.ES_HOST)"
        env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
        env["PYTHONPATH"] = str(tmp_path)
        result = _run_script(script, env, cwd=str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "OK" in result.stdout

    def test_env_file_values_loaded(self, tmp_path):
        """Values from a .env at the temp project root are picked up."""
        _write_stub(str(tmp_path))
        env_file = os.path.join(str(tmp_path), ".env")
        with open(env_file, "w", encoding="utf-8") as f:
            f.write("ES_HOST=http://from-dotenv-test:9200\n")
        script = "import financial_mcp.config as c; print(c.ES_HOST)"
        env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
        env["PYTHONPATH"] = str(tmp_path)
        result = _run_script(script, env, cwd=str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "http://from-dotenv-test:9200" in result.stdout

    def test_shell_env_overrides_dotenv(self, tmp_path):
        """An existing shell env var takes precedence over a .env value."""
        _write_stub(str(tmp_path))
        env_file = os.path.join(str(tmp_path), ".env")
        with open(env_file, "w", encoding="utf-8") as f:
            f.write("ES_HOST=http://from-dotenv:9200\n")
        script = "import financial_mcp.config as c; print(c.ES_HOST)"
        env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST",)}
        env["ES_HOST"] = "http://from-shell:9200"
        env["PYTHONPATH"] = str(tmp_path)
        result = _run_script(script, env, cwd=str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "http://from-shell:9200" in result.stdout

    def test_shell_env_var_takes_precedence(self, tmp_path):
        """With no .env present, a shell-set ES_HOST overrides the default."""
        _write_stub(str(tmp_path))
        script = "import financial_mcp.config as c; print(c.ES_HOST)"
        env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
        env["ES_HOST"] = "http://shell-wins:9200"
        env["PYTHONPATH"] = str(tmp_path)
        result = _run_script(script, env, cwd=str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "http://shell-wins:9200" in result.stdout

    def test_default_env_value_when_no_es_host(self, tmp_path):
        """With no .env and no shell ES_HOST, the default is used."""
        _write_stub(str(tmp_path))
        script = "import financial_mcp.config as c; print(c.ES_HOST)"
        env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
        env["PYTHONPATH"] = str(tmp_path)
        result = _run_script(script, env, cwd=str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "http://localhost:9200" in result.stdout

    def test_no_env_var_leakage_between_imports(self, tmp_path):
        """Two subprocess runs with the same temp tree produce the same result."""
        _write_stub(str(tmp_path))
        script = "import financial_mcp.config as c; print(c.ES_HOST)"
        env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
        env["PYTHONPATH"] = str(tmp_path)
        r1 = _run_script(script, env, cwd=str(tmp_path))
        r2 = _run_script(script, env, cwd=str(tmp_path))
        assert r1.returncode == 0, r1.stderr
        assert r2.returncode == 0, r2.stderr
        assert r1.stdout.strip() == r2.stdout.strip()

    def test_cwd_independence(self, tmp_path):
        """Subprocess launched from a different cwd still loads the
        temp tree's .env, not the real project's."""
        _write_stub(str(tmp_path))
        env_file = os.path.join(str(tmp_path), ".env")
        with open(env_file, "w", encoding="utf-8") as f:
            f.write("ES_HOST=http://cwd-independent:9200\n")
        script = "import financial_mcp.config as c; print(c.ES_HOST)"
        env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
        env["PYTHONPATH"] = str(tmp_path)
        # Run from the system temp dir, not the project root
        result = _run_script(script, env, cwd=os.path.dirname(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "http://cwd-independent:9200" in result.stdout

    def test_parent_env_not_loaded(self, tmp_path):
        """A .env in a parent directory of the temp tree is NOT loaded."""
        _write_stub(str(tmp_path))
        # Write a decoy .env one level above the temp tree
        parent_env = os.path.join(str(tmp_path.parent), ".env")
        decoy_content = "ES_HOST=http://should-not-load:9200\n"
        had_parent_env = os.path.exists(parent_env)
        backup = None
        if had_parent_env:
            with open(parent_env, encoding="utf-8") as f:
                backup = f.read()
        try:
            with open(parent_env, "w", encoding="utf-8") as f:
                f.write(decoy_content)
            # No .env in the temp tree itself
            env_file = os.path.join(str(tmp_path), ".env")
            if os.path.exists(env_file):
                os.unlink(env_file)
            script = "import financial_mcp.config as c; print(c.ES_HOST)"
            env = {k: v for k, v in os.environ.items() if k not in ("ES_HOST", "ES_API_KEY")}
            env["PYTHONPATH"] = str(tmp_path)
            result = _run_script(script, env, cwd=str(tmp_path))
            assert result.returncode == 0, result.stderr
            # Must be the default, not the parent's decoy value
            assert "http://should-not-load:9200" not in result.stdout
            assert "http://localhost:9200" in result.stdout
        finally:
            if had_parent_env and backup is not None:
                with open(parent_env, "w", encoding="utf-8") as f:
                    f.write(backup)
            elif not had_parent_env and os.path.exists(parent_env):
                os.unlink(parent_env)
