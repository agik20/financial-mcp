"""Register and ingest ONLY the two reference datasets that are not yet
active: Data_Finance_6_Bulan (B) and Financ - Transactions (C).

Dataset A (Daily Household Transactions) is deliberately excluded: it is
protected by analysis and its record/index/alias are never touched.

Usage:
    python scripts/register_bc_only.py [--db-path PATH] [--dry-run]
                                       [--skip-ingest]

Step 1 (SQLite only): create the dataset record when missing, profile the
CSV, auto-map, persist column_mapping + capability_profile, and print the
dataset IDs.  Idempotent: re-running reuses existing records by source
filename; an ACTIVE dataset with valid metadata is skipped entirely
(no new ingestion-history record, no staging index, no alias switch).

Step 2 (Elasticsearch): ingest B, then C (sequential; C runs only after
B succeeds).  The CSV ingestion pipeline owns each run's lifecycle and
persists its staging index and document count.

--dry-run is strictly read-only: it profiles the CSVs in memory, reports
what would be created/changed/ingested, and never writes SQLite,
Elasticsearch, or ingestion-history state — whether B/C records are
absent, created, validated, failed, or active.

No source files are modified and no global (dataset-less) alias is used.
Run from the project root.
"""

import argparse
import hashlib
import logging
from typing import Optional

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logger = logging.getLogger("register_bc_only")


class _Spec:
    path: str
    name: str
    description: str
    currency: str
    allow_subunit: bool
    locale: Optional[str]

    def __init__(self, path: str, name: str, description: str,
                 currency: str, allow_subunit: bool,
                 locale: Optional[str] = None) -> None:
        self.path = path
        self.name = name
        self.description = description
        self.currency = currency
        self.allow_subunit = allow_subunit
        self.locale = locale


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


class IngestSkip(Exception):
    """Raised to abort the run without exit-code-1 when nothing needs
    doing: every managed dataset is already ACTIVE with valid metadata."""


def _find_dataset(mgr, source_filename: str):
    """Find the managed dataset registered for *source_filename*.

    Phase 9.2: corrupt registry rows (a bad persisted locale) are
    isolated — classified from the raw identity projection and returned
    as :class:`_CorruptDatasetReference` so the caller can report and
    repair them.  They are never constructed, never written to, and
    never auto-activated.
    """
    datasets, corrupt = mgr.list_datasets_with_errors()
    for d in datasets:
        if d.source_filename == source_filename:
            return d
    if corrupt:
        rows = {
            row["dataset_id"]: row
            for row in mgr.list_dataset_identities()
        }
        for exc in corrupt:
            row = rows.get(exc.dataset_id, {})
            if row.get("source_filename") == source_filename:
                print(
                    f"  [corrupt] dataset {exc.dataset_id!r} persists an "
                    f"invalid locale ({exc.reason}); matching by identity "
                    f"column source_filename={source_filename!r}."
                )
                return _CorruptDatasetReference(
                    dataset_id=exc.dataset_id,
                    name=row.get("dataset_name"),
                    source_filename=row.get("source_filename"),
                    status=row.get("status"),
                    locale=row.get("locale"),
                    error=str(exc),
                )
    return None


class _CorruptDatasetReference:
    """Identity-only view of a corrupt dataset row (Phase 9.2).

    Carries just the raw persisted identity columns plus the
    :class:`CorruptLocaleError`.  It is *not* a ``Dataset``: no methods
    that mutate state.  ``status`` is the persisted status string and
    ``column_mapping``/``capability_profile``/``document_count`` are
    sentinel values that keep the downstream ACTIVE-skip and
    validation paths in a safe, non-activating, non-rewriting state
    for these rows.
    """

    __slots__ = (
        "dataset_id",
        "name",
        "source_filename",
        "status",
        "locale",
        "error",
        "column_mapping",
        "capability_profile",
        "allow_subunit",
        "document_count",
    )

    def __init__(self, dataset_id, name, source_filename, status, locale, error):
        self.dataset_id = dataset_id
        self.name = name
        self.source_filename = source_filename
        self.status = status
        self.locale = locale
        self.error = error
        self.column_mapping = None
        self.capability_profile = None
        self.allow_subunit = None
        self.document_count = 0

    @property
    def dataset_name(self):
        return self.name

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"_CorruptDatasetReference(dataset_id={self.dataset_id!r}, "
            f"status={self.status!r}, error={self.error!r})"
        )


