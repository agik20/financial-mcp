# Phase 6.3.6 — Completed-Record Recovery Metadata Closure

**Date:** 2026-12-26
**Branch:** `phase-6.3-ingestion-lifecycle-hardening` (not merged)
**Base commit:** `190a9e77445ef62fc36b5c558863cdf60fdc7682`

## Root cause

CSV success completes its ingestion-history record before persisting active
index metadata. A crash between those operations left a completed record with
pending/failed capability state, an alias on staging, and stale SQLite active
metadata. Recovery correctly avoided activation, but returned before repairing
the alias-verified metadata.

## Fix

- For a completed CSV record with pending/failed capability state, recovery
  now persists active index, alias, document count, and `last_ingested_at`
  after confirming the alias points to the recorded non-empty staging index.
- A new guarded repository update requires the dataset to remain `INGESTING`
  and the matching record to remain the latest completed ingestion with
  pending/failed capability state and the same staging index. This prevents a
  stale recovery from overwriting a concurrent lifecycle transition or newer
  ingestion.
- The timestamp is taken from the durable ingestion completion time (or the
  creation time for legacy records without one), making repeated recovery
  stable. A failed SQLite write is rolled back and reported;
  a zero-row guarded update is reported as a concurrent change. Neither path
  advances lifecycle state.
- Capability state and error are not changed. The dataset remains `INGESTING`
  and is never activated by this metadata-repair path.
- An unresolved or mismatched alias does not attempt metadata persistence.
  Legacy/non-CSV recovery behavior is unchanged.

## Concurrency and atomicity

Elasticsearch alias resolution remains the prerequisite for metadata repair.
The SQLite `UPDATE` then checks both current dataset status and that this
specific ingestion is still the newest pending/failed completed record. If a
concurrent process changes the dataset state or starts a newer attempt, the
guard matches no row and recovery leaves the newer state untouched.

This does not make SQLite and Elasticsearch atomic. The alias may change after
it is verified and before the SQLite write; recovery stores only the verified
observation and still retains `INGESTING`. Ambiguous alias outcomes are
non-destructive, and capability recomputation/activation remain separate
durable steps.

## Regression tests

Eight tests use real temporary SQLite and `FakeESClient`:

1. First-ingestion interruption explicitly completes the history record
   without invoking active-metadata persistence, then verifies recovery.
2. Reingestion retains prior active metadata while the alias still points to
   the old index, then replaces it only after the staging alias is confirmed.
3. Verified staging index, alias, count, and timestamp persist while status
   remains `INGESTING`.
4. Failed capability state and its diagnostic survive metadata repair.
5. Injected SQLite metadata-write failure leaves dataset metadata, capability
   state, and lifecycle unchanged.
6. Repeated recovery preserves the same verified metadata and pending state.
7. Unresolvable alias lookup performs no metadata update.
8. Operator-triggered recomputation queries the recovered alias and uses the
   persisted authoritative mapping.

## Verification

- `uv run python -m pytest tests/ -q` — **1061 passed**, 1 existing anyio
  deprecation warning.
- `uv run python -m mypy financial_mcp/` — **Success**, no issues in 25 files.
- `git diff --check` — clean.
- POSIX Docker (`python:3.14-slim`): `tests/test_phase627_mcp_stdio.py` and
  `tests/test_phase636_completed_record_metadata_recovery.py` — **13 passed**.
- No lint tool is configured in `pyproject.toml`.
