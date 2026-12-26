# Phase 6.3.5 — Recovery-Aware Capability Completion

**Date:** 2026-12-26
**Branch:** `phase-6.3-ingestion-lifecycle-hardening` (not merged)
**Base commit:** `00ef7bf72e9c8df531721187932f7173bf75ca7d`

## Root cause

CSV ingestion retained `INGESTING` while capabilities were recomputed, but
`reconcile_stuck_ingestions()` treated an Elasticsearch alias match as
sufficient proof to activate the dataset. A crash after alias switch could
therefore bypass capability recomputation and expose a stale or missing
profile.

## Fix

- Schema version 4 adds durable `capability_status` and `capability_error`
  fields to `ingestion_history`. New CSV attempts start `pending`; successful
  CSV capability recomputation becomes `completed`; failures are recorded as
  `failed`. Legacy and non-CSV records default to `not_required`.
- The v4 migration conservatively marks pre-existing CSV attempts as
  `pending` when their dataset is still `INGESTING`; it does not infer
  completion from an alias or an old record status. It identifies CSVs from
  either the history filename or dataset filename, including blank legacy
  history filenames. Pre-existing non-CSV recovery keeps the `not_required`
  behavior.
- Recompute writes the capability profile and changes the ingestion state to
  `completed` in one SQLite transaction. A failure during that transaction
  rolls back both writes.
- CSV activation is guarded in SQLite by the matching completed ingestion
  record and `capability_status='completed'`. Recovery applies the same guard.
- If the alias is confirmed on staging but capability state is `pending` or
  `failed`, recovery records an explicit diagnostic and retains `INGESTING`.
  It does not attempt to recompute from an unverified alias or mapping.
- For a crash after alias switch but before the ingestion record is completed,
  recovery records verified staging metadata and closes the ingestion record,
  but keeps the dataset `INGESTING` until capability completion is resolved.
- Existing alias ambiguity remains non-destructive. Existing non-CSV and
  legacy recovery semantics remain unchanged.

## Recovery and concurrency guarantees

The capability profile and its durable `completed` state are committed
together in SQLite. Activation is a separate guarded SQLite transaction, so a
crash between those commits leaves a recoverable record: the next recovery can
verify the alias and activate only if the capability state is completed.
Repeated recovery is idempotent.

SQLite and Elasticsearch are not atomic. A crash can leave Elasticsearch
pointing at staging while SQLite remains `INGESTING`; recovery verifies the
actual alias before changing metadata. An unavailable or contradictory alias
is still ambiguous and is not modified. Pending or failed recomputation
requires operator intervention; this change deliberately does not auto-resume
recomputation. The mapping update guard remains in force while the dataset is
`INGESTING`.

## Tests

Added real temporary-SQLite and `FakeESClient` coverage for:

1. Crash after alias switch, before ingestion-record completion.
2. Crash after ingestion-record completion, before recomputation.
3. Failure during the atomic capability profile/state transaction, verifying
   rollback.
4. Process interruption after durable capability completion and before
   activation, followed by recovery.
5. Failed recomputation followed by recovery.
6. Repeated recovery after successful activation.
7. Non-CSV recovery compatibility.
8. Upgrade from schema v3 with both a stuck CSV record and a legacy
   non-CSV record.

The tests assert alias target, persisted mapping, capability profile,
capability status/error, dataset status, and ingestion history across the
recovery states.

## Verification

- `uv run python -m pytest tests/ -q` — **1053 passed**, 1 existing anyio
  deprecation warning.
- `uv run python -m mypy financial_mcp/` — **Success**, no issues in 25 files.
- `git diff --check` — clean.
- No lint tool is configured in `pyproject.toml`.
- A POSIX Docker run was attempted for the existing stdio portability test and
  the new recovery tests; the container exited with code 137 during dependency
  installation, before tests could run. The change itself adds no
  OS-specific code.

This report does not mark Phase 6.3 accepted. Independent review is required
before acceptance.
