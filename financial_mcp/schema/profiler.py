"""CSV dialect detection and column profiling.

A dataset file's *dialect* (delimiter, encoding) must be determined before
any column-level profiling is meaningful.  The profiler sniffs a small
header sample to infer the delimiter, then profiles each column's distinct
value count, sample values, and inferred type.
"""

import csv
import io
import re
from typing import Any, Dict, List, Optional, Tuple

try:
    from typing import TypedDict
except ImportError:  # Python < 3.8 fallback
    from typing import Dict as TypedDict  # type: ignore[assignment]


class ColumnProfile(TypedDict):
    name: str
    distinct_count: int
    samples: List[str]
    all_values_blank: bool
    value_type_hint: str  # "numeric", "date", "categorical", "unknown"


class FileProfile:
    delimiter: str
    encoding: str
    header: List[str]
    row_count: int
    columns: List[ColumnProfile]

    def __init__(
        self,
        delimiter: str,
        encoding: str,
        header: List[str],
        row_count: int,
        columns: List[ColumnProfile],
    ) -> None:
        self.delimiter = delimiter
        self.encoding = encoding
        self.header = header
        self.row_count = row_count
        self.columns = columns

    def to_dict(self) -> Dict[str, Any]:
        return {
            "delimiter": self.delimiter,
            "encoding": self.encoding,
            "header": self.header,
            "row_count": self.row_count,
            "columns": [
                {
                    "name": c["name"],
                    "distinct_count": c["distinct_count"],
                    "samples": c["samples"][:5],
                    "all_values_blank": c["all_values_blank"],
                    "value_type_hint": c["value_type_hint"],
                }
                for c in self.columns
            ],
        }


def detect_delimiter(sample_text: str) -> str:
    """Return the most likely delimiter for *sample_text* using
    ``csv.Sniffer`` with a restricted candidate set."""
    from csv import Sniffer

    candidates = [",", ";", "\t", "|"]
    try:
        dialect = Sniffer().sniff(sample_text.splitlines()[0], delimiters="".join(candidates))
        return dialect.delimiter  # type: ignore[union-attr]
    except csv.Error:
        # Fall back: pick the candidate that appears most often on line 1
        line = sample_text.splitlines()[0] if sample_text else ""
        return max(candidates, key=lambda d: line.count(d), default=",")


def _infer_type_hint(values: List[str]) -> str:
    nonblank = [v for v in values if v.strip()]
    if not nonblank:
        return "unknown"
    numeric = 0
    fractional = 0
    for v in nonblank:
        raw = v.strip().lstrip("-").replace("Rp", "").strip()
        # A genuine fractional component ("1000.50" — dot separator) marks
        # a sub-unit amount column -> "decimal", so the capability amount
        # gate (capability.py:208) blocks it unless allow_subunit=True.
        # A comma is treated as a thousands grouping (IDR convention:
        # "Rp588,000"), not a decimal separator.
        if re.search(r"\.\d+$", raw):
            fractional += 1
        s = raw.replace(",", "").replace(".", "")
        if s.isdigit() or s == "":
            numeric += 1
    if numeric / len(nonblank) >= 0.9:
        if fractional / len(nonblank) >= 0.9:
            return "decimal"
        return "numeric"
    # crude date hint: dd/mm/yyyy or yyyy-mm-dd
    dateish = 0
    for v in nonblank:
        s = v.strip()
        if (len(s) >= 8 and s[4:5] in ("/", "-") and s[5:7].isdigit()) or (len(s) == 10 and s[4] == "-" and s[7] == "-"):
            dateish += 1
    if dateish / len(nonblank) >= 0.8:
        return "date"
    if len(set(nonblank)) <= max(20, len(nonblank) * 0.5):
        return "categorical"
    return "unknown"


def profile_file(
    path: str,
    max_sample_rows: int = 200,
) -> FileProfile:
    """Profile the CSV at *path* without loading it into pandas.

    Returns a :class:`FileProfile` with the detected delimiter, header row,
    row count, and per-column stats (distinct value count, first few
    samples, type hint, and whether all values are blank).
    """
    with open(path, encoding="utf-8-sig", newline="") as f:
        raw_head = f.read(8192)

    delimiter = detect_delimiter(raw_head)

    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, delimiter=delimiter)
        header = next(reader)
        # Strip BOM from first header cell: utf-8-sig removes the BOM byte
        # but a stray \ufeff can still appear when the file has no BOM.
        if header and header[0].startswith("\ufeff"):
            header[0] = header[0].lstrip("\ufeff")
        header = [h.strip() for h in header]

        col_values: Dict[str, List[str]] = {h: [] for h in header}
        all_seen: Dict[str, set] = {h: set() for h in header}
        row_count = 0
        for i, row in enumerate(reader):
            row_count += 1
            if i >= max_sample_rows:
                continue
            for j, val in enumerate(row):
                if j < len(header):
                    col_values[header[j]].append(val.strip())
                    all_seen[header[j]].add(val.strip())

    columns: List[ColumnProfile] = []
    for h in header:
        vals = col_values.get(h, [])
        distinct = all_seen.get(h, set())
        columns.append(
            ColumnProfile(
                name=h,
                distinct_count=len(distinct),
                samples=vals[:5],
                all_values_blank=not any(v for v in vals),
                value_type_hint=_infer_type_hint(vals),
            )
        )

    return FileProfile(
        delimiter=delimiter,
        encoding="utf-8-sig",
        header=header,
        row_count=row_count,
        columns=columns,
    )
