"""Register the three reference CSVs as datasets in the local SQLite store.

Usage:
    python -m scripts.register_reference_datasets

This writes a datasets.sqlite3 file in the project root (or wherever
DATASET_DB_PATH points).  It does NOT touch Elasticsearch — run the
ingest CLI per dataset afterwards.
"""

import json
import sys

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.schema.profiler import profile_file
from financial_mcp.schema.mapper import auto_map

# (name, currency, path)
REFERENCE_DATASETS = [
    ("Daily Household Transactions", "IDR", "data/Daily Household Transactions.csv"),
    ("Data Finance 6 Bulan", "IDR", "data/Data_Finance_6_Bulan.csv"),
    ("Financ - Transactions", "IDR", "data/Financ - Transactions.csv"),
]


def main() -> None:
    mgr = DatasetManager()

    # Load any existing records so we don't duplicate on re-run.
    existing = {d.dataset_name: d for d in mgr.list_datasets()}

    for name, currency, path in REFERENCE_DATASETS:
        if name in existing:
            ds = existing[name]
            print(f"[skip] {name!r} already registered as {ds.dataset_id}")
            continue

        fp = profile_file(path)
        mapping = auto_map(fp)
        if not mapping.auto:
            print(f"[warn] {name!r}: auto mapping has issues: "
                  f"{[(i.canonical, i.issue) for i in mapping.issues]}")

        ds = mgr.create_dataset(
            name,
            description=f"Reference dataset: {path}",
            currency=currency,
            source_filename=path.rsplit("/", 1)[-1],
            file_path=path,
            column_mapping=mapping.to_dict(),
        )
        # Move to VALIDATED so it's ready to ingest.
        mgr.mark_profiling(ds.dataset_id)
        validated = mgr.mark_validated(ds.dataset_id)
        cap = mgr.audit_capabilities(ds.dataset_id, profile=fp, mapping=mapping)
        print(f"[ok] {name!r} -> {ds.dataset_id}  "
              f"available={cap.available_fields}  "
              f"missing={cap.missing_fields}")

    print("\nAll reference datasets registered.")


if __name__ == "__main__":
    main()
