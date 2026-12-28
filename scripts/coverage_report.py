"""Run the real converter on the three reference datasets; report coverage.

Diagnostic-only: opens the dataset DB strictly read-only (sqlite3 mode=ro,
no schema migration) and never writes to the SQLite file, the reference
CSVs, or the source tree.  A missing DB is reported as an auto_map
fallback, not created.

Usage: python -m scripts.coverage_report [--db-path PATH]
"""
import argparse
import json
import os
import sqlite3
from collections import Counter
from datetime import date

from financial_mcp.schema.converter import convert_csv
from financial_mcp.schema.mapper import auto_map, ColumnMapping
from financial_mcp.schema.profiler import profile_file

DATASETS = [
    # (path, label, currency, allow_subunit)
    #
    # The mapping is resolved by source filename from the SQLite dataset
    # record (see load_mapping); when several records match the source
    # filename, the most recently *updated* one is used — this is
    # explicit in the output so a stale mapping never silently wins.
    ("data/Daily Household Transactions.csv", "A", "IDR", False),
    ("data/Data_Finance_6_Bulan.csv", "B", "IDR", True),
    ("data/Financ - Transactions.csv", "C", "IDR", False),
]

#: Canonical 12-field schema, in the same order as the converter output.
CANON = [
    "transaction_date", "category", "type", "source_account",
    "destination_account", "amount", "signed_amount", "description",
    "pay_cycle", "transaction_id", "parent_category", "currency",
]


# ---------------------------------------------------------------------------
# Mapping provenance
# ---------------------------------------------------------------------------

def _auto_map_fallback(path: str, reason: str):
    """auto_map a fresh profile; the returned provenance string names the
    reason explicitly so a downstream reader never has to guess that the
    persisted mapping was not used."""
    prof = profile_file(path)
    mapping = auto_map(prof)
    return mapping, f"auto_map(fallback: {reason})"


def load_mapping(path: str, db_path: str):
    """Load the persisted mapping for *path*'s source filename.

    Read-only: opens ``db_path`` via a SQLite ``file:...?mode=ro`` URI,
    which refuses to create the file and forbids any write/DDL.  No
    schema migration, no _meta write — the dataset DB is never modified.

    Returns ``(mapping, provenance)`` where *provenance* is one of:

      - ``"sqlite:<basename> (currency=<cur>)"`` — single matching row
      - ``"sqlite:<basename> (currency=<cur>) — AMBIGUOUS: N rows matched,
        most-recently-updated used"`` — N>1 matching rows; the most
        recently updated record wins (deterministic tie-break), but the
        report says so instead of silently picking one
      - ``"auto_map(fallback: <reason>)"`` — no rows, empty mapping, or
        the DB file does not exist (reported, not created)

    Persisted mappings are never modified by this function.
    """
    base = os.path.basename(path)

    if not os.path.exists(db_path):
        return _auto_map_fallback(path, f"no dataset DB at {db_path!r}")

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True,
                           check_same_thread=False)
    try:
        rows = conn.execute(
            "SELECT column_mapping, currency FROM datasets "
            "WHERE source_filename=? AND status != 'deleted' "
            "ORDER BY updated_at DESC, dataset_id ASC",
            (base,),
        ).fetchall()
    finally:
        conn.close()

    if len(rows) > 1:
        m_raw, currency = rows[0]
        m = json.loads(m_raw) or {}
        if m:
            return (
                ColumnMapping.from_dict(m),
                f"sqlite:{base} (currency={currency}) — AMBIGUOUS: "
                f"{len(rows)} non-deleted rows matched, most recently "
                f"updated used",
            )
        # Every matching row is an empty-mapping record; fall back.
        return _auto_map_fallback(
            path,
            f"sqlite:{base} matched {len(rows)} rows but all have "
            f"empty column_mapping",
        )

    if len(rows) == 1:
        m_raw, currency = rows[0]
        m = json.loads(m_raw) or {}
        if m:
            return ColumnMapping.from_dict(m), f"sqlite:{base} (currency={currency})"
        return _auto_map_fallback(
            path, f"sqlite:{base} row has empty column_mapping"
        )

    return _auto_map_fallback(path, f"no non-deleted dataset row for {base!r}")


# ---------------------------------------------------------------------------
# Per-type signed_amount convention check
# ---------------------------------------------------------------------------

def _signed_convention(tx_type: str, amount):
    """Expected signed_amount per transaction type.

    Expense: -amount, Income: +amount, Transfer: None (direction is
    ambiguous, so null is the convention; a populated value is reported
    but is not labelled incorrect — it may be a source override).
    Unknown types or a null amount: None, and the check is skipped.
    """
    if amount is None:
        return None
    if tx_type == "Expense":
        return -amount
    if tx_type == "Income":
        return amount
    return None


