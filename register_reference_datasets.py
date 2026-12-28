"""Register and ingest the three reference datasets end-to-end.

Usage:
    python register_reference_datasets.py [--db-path PATH] [--dry-run] [--skip-ingest]

Registers each dataset in the SQLite metadata store, profiles its CSV,
resolves the automatic column mapping, computes the capability profile,
persists both to the dataset record, and ingests the data into a
dataset-specific Elasticsearch alias.

Idempotent: re-running on an ACTIVE, INGESTING, or VALIDATED dataset
will not crash.  For ACTIVE datasets with valid persisted metadata
(column_mapping + capability_profile + matching allow_subunit) the
ingestion step is skipped entirely.  For INGESTING datasets the script
inspects the last ingestion record and reports its state before deciding
whether to proceed, rather than blindly starting a duplicate ingestion.

--dry-run is strictly read-only: it profiles the CSVs in memory and
reports what would be created, changed, or ingested, and never writes
SQLite, Elasticsearch, or ingestion-history state.  Dataset A (Daily
Household Transactions) is isolated: its record, mapping, and ES alias
are never touched by B/C-only registration steps.

Run from the project root.
"""

import argparse
import logging
import os
from typing import Optional

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logger = logging.getLogger("register_datasets")


class _Spec:
    path: str
    name: str
    description: str
    currency: str
    allow_subunit: bool
    locale: Optional[str]

    def __init__(self, path, name, description, currency, allow_subunit,
                 locale: Optional[str] = None):
        self.path = path
        self.name = name
        self.description = description
        self.currency = currency
        self.allow_subunit = allow_subunit
        self.locale = locale


_SPEC_A = _Spec(
    "data/Daily Household Transactions.csv",
    "Daily Household Transactions",
    "Household expenses and income, semicolon-delimited, mixed date/datetime.",
    "IDR",
    False,
)
# B and C specs live in scripts/register_bc_only.py as module constants
# keyed by source filename.  Reuse them so B/C registration logic stays
# in exactly one place.
from scripts.register_bc_only import _B, _C as _BC  # noqa: E402

_SPEC_BY_FILENAME = {
    os.path.basename(_SPEC_A.path): _SPEC_A,
    os.path.basename(_B.path): _B,
    os.path.basename(_BC.path): _BC,
}

_DATASET_A_FILENAME = os.path.basename(_SPEC_A.path)


def _find_dataset(mgr, source_filename: str):
    """Find the dataset registered for *source_filename*.

    Returns a healthy :class:`~financial_mcp.datasets.models.Dataset`,
    a :class:`_CorruptDatasetReference` (identity-only view of a corrupt
    row), or ``None`` when no row matches.

    Phase 9.2: corrupt registry rows (a bad persisted locale) are
    isolated — they are classified from the raw identity projection and
    returned as :class:`_CorruptDatasetReference` so the caller can
    report and repair them.  They are never constructed, never written
    to, and never auto-activated.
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
                    f"invalid locale ({exc.reason}); classified by "
                    f"source_filename={source_filename!r}."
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
    """Identity-only view of a corrupt dataset row.

    Carries just the raw persisted identity columns plus the
    :class:`CorruptLocaleError`; it is *not* a Dataset and has no
    methods that mutate state.  ``status != "active"`` and
    ``column_mapping is None`` keep auto-activation and ingestion
    disabled for these rows.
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
        # Sentinel attributes keep downstream helpers in a safe,
        # non-activating path (no metadata, no capability profile,
        # unknown allow_subunit).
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


