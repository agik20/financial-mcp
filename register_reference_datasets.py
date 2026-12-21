"""Register and ingest the three reference datasets end-to-end.

Usage:
    python register_reference_datasets.py [--db-path PATH]

Registers each dataset in the SQLite metadata store, profiles its CSV,
resolves the automatic column mapping, computes the capability profile,
persists both to the dataset record, and ingests the data into a
dataset-specific Elasticsearch alias.

Run from the project root.
"""

import argparse
import json
import logging
import os
import sys

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logger = logging.getLogger("register_datasets")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--db-path", default="",
        help="SQLite metadata DB path (default: repo-level datasets.sqlite3)",
    )
    args = parser.parse_args()

    from financial_mcp.datasets.manager import DatasetManager
    from financial_mcp.schema.profiler import profile_file
    from financial_mcp.schema.mapper import auto_map, resolve_ambiguities
    from financial_mcp.schema.converter import convert_csv
    from financial_mcp.schema.capability import compute_profile
    from financial_mcp.ingest import ingest_dataset_csv

    mgr = DatasetManager(db_path=args.db_path)

    reference_datasets = [
        # (path, name, description, currency, allow_subunit)
        (
            "data/Daily Household Transactions.csv",
            "Daily Household Transactions",
            "Household expenses and income, semicolon-delimited, mixed date/datetime.",
            "IDR",
            False,
        ),
        (
            "data/Data_Finance_6_Bulan.csv",
            "Data Finance 6 Bulan",
            "6-month finance export, ISO dates, decimal IDR amounts.",
            "IDR",
            True,
        ),
        (
            "data/Financ - Transactions.csv",
            "Financ - Transactions (Reference)",
            "Reference dataset; matches original Financial MCP converter. "
            "Has stable source transaction IDs and signed amounts.",
            "IDR",
            False,
        ),
    ]

    summary = []
    for path, name, desc, currency, allow_subunit in reference_datasets:
        print(f"\n{'='*60}\n{name}  ({path})\n{'='*60}")

        # Step 1: register (or find existing by source filename)
        existing = [
            d for d in mgr.list_datasets()
            if d.source_filename == os.path.basename(path)
        ]
        if existing:
            ds = existing[0]
            print(f"  reusing existing dataset {ds.dataset_id} (status={ds.status})")
        else:
            ds = mgr.create_dataset(
                name=name,
                description=desc,
                source_filename=os.path.basename(path),
                currency=currency,
            )
            print(f"  created dataset {ds.dataset_id}")

        # Step 2: profile + auto-map
        profile = profile_file(path)
        print(f"  delimiter={profile.delimiter!r} rows={profile.row_count}")
        mapping = auto_map(profile)
        if not mapping.auto:
            print(f"  AMBIGUOUS mapping — {len(mapping.issues)} issue(s):")
            for issue in mapping.issues:
                print(f"    [{issue.issue}] {issue.detail}")
            print("  Resolution required: provide explicit source->canonical mapping,")
            print("  then call resolve_ambiguities() and retry.")
            continue

        print(f"  mapping: { {k:v for k,v in mapping.canonical_to_source.items() if v} }")

        # Step 3: compute capability profile
        cap = compute_profile(ds.dataset_id, profile, mapping, allow_subunit=allow_subunit)
        print(f"  capability tools:  { {k:v.status for k,v in cap.tools.items()} }")
        print(f"  capability prompts:{ {k:v.status for k,v in cap.prompts.items()} }")

        # Step 4: persist mapping + capability profile
        ds.column_mapping = mapping.to_dict()
        ds.capability_profile = cap
        mgr.repo.update_dataset(ds)

        # Step 5: transition lifecycle
        mgr.mark_validated(ds.dataset_id)

        # Step 6: ingest
        print(f"  ingesting into alias financial-{ds.dataset_id}-active ...")
        import hashlib, os as _os
        with open(path, "rb") as _f:
            file_hash = hashlib.sha256(_f.read()).hexdigest()
        ing_id = mgr.begin_ingestion(
            ds.dataset_id,
            source_filename=_os.path.basename(path),
            file_hash=file_hash,
            staging_index="",
            previous_index=None,
            document_count=0,
        )
        result = ingest_dataset_csv(
            path,
            ds.dataset_id,
            mapping=mapping,
            currency=currency,
            allow_subunit=allow_subunit,
        )
        if result.error:
            print(f"  INGESTION FAILED: {result.error}")
            mgr.complete_ingestion(
                ds.dataset_id,
                ingestion_id=ing_id,
                success=False,
                error=result.error,
            )
        else:
            print(f"  OK: indexed={result.indexed_docs} staging={result.staging_index} "
                  f"alias=financial-{ds.dataset_id}-active")
            mgr.complete_ingestion(
                ds.dataset_id,
                ingestion_id=ing_id,
                success=True,
                active_index=result.staging_index,
                active_alias=f"financial-{ds.dataset_id}-active",
                doc_count=result.indexed_docs,
            )

        summary.append({
            "name": name,
            "dataset_id": ds.dataset_id,
            "documents": result.indexed_docs if not result.error else 0,
            "ingestion_ok": not result.error,
        })

    print(f"\n{'='*60}\nSUMMARY\n{'='*60}")
    for s in summary:
        status = "OK" if s["ingestion_ok"] else "FAILED"
        print(f"  [{status}] {s['name']}  {s['dataset_id']}  docs={s['documents']}")
    print()

    # Print the three dataset IDs for documentation
    print("Dataset IDs for this registration run:")
    for s in summary:
        print(f"  {s['dataset_id']}  ({s['name']})")


if __name__ == "__main__":
    main()
