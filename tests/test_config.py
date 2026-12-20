"""Tests that financial_mcp.config loads ES_* from a .env file via dotenv."""

import os

from dotenv import load_dotenv


class TestDotenvLoad:
    def test_config_module_calls_load_dotenv(self):
        """Static check: config.py imports and calls load_dotenv."""
        import financial_mcp.config as cfg

        with open(
            os.path.join(os.path.dirname(cfg.__file__), "config.py"),
            encoding="utf-8",
        ) as f:
            src = f.read()

        assert "from dotenv import load_dotenv" in src
        assert "load_dotenv()" in src

    def test_env_file_values_are_loaded(self, tmp_path, monkeypatch):
        """ES_HOST/ES_API_KEY from a .env file are read by load_dotenv()."""
        env_file = tmp_path / ".env"
        env_file.write_text(
            "ES_HOST=http://from-dotenv:9200\nES_API_KEY=test-key\n",
            encoding="utf-8",
        )

        monkeypatch.delenv("ES_HOST", raising=False)
        monkeypatch.delenv("ES_API_KEY", raising=False)

        load_dotenv(dotenv_path=str(env_file))

        assert os.getenv("ES_HOST") == "http://from-dotenv:9200"
        assert os.getenv("ES_API_KEY") == "test-key"

    def test_shell_env_takes_precedence_over_dotenv(self, tmp_path, monkeypatch):
        """load_dotenv() does not override existing shell env vars."""
        env_file = tmp_path / ".env"
        env_file.write_text("ES_HOST=http://from-dotenv:9200\n", encoding="utf-8")

        monkeypatch.setenv("ES_HOST", "http://from-shell:9200")

        load_dotenv(dotenv_path=str(env_file))

        # Shell value wins over .env value (override=False default).
        assert os.getenv("ES_HOST") == "http://from-shell:9200"
