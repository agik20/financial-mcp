"""Ingest the three reference CSVs into Elasticsearch per-dataset.

Usage:
    python -m scripts.ingest_reference_datasets [--dry-run]

Uses the canonical ingestion pipeline: ``ingest_dataset_csv`` (full
CSV → profile → auto-map → normalize → staging → alias switch →
capability recomputation → metadata persistence) built on
``run_ingest`` and ``financial_mcp.schema.converter.convert_csv`` as
the sole transaction normalizer.  ``--dry-run`` stops before any ES
write, performing conversion and validation only.
"""

import argparse
import sys
from decimal import Decimal

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.ingest import ingest_dataset_csv

REFERENCE_DATASETS = [
    ("Daily Household Transactions", "IDR", "data/Daily Household Transactions.csv"),
    ("Data Finance 6 Bulan", "IDR", "data/Data_Finance_6_Bulan.csv"),
    ("Financ - Transactions", "IDR", "data/Financ - Transactions.csv"),
]


def _decimal_default(obj) -> float:
    """JSON serializer for Decimal monetary values (F-061).

    A float is the correct wire form: it matches what json.load() returns
    for the sub-unit values in the source CSVs, and the ES sub-unit
    mapping (scaled_float) accepts it with full precision.
    """
    if isinstance(obj, Decimal):
        return float(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="Profile + convert, but do not write to ES")
    args = parser.parse_args()

    # Phase 9.2: isolated listing — a corrupt row (bad persisted locale)
    # is classified from the raw identity projection, reported, and
    # skipped; it is never constructed and never ingested.
    mgr = DatasetManager()
    datasets, corrupt = mgr.list_datasets_with_errors()
    existing = {d.dataset_name: d for d in datasets}
    if corrupt:
        rows = {row["dataset_id"]: row for row in mgr.list_dataset_identities()}
        for exc in corrupt:
            row = rows.get(exc.dataset_id, {})
            print(
                f"[skipped_corrupt] dataset {exc.dataset_id!r} "
                f"(dataset_name={row.get('dataset_name')!r}, "
                f"source_filename={row.get('source_filename')!r}, "
                f"status={row.get('status')!r}, locale={row.get('locale')!r}) "
                f"— persisted locale is invalid ({exc.reason}); repair it "
                f"before re-ingesting."
            )

    for name, currency, path in REFERENCE_DATASETS:
        ds = existing.get(name)
        if ds is None:
            print(f"[skip] {name!r} not registered; run register script first")
            continue

        # F-058: the persisted dataset record is authoritative — its
        # currency/allow_subunit drive the conversion and the ES
        # mapping; the reference table's values are only the default for
        # datasets not yet registered.  Explicit args are NOT passed:
        # ingest_dataset_csv would reject a mismatch against the
        # persisted record, so let the persisted value flow through.
        if args.dry_run:
            # Conversion only — the canonical pipeline runs
            # profile → auto-map → convert_csv → validate; no ES write.
            from financial_mcp.schema.profiler import profile_file
            from financial_mcp.schema.mapper import auto_map
            from financial_mcp.schema.converter import convert_csv
            from financial_mcp.es_client import validate_flexible_doc

            fp = profile_file(path)
            mapping = auto_map(fp)
            if not mapping.auto:
                print(f"     [fail] auto mapping has unresolved issues for "
                      f"{path!r}: {[(i.canonical, i.issue) for i in mapping.issues]}")
                sys.exit(1)
            docs, stats = convert_csv(
                path, ds.dataset_id, mapping,
                currency=ds.currency, allow_subunit=ds.allow_subunit,
                locale=ds.locale,
            )
            for idx, doc in enumerate(docs, start=1):
                doc_clean = {k: v for k, v in doc.items() if not k.startswith("_")}
                try:
                    validate_flexible_doc(
                        doc_clean,
                        currency=ds.currency,
                        allow_subunit=ds.allow_subunit,
                    )
                except ValueError as exc:
                    print(f"     [fail] dry-run validation error at doc {idx}: {exc}")
                    sys.exit(1)
            print(f"[ok] {name!r}: {stats['rows_converted']}/{stats['rows_total']} rows  "
                  f"dataset_id={ds.dataset_id} currency={ds.currency} "
                  f"allow_subunit={ds.allow_subunit}")
            print(f"     [dry-run] skipping ES ingestion")
            continue

        result = ingest_dataset_csv(path, ds.dataset_id)
        stats = result.conversion_stats or {}
        if result.success:
            print(f"[ok] {name!r}: {stats.get('rows_converted', '?')}/{stats.get('rows_total', '?')} rows  "
                  f"dataset_id={ds.dataset_id} currency={ds.currency} "
                  f"allow_subunit={ds.allow_subunit}")
            print(f"     [ok] ingested {result.indexed_docs} docs  "
                  f"staging={result.staging_index}  alias->staging")
            if result.capability_recomputation:
                print(f"     capability: {result.capability_recomputation}")
        else:
            print(f"     [fail] {result.error}")
            sys.exit(1)


if __name__ == "__main__":
    main()