def _file_hash(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _validate_active(ds, spec) -> None:
    """D3: an ACTIVE dataset is only skippable when its persisted
    metadata is internally consistent.  Any inconsistency stops the run
    with a diagnostic — no silent re-ingestion."""
    from financial_mcp.datasets.models import DatasetStatus
    from financial_mcp.es_client import dataset_alias

    problems = []
    if not ds.column_mapping:
        problems.append("column_mapping is empty")
    if ds.capability_profile is None:
        problems.append("capability_profile is missing")
    if ds.allow_subunit != spec.allow_subunit:
        problems.append(
            f"allow_subunit={ds.allow_subunit} but spec requires "
            f"{spec.allow_subunit} — persisted config diverged from source "
            "spec; re-register explicitly to reconcile"
        )
    if spec.locale is not None and ds.locale != spec.locale:
        problems.append(
            f"locale={ds.locale!r} but spec requires {spec.locale!r} — "
            "persisted config diverged from source spec; re-register "
            "explicitly to reconcile"
        )
    if ds.active_alias and ds.active_alias != dataset_alias(ds.dataset_id):
        problems.append(
            f"active_alias={ds.active_alias!r} != expected "
            f"{dataset_alias(ds.dataset_id)!r}"
        )
    if ds.active_index and not ds.active_index.startswith(
            "financial-" + ds.dataset_id + "-"):
        problems.append(
            f"active_index={ds.active_index!r} is not under the dataset's "
            "own index prefix"
        )
    if not ds.document_count:
        problems.append("document_count is 0")
    if ds.status != DatasetStatus.ACTIVE:
        problems.append(f"status={ds.status!r} is not ACTIVE")
    if problems:
        raise RuntimeError(
            f"dataset {ds.dataset_id} ({ds.source_filename}) is ACTIVE "
            f"but inconsistent; stopping without re-ingesting: "
            + "; ".join(problems)
        )


def _refresh_metadata(ds, fname: str, spec, dry_run: bool,
                      mgr) -> "object":
    """Re-profile *fname* in memory and, unless *dry_run*, persist the
    refreshed mapping + capability on *ds*.  Returns the re-read dataset
    record after persistence is verified.  For CREATED/FAILED datasets the
    status transition to VALIDATED is persisted in the same update; a
    dry-run performs no writes at all."""
    from financial_mcp.schema.profiler import profile_file
    from financial_mcp.schema.mapper import auto_map
    from financial_mcp.schema.capability import compute_profile
    from financial_mcp.datasets.models import DatasetStatus

    profile = profile_file(spec.path)
    mapping = auto_map(profile)
    if not mapping.auto:
        issues = "; ".join(f"[{i.issue}] {i.detail}" for i in mapping.issues)
        print(f"  AMBIGUOUS mapping for {fname}: {issues}")
        if dry_run:
            return ds
        # F-061 guard: only states that may legally transition to FAILED.
        if ds.status in (DatasetStatus.CREATED, DatasetStatus.FAILED):
            mgr.mark_failed(ds.dataset_id, f"ambiguous mapping for {fname}")
        return ds

    cap = compute_profile(
        ds.dataset_id, profile, mapping,
        allow_subunit=spec.allow_subunit,
        signed_coverage=None,
    )
    if dry_run:
        print(f"  [dry-run] would persist mapping + capability for "
              f"{ds.dataset_id} (status {ds.status}; no writes made)")
        return ds

    # Persist metadata on a fresh record: mark_validated() would re-read the
    # row and clobber the in-memory mapping/profile before they were written
    # (incident 2026-12-22: B/C ended up ACTIVE-validated with empty
    # column_mapping + null capability_profile).
    #
    # F4 fix: also persist the source-column type hints from this profiling
    # pass so later live recompute paths (no CSV re-read) can honour the
    # decimal gate.  Guarded: test fakes may return a bare object without
    # a .columns attribute.
    hints = (
        {c["name"]: c["value_type_hint"] for c in profile.columns}
        if hasattr(profile, "columns")
        else {}
    )
    fresh = mgr.get_dataset(ds.dataset_id)
    if fresh.status == DatasetStatus.INGESTING:
        print(
            f"  skip metadata refresh for {fresh.dataset_id}: "
            "ingestion is in progress"
        )
        return fresh
    fresh = mgr.update_dataset(
        fresh.dataset_id,
        column_mapping=mapping.to_dict(),
        value_type_hints=hints,
        capability_profile=cap,
    )
    if fresh.status in (DatasetStatus.CREATED, DatasetStatus.FAILED):
        fresh = mgr.mark_validated(fresh.dataset_id)

    # Verify the persistence actually took effect before claiming success.
    checked = mgr.get_dataset(ds.dataset_id)
    if not checked.column_mapping or checked.capability_profile is None:
        raise RuntimeError(
            f"dataset {ds.dataset_id} metadata persistence failed: "
            f"column_mapping/capability_profile are still empty after "
            f"update; refusing to claim success"
        )
    print(f"  mapping+capability persisted for {ds.dataset_id}")
    return checked


def register(mgr, dry_run: bool = False) -> dict:
    """Create or refresh metadata for the two datasets. Returns
    {source_filename: dataset-or-None (None = skipped ACTIVE, or
    record absent under dry-run)}.

    With *dry_run* the function performs zero writes: no dataset
    creation, no status transition, no metadata update.  It reports
    the planned actions.  For ACTIVE datasets the validation is
    purely on persisted state (no CSV profiling).
    """
    from financial_mcp.datasets.models import DatasetStatus

    out: dict = {}
    for fname, spec in DATASETS.items():
        ds = _find_dataset(mgr, fname)

        # Phase 9.2: a corrupt reference is never auto-activated and
        # never rewritten — report it and move on.
        if isinstance(ds, _CorruptDatasetReference):
            print(
                f"  [skipped_corrupt] {ds.dataset_id} ({fname}) persists "
                f"an invalid locale ({ds.error}); repair it "
                f"(update_dataset locale=<supported tag>) then re-run."
            )
            out[fname] = None
            continue

        # D3: already ACTIVE -> validate, then skip all mutation paths.
        if ds is not None and ds.status == DatasetStatus.ACTIVE:
            if dry_run:
                print(f"  [dry-run] {ds.dataset_id} ({fname}) is ACTIVE; "
                      f"would skip ingestion")
            else:
                _validate_active(ds, spec)
                print(f"  {ds.dataset_id} ({fname}) is ACTIVE with valid "
                      f"metadata; skipping ingestion")
            out[fname] = None
            continue

        if ds is None:
            if dry_run:
                print(f"  [dry-run] would create dataset for {fname}")
                out[fname] = None
                continue
            ds = mgr.create_dataset(
                name=spec.name,
                description=spec.description,
                source_filename=fname,
                file_path=spec.path,
                currency=spec.currency,
                allow_subunit=spec.allow_subunit,
                locale=spec.locale,
            )
            print(f"  created {ds.dataset_id} ({fname})")
        else:
            print(f"  reusing {ds.dataset_id} ({fname}) status={ds.status}")

        out[fname] = _refresh_metadata(ds, fname, spec, dry_run, mgr)
    return out


def ingest_one(mgr, fname: str, ds, spec: "_Spec") -> bool:
    from financial_mcp.schema.mapper import ColumnMapping
    import financial_mcp.ingest as fm_ingest

    mapping = ColumnMapping.from_dict(ds.column_mapping or {})
    if not mapping.canonical_to_source:
        raise RuntimeError(
            f"dataset {ds.dataset_id} ({fname}) has no persisted column_mapping; "
            "run registration (without --skip-ingest) to persist the mapping "
            "before ingestion — refusing to start with an empty mapping"
        )
    print(f"  ingesting {ds.dataset_id} -> alias "
          f"financial-{ds.dataset_id}-active ...")
    # The CSV pipeline owns the lifecycle, capability recomputation, and
    # activation. Keep the source hash in its single history record.
    result = fm_ingest.ingest_dataset_csv(
        spec.path,
        ds.dataset_id,
        mapping=mapping,
        currency=spec.currency,
        allow_subunit=spec.allow_subunit,
        file_hash=_file_hash(spec.path),
    )
    if result.error:
        print(f"  INGESTION FAILED: {result.error}")
        return False
    if not result.success or result.metadata_consistency != "consistent":
        diagnostic = (
            f"capability={result.capability_recomputation!r}, "
            f"metadata={result.metadata_persistence!r}"
        )
        print(f"  INGESTION INCOMPLETE: {diagnostic}")
        return False
    print(f"  OK: indexed={result.indexed_docs} staging={result.staging_index}")
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-path", default="")
    parser.add_argument("--dry-run", action="store_true",
                        help="Strictly read-only: report planned actions, "
                             "write nothing (SQLite, ES, history)")
    parser.add_argument("--skip-ingest", action="store_true",
                        help="Register metadata only; do not ingest")
    args = parser.parse_args()

    from financial_mcp.datasets.manager import DatasetManager
    mgr = DatasetManager(db_path=args.db_path)
    ids = register(mgr, dry_run=args.dry_run)

    if args.skip_ingest or args.dry_run:
        print("\nDataset IDs:")
        for fname, ds in ids.items():
            if ds is not None:
                print(f"  {ds.dataset_id}  ({fname})")
            else:
                print(f"  [skipped/absent] {fname}")
        return

    print(f"\n{'='*60}\nINGESTION (sequential, stop on first failure)\n{'='*60}")
    b = ids.get("Data_Finance_6_Bulan.csv")
    c = ids.get("Financ - Transactions.csv")
    b_ing = b is not None
    c_ing = c is not None
    if b_ing:
        ok_b = ingest_one(mgr, "Data_Finance_6_Bulan.csv", b,
                          DATASETS["Data_Finance_6_Bulan.csv"])
    else:
        ok_b = True
    if c_ing:
        ok_c = ingest_one(mgr, "Financ - Transactions.csv", c,
                          DATASETS["Financ - Transactions.csv"])
    else:
        ok_c = True
    if not (b_ing or c_ing):
        raise IngestSkip("all datasets already ACTIVE and valid; nothing to do")

    labels = []
    if b_ing:
        labels.append(f"B={'OK' if ok_b else 'FAILED'}")
    if c_ing:
        labels.append(f"C={'OK' if ok_c else 'FAILED'}")
    print(f"\nRESULT: " + " ".join(labels))
    if not (ok_b and ok_c):
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except IngestSkip as exc:
        print(f"SKIP: {exc}")
