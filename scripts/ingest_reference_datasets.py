"""Ingest the three reference CSVs into Elasticsearch per-dataset.

Usage:
    python -m scripts.ingest_reference_datasets [--dry-run]

Converts each CSV to the canonical JSON schema, then calls run_ingest
with the dataset-specific alias.  --dry-run stops before any ES write.
"""

import argparse
import json
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.schema.profiler import profile_file
from financial_mcp.schema.mapper import auto_map, apply_mapping
from financial_mcp.schema.normalizer import (
    normalize_date,
    normalize_amount,
    normalize_type,
    generate_transaction_id,
)

REFERENCE_DATASETS = [
    ("Daily Household Transactions", "IDR", "data/Daily Household Transactions.csv"),
    ("Data Finance 6 Bulan", "IDR", "data/Data_Finance_6_Bulan.csv"),
    ("Financ - Transactions", "IDR", "data/Financ - Transactions.csv"),
]


def csv_to_canonical_json(
    path: str,
    currency: str,
    dataset_id: str = "",
    *,
    allow_subunit: bool = False,
) -> list[dict]:
    """Read the CSV, auto-map its columns, and emit canonical documents."""
    fp = profile_file(path)
    mapping = auto_map(fp)
    if not mapping.auto:
        raise ValueError(
            f"auto mapping has unresolved issues for {path!r}: "
            f"{[(i.canonical, i.issue) for i in mapping.issues]}"
        )

    docs = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        import csv
        reader = csv.reader(f, delimiter=fp.delimiter)
        header = next(reader)
        for row_num, row in enumerate(reader, start=2):
            raw = dict(zip(header, row))
            canonical = apply_mapping(raw, mapping)

            tx_date = normalize_date(canonical.get("transaction_date"))
            amount = normalize_amount(
                canonical.get("amount"), allow_subunit=allow_subunit
            )
            tx_type = normalize_type(canonical.get("transaction_type"))

            if tx_date is None or amount is None or tx_type is None:
                continue

            category = canonical.get("category") or ""
            desc = canonical.get("description") or ""

            # Prefer source transaction_id when present; otherwise fall back
            # to a deterministic content-addressed ID.
            src_tx_id = canonical.get("transaction_id")
            if src_tx_id and str(src_tx_id).strip():
                tx_id = str(src_tx_id).strip()
            else:
                tx_id = generate_transaction_id(
                    dataset_id or path,
                    {
                        "date": tx_date,
                        "type": tx_type,
                        "amount": str(amount),
                        "category": category,
                        "description": desc,
                    },
                    row_num,
                )

            # signed_amount: use the source column when present, otherwise
            # apply the type-aware convention (Expense: -amount, else +amount).
            signed_src = canonical.get("signed_amount")
            if signed_src is not None and str(signed_src).strip():
                signed_val = normalize_amount(str(signed_src))
                doc_signed = signed_val if signed_val is not None else amount
            else:
                doc_signed = -amount if tx_type == "Expense" else amount

            doc = {
                "transaction_id": tx_id,
                "transaction_date": tx_date,
                "type": tx_type,
                "category": category or "Uncategorized",
                "amount": amount,
                "signed_amount": doc_signed,
                "source_account": canonical.get("source_account") or None,
                "destination_account": canonical.get("destination_account") or None,
                "description": desc or None,
                "parent_category": canonical.get("parent_category") or None,
                "pay_cycle": normalize_date(canonical.get("pay_cycle")) if canonical.get("pay_cycle") else None,
                "currency": currency,
            }
            docs.append(doc)

    return docs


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

    mgr = DatasetManager()
    existing = {d.dataset_name: d for d in mgr.list_datasets()}

    for name, currency, path in REFERENCE_DATASETS:
        ds = existing.get(name)
        if ds is None:
            print(f"[skip] {name!r} not registered; run register script first")
            continue

        # F-058: the persisted dataset record is authoritative — use its
        # currency and allow_subunit for the conversion and the ES
        # mapping; the reference table's currency is only the default
        # for datasets not yet registered.
        docs = csv_to_canonical_json(
            path, ds.currency, dataset_id=ds.dataset_id,
            allow_subunit=ds.allow_subunit,
        )
        print(f"[ok] {name!r}: {len(docs)} canonical documents  "
              f"dataset_id={ds.dataset_id} "
              f"currency={ds.currency} allow_subunit={ds.allow_subunit}")

        if args.dry_run:
            print(f"     [dry-run] skipping ES ingestion")
            continue

        # Write docs to a temp JSON file, then run the dataset ingest.
        # run_ingest re-resolves the same persisted configuration
        # (F-058) and runs the authoritative capability recomputation
        # (F-060).
        import financial_mcp.ingest as ing
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        ) as tf:
            # F-061: allow_subunit docs carry Decimal amounts; json.dump
            # must render them as bare JSON numbers (not str()), otherwise
            # the canonical 12-field contract is broken for the sub-unit path.
            json.dump(docs, tf, indent=2, default=_decimal_default)
            tmp_path = tf.name

        result = ing.run_ingest(tmp_path, dataset_id=ds.dataset_id)
        if result.success:
            print(f"     [ok] ingested {result.indexed_docs} docs  "
                  f"staging={result.staging_index}  alias->staging")
            if result.capability_recomputation:
                print(f"     capability: {result.capability_recomputation}")
        else:
            print(f"     [fail] {result.error}")
            sys.exit(1)


if __name__ == "__main__":
    main()