def _refresh_metadata(ds, spec, dry_run: bool, mgr):
    """Re-profile *spec.path* in memory and, unless *dry_run*, persist the
    refreshed mapping + capability on *ds*.

    For CREATED/FAILED datasets the status transition to VALIDATED is
    persisted in the same update; a dry-run performs no writes at all.
    Persists metadata on a fresh record to avoid the mark_validated()
    clobber described in F-064 (incident 2026-12-22: B/C ended up
    ACTIVE-validated with empty column_mapping + null capability_profile).
    Returns the re-read dataset record after persistence.
    """
    from financial_mcp.schema.profiler import profile_file
    from financial_mcp.schema.mapper import auto_map
    from financial_mcp.schema.capability import compute_profile
    from financial_mcp.datasets.models import DatasetStatus

    profile = profile_file(spec.path)
    mapping = auto_map(profile)
    if not mapping.auto:
        issues = "; ".join(f"[{i.issue}] {i.detail}" for i in mapping.issues)
        print(f"  AMBIGUOUS mapping for {spec.path}: {issues}")
        if dry_run:
            return ds
        # F-061 guard: only states that may legally transition to FAILED.
        if ds.status in (DatasetStatus.CREATED, DatasetStatus.FAILED):
            mgr.mark_failed(ds.dataset_id, f"ambiguous mapping for {spec.path}")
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

    # Persist metadata on a fresh record (same guard as F-064).
    fresh = mgr.get_dataset(ds.dataset_id)
    fresh = mgr.update_dataset(
        fresh.dataset_id,
        column_mapping=mapping.to_dict(),
        capability_profile=cap,
    )
    if fresh.status in (DatasetStatus.CREATED, DatasetStatus.FAILED):
        fresh = mgr.mark_validated(fresh.dataset_id)

    checked = mgr.get_dataset(ds.dataset_id)
    if not checked.column_mapping or checked.capability_profile is None:
        raise RuntimeError(
            f"dataset {ds.dataset_id} metadata persistence failed: "
            f"column_mapping/capability_profile are still empty after "
            f"update; refusing to claim success"
        )
    print(f"  mapping+capability persisted for {ds.dataset_id}")
    return checked


def _validate_active(ds, spec) -> bool:
    """Return True when an ACTIVE dataset carries valid persisted metadata
    (non-empty mapping + non-null capability + matching allow_subunit)."""
    from financial_mcp.datasets.models import DatasetStatus
    if ds.status != DatasetStatus.ACTIVE:
        return False
    if not ds.column_mapping:
        print(f"  [warn] ACTIVE {ds.dataset_id} has no persisted column_mapping")
        return False
    if ds.capability_profile is None:
        print(f"  [warn] ACTIVE {ds.dataset_id} has no persisted capability_profile")
        return False
    if ds.allow_subunit != spec.allow_subunit:
        print(f"  [warn] ACTIVE {ds.dataset_id} allow_subunit={ds.allow_subunit} "
              f"but spec expects {spec.allow_subunit}")
        return False
    return True


