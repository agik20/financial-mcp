#!/usr/bin/env python3
"""Smoke-test installed runtime imports and an isolated DatasetManager."""

import tempfile
from pathlib import Path

import elasticsearch  # noqa: F401
import fastapi  # noqa: F401
import mcp  # noqa: F401
import pandas  # noqa: F401
import pydantic  # noqa: F401
import uvicorn  # noqa: F401
import dotenv  # noqa: F401
import multipart  # noqa: F401

from financial_mcp.datasets.manager import DatasetManager


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="financial-mcp-smoke-") as directory:
        database = Path(directory) / "datasets.sqlite3"
        manager = DatasetManager(db_path=str(database))
        try:
            assert manager.list_datasets() == []
        finally:
            manager.repo.close()
    print("clean-install runtime import and DatasetManager smoke test passed")


if __name__ == "__main__":
    main()
