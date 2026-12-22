"""Register and ingest ONLY the two reference datasets that are not yet
active: Data_Finance_6_Bulan (B) and Financ - Transactions (C).

Dataset A (Daily Household Transactions) is deliberately excluded: it is
protected by analysis and its record/index/alias are never touched.

Usage:
    python scripts/register_bc_only.py [--db-path PATH] [--dry-run]

Step 1 (SQLite only): create the dataset record when missing, profile the
CSV, auto-map, persist column_mapping + capability_profile, and print the
dataset IDs.  Idempotent: re-running reuses existing records by source
filename.

Step 2 (Elasticsearch): ingest B, then C (sequential; C runs only after
B succeeds).  begin_ingestion/complete_ingestion wrap each run so the
ingestion history row carries the real staging_index and document_count.

No source files are modified and no global (dataset-less) alias is used.
Run from the project root.
"""

import argparse
import hashlib
import logging
import os

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logger = logging.getLogger("register_bc_only")

class _Spec:
    path: str
    name: str
    description: str
    currency: str
    allow_subunit: bool

    def __init__(self, path: str, name: str, description: str,
                 currency: str, allow_subunit: bool) -> None:
        self.path = path
        self.name = name
        self.description = description
        self.currency = currency
        self.allow_subunit = allow_subunit


#: The two datasets this script manages, keyed by source filename.
#: Dataset A is intentionally absent.
_B = _Spec(
    path="data/Data_Finance_6_Bulan.csv",
    name="Data Finance 6 Bulan",
    description="6-month finance export, ISO dates, decimal IDR amounts.",
    currency="IDR",
    allow_subunit=True,
)
_C = _Spec(
    path="data/Financ - Transactions.csv",
    name="Financ - Transactions (Reference)",
    description=("Reference dataset; matches original Financial MCP "
                 "converter. Has stable source transaction IDs and "
                 "signed amounts."),
    currency="IDR",
    allow_subunit=False,
)
DATASETS = {"Data_Finance_6_Bulan.csv": _B, "Financ - Transactions.csv": _C}


def _find_dataset(mgr, source_filename: str):
    for d in mgr.list_datasets():
        if d.source_filename == source_filename:
            return d
    return None


def _file_hash(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def register(mgr, dry_run: bool) -> dict:
    """Create or refresh metadata for the two datasets. Returns
    {source_filename: dataset}."""
    from financial_mcp.schema.profiler import profile_file
    from financial_mcp.schema.mapper import auto_map
    from financial_mcp.schema.capability import compute_profile
    from financial_mcp.datasets.models import DatasetStatus

    out = {}
    for fname, spec in DATASETS.items():
        ds = _find_dataset(mgr, fname)
        if ds is None:
            if dry_run:
                print(f"  [dry-run] would create dataset for {fname}")
                continue
            ds = mgr.create_dataset(
                name=spec.name,
                description=spec.description,
                source_filename=fname,
                file_path=spec.path,
                currency=spec.currency,
                allow_subunit=spec.allow_subunit,
            )
            print(f"  created {ds.dataset_id} ({fname})")
        else:
            print(f"  reusing {ds.dataset_id} ({fname}) status={ds.status}")

        # Re-profiling + re-persisting the mapping/capability is safe and
        # idempotent: the source file is unchanged, and an ACTIVE dataset
        # only has its metadata touched, never its index or alias.
        profile = profile_file(spec.path)
        mapping = auto_map(profile)
        if not mapping.auto:
            print(f"  AMBIGUOUS mapping for {fname}: "
                  + "; ".join(f"[{i.issue}] {i.detail}" for i in mapping.issues))
            if not dry_run:
                mgr.mark_failed(ds.dataset_id, f"ambiguous mapping for {fname}")
            out[fname] = ds
            continue
        cap = compute_profile(
            ds.dataset_id, profile, mapping,
            allow_subunit=spec.allow_subunit,
        )
        ds.column_mapping = mapping.to_dict()
        ds.capability_profile = cap
        if ds.status in (DatasetStatus.CREATED, DatasetStatus.FAILED):
            mgr.mark_validated(ds.dataset_id)
            ds = mgr.get_dataset(ds.dataset_id)
        if ds.status != DatasetStatus.ACTIVE:
            mgr.update_dataset(ds)
        out[fname] = ds
        print(f"  mapping+capability persisted for {ds.dataset_id}")
    return out


def ingest_one(mgr, fname: str, ds, spec: "_Spec") -> bool:
    from financial_mcp.schema.mapper import ColumnMapping
    from financial_mcp.ingest import ingest_dataset_csv

    mapping = ColumnMapping.from_dict(ds.column_mapping or {})
    print(f"  ingesting {ds.dataset_id} -> alias "
          f"financial-{ds.dataset_id}-active ...")
    ing_id = mgr.begin_ingestion(
        ds.dataset_id,
        source_filename=fname,
        file_hash=_file_hash(spec.path),
        staging_index="",
        previous_index=None,
        document_count=0,
    )
    result = ingest_dataset_csv(
        spec.path,
        ds.dataset_id,
        mapping=mapping,
        currency=spec.currency,
        allow_subunit=spec.allow_subunit,
    )
    if result.error:
        print(f"  INGESTION FAILED: {result.error}")
        mgr.complete_ingestion(
            ds.dataset_id,
            ingestion_id=ing_id,
            success=False,
            error=result.error,
        )
        return False

    mgr.complete_ingestion(
        ds.dataset_id,
        ingestion_id=ing_id,
        success=True,
        active_index=result.staging_index,
        active_alias=f"financial-{ds.dataset_id}-active",
        doc_count=result.indexed_docs,
    )
    print(f"  OK: indexed={result.indexed_docs} staging={result.staging_index}")
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-path", default="")
    parser.add_argument("--dry-run", action="store_true",
                        help="Register metadata only; skip Elasticsearch")
    parser.add_argument("--skip-ingest", action="store_true",
                        help="Do not ingest (registration only)")
    args = parser.parse_args()

    from financial_mcp.datasets.manager import DatasetManager
    mgr = DatasetManager(db_path=args.db_path)
    ids = register(mgr, dry_run=args.dry_run)

    if args.skip_ingest or args.dry_run:
        print("\nDataset IDs:")
        for fname, ds in ids.items():
            if ds is not None:
                print(f"  {ds.dataset_id}  ({fname})")
        return

    print(f"\n{'='*60}\nINGESTION (sequential, stop on first failure)\n{'='*60}")
    b = ids.get("Data_Finance_6_Bulan.csv")
    c = ids.get("Financ - Transactions.csv")
    ok_b = ok_c = False
    if b is not None:
        ok_b = ingest_one(mgr, "Data_Finance_6_Bulan.csv", b,
                          DATASETS["Data_Finance_6_Bulan.csv"])
    if ok_b and c is not None:
        ok_c = ingest_one(mgr, "Financ - Transactions.csv", c,
                          DATASETS["Financ - Transactions.csv"])
    print(f"\nRESULT: B={'OK' if ok_b else 'FAILED/SKIPPED'} "
          f"C={'OK' if ok_c else 'FAILED/SKIPPED'}")
    if not (ok_b and ok_c):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