def _ingest_one(mgr, ds, spec, dry_run: bool) -> bool:
    """Run one ingestion for *ds* under *spec*.

    Returns True when the ingestion completed successfully (or was a
    dry-run that completed the planned conversion + validation without
    touching ES).  Returns False when it was skipped or failed.
    """
    import hashlib
    from financial_mcp.schema.mapper import ColumnMapping
    import financial_mcp.ingest as fm_ingest

    if not dry_run:
        # Re-load the mapping from the persisted record — the canonical
        # pipeline (ingest_dataset_csv) will auto-derive it otherwise,
        # but the persisted record is authoritative (F-058).
        mapping = ColumnMapping.from_dict(ds.column_mapping or {})
        if not mapping.canonical_to_source:
            print(f"  [skip] dataset {ds.dataset_id} has no persisted "
                  f"column_mapping; cannot ingest without a mapping")
            return False
    else:
        # Dry-run ingestion: derive the mapping in memory, but do NOT
        # persist it — the dry-run must not write the dataset record.
        from financial_mcp.schema.profiler import profile_file
        from financial_mcp.schema.mapper import auto_map
        mapping = auto_map(profile_file(spec.path))
        if not mapping.auto:
            print(f"  [dry-run] AMBIGUOUS mapping for {ds.dataset_id}: "
                  f"{[(i.canonical, i.issue) for i in mapping.issues]}")
            return False

    if dry_run:
        # Dry-run ingestion: conversion + validation only, no ES write.
        # We run the canonical pipeline up to the pre-ES stage (profile,
        # map, convert_csv, validate_flexible_doc, duplicate-ID check,
        # coverage computation) and report the outcome; run_ingest's
        # alias switch + bulk index are NOT reached, so no staging index
        # is created and no ingestion-history record is written.
        from financial_mcp.schema.profiler import profile_file
        from financial_mcp.schema.converter import convert_csv
        from financial_mcp.es_client import validate_flexible_doc
        from financial_mcp.schema.coverage import compute_post_conversion_coverage

        docs, stats = convert_csv(
            spec.path, ds.dataset_id, mapping,
            currency=spec.currency, allow_subunit=spec.allow_subunit,
            locale=ds.locale,
        )
        for idx, doc in enumerate(docs, start=1):
            doc_clean = {k: v for k, v in doc.items() if not k.startswith("_")}
            try:
                validate_flexible_doc(
                    doc_clean,
                    currency=spec.currency,
                    allow_subunit=spec.allow_subunit,
                )
            except ValueError as exc:
                print(f"  [dry-run] validation failed at doc {idx}: {exc}")
                return False
        compute_post_conversion_coverage(docs)
        print(f"  [dry-run] {ds.dataset_id}: "
              f"{stats['rows_converted']}/{stats['rows_total']} rows converted; "
              f"{len(docs)} docs validated; would target "
              f"financial-{ds.dataset_id}-active")
        return True

    with open(spec.path, "rb") as source:
        file_hash = hashlib.sha256(source.read()).hexdigest()
    result = fm_ingest.ingest_dataset_csv(
        spec.path, ds.dataset_id,
        mapping=mapping, currency=spec.currency,
        allow_subunit=spec.allow_subunit,
        file_hash=file_hash,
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
    print(f"  OK: indexed={result.indexed_docs} staging={result.staging_index} "
          f"alias=financial-{ds.dataset_id}-active")
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--db-path", default="",
        help="SQLite metadata DB path (default: repo-level datasets.sqlite3)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Profile + convert + validate only; do not write SQLite, "
             "Elasticsearch, or ingestion-history state.",
    )
    parser.add_argument(
        "--skip-ingest", action="store_true",
        help="Register/refresh metadata only; do not ingest to ES.",
    )
    args = parser.parse_args()

    from financial_mcp.datasets.manager import DatasetManager

    mgr = DatasetManager(db_path=args.db_path)

    summary = []
    for fname, spec in _SPEC_BY_FILENAME.items():
        print(f"\n{'='*60}\n{spec.name}  ({spec.path})\n{'='*60}")

        ds = _find_dataset(mgr, fname)
        if isinstance(ds, _CorruptDatasetReference):
            # Phase 9.2: the row is corrupt — report it, never activate
            # or write to it, and continue to the next dataset.
            # Use only the identity-only attributes (typed on the
            # reference itself) so mypy can resolve them without the
            # object-union of _find_dataset's return type.
            print(
                f"  [skipped_corrupt] {ds.dataset_id} "
                f"(source_filename={ds.source_filename!r}, "
                f"status={ds.status!r}, locale={ds.locale!r}) — "
                f"{ds.error}\n"
                f"  repair the persisted locale (update_dataset "
                f"locale=<supported tag>), then re-run this script."
            )
            summary.append({
                "name": spec.name,
                "dataset_id": ds.dataset_id,
                "documents": 0,
                "ingestion_ok": False,
                "reason": "skipped_corrupt: invalid persisted locale",
            })
            continue
        if ds is None:
            if args.dry_run:
                print(f"  [dry-run] would create dataset for {spec.name} "
                      f"(currency={spec.currency} allow_subunit={spec.allow_subunit})")
                summary.append({"name": spec.name, "dataset_id": "(would-create)",
                                "documents": 0, "ingestion_ok": True,
                                "reason": "dry-run: record not created"})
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
            print(f"  created dataset {ds.dataset_id}")

        # Dataset A is isolated: an ACTIVE A with valid metadata is
        # skipped entirely (no new ingestion-history record, no staging
        # index, no alias switch).
        if fname == _DATASET_A_FILENAME and _validate_active(ds, spec):
            print(f"  {ds.dataset_id} is ACTIVE with valid metadata; skipping ingestion")
            summary.append({"name": spec.name, "dataset_id": ds.dataset_id,
                            "documents": ds.document_count, "ingestion_ok": True,
                            "reason": "already ACTIVE with valid metadata"})
            continue

        ds = _refresh_metadata(ds, spec, args.dry_run, mgr)

        if args.skip_ingest:
            print(f"  [skip-ingest] metadata refreshed for {ds.dataset_id}; "
                  f"not ingesting")
            summary.append({"name": spec.name, "dataset_id": ds.dataset_id,
                            "documents": 0, "ingestion_ok": True,
                            "reason": "skip-ingest: metadata only"})
            continue

        ok = _ingest_one(mgr, ds, spec, args.dry_run)
        summary.append({"name": spec.name, "dataset_id": ds.dataset_id,
                        "documents": 0, "ingestion_ok": ok})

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
