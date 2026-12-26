# Phase 6.3.7 — Lifecycle Concurrency Closure

**Date:** 2026-12-26  
**Branch:** `phase-6.3-ingestion-lifecycle-hardening` (not merged)  
**Base commit:** `72c0e792c40dd113e2034478967bc6724ce986bb`

## Findings addressed

### Authoritative previous-active snapshot

Both ordinary and mapping-aware ingestion starts now read status, active index,
active alias, and document count after acquiring SQLite's write transaction.
The transaction persists those values, along with the previous status, in the
new ingestion-history columns and returns the same snapshot to the caller.
`run_ingest()` and CSV conversion-failure handling use this snapshot for
recovery; they no longer use a pre-start `Dataset` object. Legacy ingestion
records continue to use their available history fields or the compatibility
fallback.

The schema is now version 5. Existing databases add the recovery-intent fields
through the forward migration; fresh databases create them directly.

### Stale metadata writes

Repository metadata updates now accept a dataset ID and explicit field patches.
They reject lifecycle and Elasticsearch active-state fields and update only
the named metadata columns. Configuration patches are checked against the
current row inside the SQLite write transaction and rejected while ingestion
is unresolved. Display metadata remains editable. MCP and registration callers
use explicit patches; lifecycle state continues through guarded transitions.

### Atomic deletion claim

Deletion conditionally claims `DELETING` only from the lifecycle's allowed
states and refuses a dataset with an open ingestion record. The claim and an
ingestion start serialize through SQLite; a start after the claim sees
`DELETING`, while deletion after a start sees `INGESTING` or an open owner.
Final `DELETED` state and ingestion-history purge are committed in the same
transaction. A repeated delete completes a prior interrupted `DELETING`
claim or returns the already-deleted row. Deletion does not contact
Elasticsearch.

## Concurrency guarantees and limitations

The dataset snapshot and ingestion-history intent are captured in the same
SQLite transaction that claims `INGESTING`. Cooperating starts/deletes using
the same SQLite database serialize; a failed later attempt restores the
previous state recorded by its own start transaction, not a stale caller
snapshot. Metadata patches cannot write lifecycle/active-index columns, and
configuration updates cannot pass the live `INGESTING` guard.

SQLite and Elasticsearch are not one atomic system. This change does not make
alias changes globally transactional or coordinate independent applications
that bypass these repository operations. The existing alias verification and
reconciliation paths remain responsible for cross-system ambiguity. A crash
after the durable `DELETING` claim but before finalization leaves the row
`DELETING`; repeating deletion safely finalizes it.

Legacy history rows have no reconstructed previous status/alias/count; failure
recovery can use their stored previous index and compatibility arguments, but
cannot infer the missing historical values. Newly created attempts persist the
complete required snapshot.

## Regression tests

The Phase 6.3.7 tests use temporary SQLite databases and two independent
connections. They cover both ordinary and mapping-aware starts after an
intervening A-to-B ingestion, durable snapshot contents, failure restoration
to B, stale metadata updates, configuration-update rejection during
ingestion, deletion/start ordering in both directions, open-record deletion
protection, and idempotent deletion. Existing fixture-only full-row writes
were moved behind an explicitly unsafe test helper; production code has no
Dataset snapshot save path.

## Verification

- `python -m pytest -q` — **1066 passed**, 1 existing anyio deprecation warning.
- Focused Phase 6.3.1–6.3.3 and 6.3.5–6.3.7 suites — **59 passed**.
- `python -m mypy financial_mcp/` — **Success**, no issues in 25 source files.
- `git diff --check` — clean.
- POSIX Docker (`python:3.14-slim`): stdio portability plus Phase 6.3.1,
  6.3.6, and 6.3.7 suites — **44 passed**.
- No lint tool is configured in `pyproject.toml`.