def signed_amount_report(docs):
    """Per-type buckets for signed_amount correctness.

    Returns ``{tx_type: {"correct": int, "incorrect": int,
    "missing": int, "not_applicable": int}}``.  "not_applicable" is
    counted for Transfer rows with a null signed_amount (the convention)
    and for any unknown transaction type.
    """
    out: dict = {}
    for d in docs:
        t = d.get("type")
        c = out.setdefault(
            t,
            {"correct": 0, "incorrect": 0, "missing": 0, "not_applicable": 0},
        )
        expected = _signed_convention(t, d.get("amount"))
        s = d.get("signed_amount")
        if expected is None:
            # Transfer (or unknown type): null is convention; a populated
            # value is reported as not_applicable too — the check does
            # not label it incorrect.
            c["not_applicable"] += 1
        elif s is None:
            c["missing"] += 1
        elif s == expected:
            c["correct"] += 1
        else:
            c["incorrect"] += 1
    return out


# ---------------------------------------------------------------------------
# Strict ISO date validation (calendar check, not string length)
# ---------------------------------------------------------------------------

def _valid_iso_date(value) -> bool:
    """True iff *value* is a parseable YYYY-MM-DD calendar date."""
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


# ---------------------------------------------------------------------------
# Coverage helpers
# ---------------------------------------------------------------------------

def _field_coverage(docs, field: str):
    """Presence stats for *field* over the CONVERTED document set.

    The denominator is the number of converted documents — not the number
    of source rows — because skipped rows are intentionally excluded from
    *docs* and must not be counted as 'blank' in the coverage metric.
    """
    n = len(docs)
    present = sum(
        1 for d in docs
        if d.get(field) is not None and str(d.get(field)).strip() != ""
    )
    return present, n


def main():
    from financial_mcp.datasets.db_path import resolve_db_path

    ap = argparse.ArgumentParser(description=__doc__)
    # Phase 9.3 (F4): the registry default is the platform data dir /
    # FINANCIAL_MCP_DB_PATH, not the repository root.
    ap.add_argument("--db-path", default=resolve_db_path())
    ap.add_argument("--dataset-id-prefix", default="ds_report")
    args = ap.parse_args()

    for path, label, currency, allow_subunit in DATASETS:
        mapping, src_desc = load_mapping(path, args.db_path)
        # Phase 8.2: this diagnostic has no Dataset record to read locale
        # from, so it deliberately uses locale=None (legacy parsing).
        docs, stats = convert_csv(
            path, f"{args.dataset_id_prefix}_{label}", mapping,
            currency=currency, allow_subunit=allow_subunit,
            locale=None,
        )
        n = len(docs)
        print(f"=== Dataset {label}: {path}")
        print(f"mapping source: {src_desc}")
        print(f"  auto={mapping.auto} issues={len(mapping.issues)}")
        print(f"  rows_total={stats['rows_total']} rows_converted={n} "
              f"rows_skipped={stats['rows_skipped']} "
              f"id_strategy={stats['id_strategy']} "
              f"file_hash={stats['file_hash'][:16]}...")
        if stats["skipped_details"]:
            reasons = Counter(d["reason"] for d in stats["skipped_details"])
            fields = Counter(str(d["field"]) for d in stats["skipped_details"])
            print(f"  skipped reasons: {dict(reasons)}")
            print(f"  skipped fields: {dict(fields)}")
            print(f"  skipped row indices: "
                  f"{[d['row'] for d in stats['skipped_details']][:50]}")
        print("  canonical_to_source:",
              {k: v for k, v in mapping.canonical_to_source.items() if v})

        # Converted-doc field coverage (denominator = converted docs).
        print(f"  --- converted-doc field coverage (n={n} converted docs)")
        for f in CANON:
            present, denom = _field_coverage(docs, f)
            print(f"  {f:22s} present={present:4d}/{denom:4d} "
                  f"blank/null={denom - present:4d}")

        # Source-row coverage — reported separately, because it is a
        # different denominator: source rows that survived conversion.
        print(f"  --- source-row coverage "
              f"({stats['rows_converted']}/{stats['rows_total']} source rows "
              f"converted)")

        # Per-type signed_amount convention report.
        sig = signed_amount_report(docs)
        print("  --- signed_amount by type "
              "(convention: Expense=-amount, Income=+amount, Transfer=None)")
        for t in sorted(sig, key=lambda x: (x is None, x)):
            c = sig[t]
            print(f"  type={str(t):8s} total={sum(c.values()):4d} "
                  f"correct={c['correct']:4d} "
                  f"incorrect={c['incorrect']:4d} "
                  f"missing={c['missing']:4d} "
                  f"not_applicable={c['not_applicable']:4d}")

        # Strict ISO date validity.
        valid = sum(1 for d in docs if _valid_iso_date(d.get("transaction_date")))
        invalid = [d["transaction_date"] for d in docs
                   if not _valid_iso_date(d.get("transaction_date"))]
        print(f"  valid ISO dates: {valid}/{n}")
        if invalid:
            uniq = sorted(set(invalid))
            shown = uniq[:20]
            print(f"  invalid ISO dates ({len(invalid)} rows, "
                  f"{len(uniq)} distinct): {shown}"
                  + (" ..." if len(uniq) > 20 else ""))

        print()
    print("DONE")


if __name__ == "__main__":
    main()
