#!/usr/bin/env python3
"""Check requirements.txt against canonical pyproject runtime dependencies."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROJECT = ROOT / "pyproject.toml"
REQUIREMENTS = ROOT / "requirements.txt"


def canonical_lines() -> list[str]:
    with PROJECT.open("rb") as stream:
        data = tomllib.load(stream)
    return list(data["project"]["dependencies"])


def current_lines() -> list[str]:
    text = REQUIREMENTS.read_text(encoding="utf-8-sig")
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="regenerate requirements.txt")
    args = parser.parse_args(argv)
    expected = canonical_lines()
    if args.write:
        REQUIREMENTS.write_text(
            "# Generated from [project].dependencies in pyproject.toml.\n"
            + "\n".join(expected)
            + "\n",
            encoding="utf-8",
        )
        return 0

    actual = current_lines()
    if actual != expected:
        missing = [item for item in expected if item not in actual]
        extra = [item for item in actual if item not in expected]
        print(f"requirements.txt drift; missing={missing}; extra={extra}", file=sys.stderr)
        return 1
    print(f"requirements.txt matches {len(expected)} canonical runtime dependencies")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
