"""Register and ingest the three reference datasets end-to-end.

Usage:
    python register_reference_datasets.py [--db-path PATH]

Registers each dataset in the SQLite metadata store, profiles its CSV,
resolves the automatic column mapping, computes the capability profile,
persists both to the dataset record, and ingests the data into a
dataset-specific Elasticsearch alias.

Idempotent: re-running on an ACTIVE, INGESTING, or VALIDATED dataset
will not crash.  For INGESTING datasets the script inspects the last
ingestion record and reports its state before deciding whether to
proceed, rather than blindly starting a duplicate ingestion.

Run from the project root.
"""

import argparse
import hashlib
import logging
import os

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logger = logging.getLogger("register_datasets")


def _last_ingestion(mgr, dataset_id: str):
    """Return the most-recent ingestion record, or None."""
    history = mgr.ingestion_history(dataset_id)
    if not history:
        return None
    # F-061: created_at is now chronological (post-column-shift fix);
    # the repository returns rows in created_at DESC order.
    return history[0]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--db-path", default="",
        help="SQLite metadata DB path (default: repo-level datasets.sqlite3)",
    )
    args = parser.parse_args()

    from financial_mcp.datasets.manager import DatasetManager
    from financial_mcp.datasets.models import DatasetStatus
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
                allow_subunit=allow_subunit,
            )
            print(f"  created dataset {ds.dataset_id}")

        status = ds.status

        # F-061: gate profiling/mapping on dataset state.
        # ACTIVE, INGESTING, and FAILED datasets already have a persisted
        # column_mapping; re-profiling is unnecessary — reuse it.
        if status in (DatasetStatus.ACTIVE, DatasetStatus.INGESTING, DatasetStatus.FAILED):
            mapping_dict = ds.column_mapping or {}
            if not mapping_dict:
                print(f"  WARNING: dataset {ds.dataset_id} has no persisted column_mapping; "
                      f"cannot re-ingest without a mapping. Run mapping resolution first.")
                summary.append({"name": name, "dataset_id": ds.dataset_id,
                                "documents": ds.document_count, "ingestion_ok": False,
                                "reason": "no column_mapping"})
                continue
            from financial_mcp.schema.mapper import ColumnMapping
            mapping = ColumnMapping.from_dict(mapping_dict)
            print(f"  reusing persisted mapping for {ds.dataset_id}")

        else:
            # CREATED or VALIDATED: run profiling + auto-map
            profile = profile_file(path)
            print(f"  delimiter={profile.delimiter!r} rows={profile.row_count}")
            mapping = auto_map(profile)
            if not mapping.auto:
                print(f"  AMBIGUOUS mapping — {len(mapping.issues)} issue(s):")
                for issue in mapping.issues:
                    print(f"    [{issue.issue}] {issue.detail}")
                print("  Resolution required: provide explicit source->canonical mapping,")
                print("  then call resolve_ambiguities() and retry.")
                summary.append({"name": name, "dataset_id": ds.dataset_id,
                                "documents": 0, "ingestion_ok": False,
                                "reason": "ambiguous mapping"})
                continue

            print(f"  mapping: { {k:v for k,v in mapping.canonical_to_source.items() if v} }")

            # Compute and persist capability profile
            cap = compute_profile(ds.dataset_id, profile, mapping, allow_subunit=allow_subunit)
            print(f"  capability tools:  { {k:v.status for k,v in cap.tools.items()} }")
            print(f"  capability prompts:{ {k:v.status for k,v in cap.prompts.items()} }")

            # Persist mapping + capability + allow_subunit on the dataset record
            ds.column_mapping = mapping.to_dict()
            ds.capability_profile = cap
            ds.allow_subunit = allow_subunit
            mgr.repo.update_dataset(ds)

        # Step: transition lifecycle to a state that allows begin_ingestion.
        # CREATED   -> VALIDATED -> INGESTING
        # FAILED    -> VALIDATED -> INGESTING
        # ACTIVE    -> INGESTING   (re-ingest)
        # INGESTING: handle safely (see below)
        if status in (DatasetStatus.CREATED, DatasetStatus.FAILED):
            mgr.mark_validated(ds.dataset_id)
        elif status == DatasetStatus.INGESTING:
            last = _last_ingestion(mgr, ds.dataset_id)
            if last is None:
                print(f"  dataset is INGESTING with no ingestion record; "
                      f"transitioning back to VALIDATED and re-running.")
                mgr._transition(ds, DatasetStatus.VALIDATED)
            else:
                print(f"  dataset is INGESTING; last ingestion record: "
                      f"id={last.ingestion_id} status={last.status} "
                      f"staging={last.staging_index!r} docs={last.document_count}")
                if last.status == "in_progress":
                    print(f"  A prior ingestion is still in progress "
                          f"(ingestion_id={last.ingestion_id}). "
                          f"Inspect Elasticsearch alias "
                          f"financial-{ds.dataset_id}-active and either:")
                    print(f"    1. Wait for the in-flight run to finish, or")
                    print(f"    2. Call rollback_alias() to restore the previous index, "
                          f"then re-run this script.")
                    summary.append({"name": name, "dataset_id": ds.dataset_id,
                                    "documents": last.document_count, "ingestion_ok": False,
                                    "reason": "ingestion in progress — inspect before re-running"})
                    continue
                elif last.status == "completed":
                    print(f"  Last ingestion completed successfully. Re-running to refresh.")
                elif last.status == "failed":
                    print(f"  Last ingestion failed: {last.error_message!r}. Re-running.")
                # INGESTING -> VALIDATED is legal
                mgr._transition(ds, DatasetStatus.VALIDATED)
        # ACTIVE and VALIDATED fall through to begin_ingestion directly

        # Step: begin ingestion
        print(f"  ingesting into alias financial-{ds.dataset_id}-active ...")
        with open(path, "rb") as _f:
            file_hash = hashlib.sha256(_f.read()).hexdigest()
        ing_id = mgr.begin_ingestion(
            ds.dataset_id,
            source_filename=os.path.basename(path),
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
        status = "OK" if s.get("ingestion_ok") else "FAILED"
        reason = f"  ({s['reason']})" if s.get("reason") else ""
        print(f"  [{status}] {s['name']}  {s['dataset_id']}  "
              f"docs={s.get('documents', 0)}{reason}")
    print()

    print("Dataset IDs for this registration run:")
    for s in summary:
        print(f"  {s['dataset_id']}  ({s['name']})")


if __name__ == "__main__":
    main()
