# Phase 6.3.4 — Authoritative Mapping Consistency

**Date:** 2026-12-26
**Branch:** `phase-6.3-ingestion-lifecycle-hardening` (not merged)
**Base commit:** `f3187edc10e44e12069ce7bc724dfd7d4f752a40`

## Root cause

`ingest_dataset_csv()` converted CSV with the in-memory mapping candidate
before/without establishing that it was still the mapping persisted for
capability recomputation. In particular, a stored manual mapping was
preserved in SQLite but the CSV had already been converted with an
auto-resolved mapping. A manual update could also arrive after the guarded
mapping UPDATE and before Elasticsearch ingestion or capability
recomputation.

## Fix

- For `mapping=None`, an existing persisted manual/legacy mapping is selected
  for conversion. Automatic mappings continue to be profiled/refreshed against
  the current CSV schema.
- The repository now persists/selects the authoritative mapping and starts the
  durable ingestion in one SQLite write transaction. Its return value carries
  both the persistence policy and the mapping read back from SQLite. Conversion
  uses that mapping, not the earlier candidate.
- A SQLite trigger rejects mapping changes while dataset status is
  `INGESTING`. For CSV ingestion, `INGESTING` is retained through capability
  recomputation; only after recomputation does the dataset become `ACTIVE`.
  This closes the post-alias-switch/pre-recompute race as well as updates during
  conversion and bulk indexing.
- An unavailable, malformed, incomplete, or unpersistable authoritative
  mapping causes an explicit failed result before staging/bulk/alias operations.
  Mapping-resolution failure therefore does not create a misleading
  `metadata_consistency` value or an Elasticsearch success.
- The registration metadata refresh skips datasets already being ingested.
  This preserves the existing "do not touch INGESTING datasets" lifecycle
  behavior while respecting the new mapping guard.

## Concurrency guarantee and limits

SQLite serializes the mapping selection/persist decision and ingestion start.
A manual update committed before that transaction wins ownership and the
committed mapping is used for conversion. Once that transaction enters
`INGESTING`, the trigger prevents supported or direct SQL UPDATE statements
from changing `column_mapping` through CSV conversion, Elasticsearch bulk and
alias verification, and real capability recomputation. The mapping lock is
released by a terminal status transition. An ambiguous Elasticsearch switch
keeps the dataset `INGESTING`, so the map remains protected until reconciliation.

This is not atomicity across SQLite and Elasticsearch. An ES success can still
coexist with a SQLite metadata/recomputation failure; the existing lifecycle
records and result fields report that condition and recovery remains
alias-driven. The SQLite guard assumes writers use the database normally and
do not disable/drop triggers or forcibly change the dataset status. A mapping
change after the ingestion has reached a terminal status is outside this
ingestion lock and must be followed by capability recomputation.

## Tests

Focused tests use temporary SQLite databases, `FakeESClient`, and real
`DatasetManager.recompute_capabilities`. They assert actual documents passed to
the fake bulk client, persisted mappings, capability profiles, result fields,
and ingestion history. Covered cases include:

1. Existing manual mapping with no explicit mapping: converted document fields
   match the stored manual mapping.
2. Changed schema with an existing automatic mapping: refreshed mapping and
   converted document fields match.
3. Concurrent manual update before persistence: the manual mapping wins and is
   used for conversion and profile generation.
4. Concurrent manual update during real capability recomputation: SQLite
   rejects the mapping update while the lifecycle is `INGESTING`.
5. Mapping persistence/authority failure: no bulk call or alias switch occurs.

Verification:

- `uv run python -m pytest tests/ -q` — **1046 passed**, 1 existing anyio
  deprecation warning.
- `uv run python -m mypy financial_mcp/` — **Success**, no issues in 25 files.
- `git diff --check` — clean.
- No lint tool is configured in `pyproject.toml` or CI.
