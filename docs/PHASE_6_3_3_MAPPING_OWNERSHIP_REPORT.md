# Phase 6.3.3 — Auto Mapping Ownership & Refresh Semantics Report

**Date:** 2026-12-25
**Branch:** `phase-6.3-ingestion-lifecycle-hardening` (no merge)
**Base commit:** `f030567` (Phase 6.3.2 — mapping persistence consistency)
**Scope:** Close the remaining P1 inconsistency — automatic mappings were
treated as manual whenever the stored `column_mapping` was non-empty.

---

## 1. Root cause

`repo.persist_resolved_mapping` (Phase 6.3.1, policy `fill_if_empty`) wrote
the resolved mapping only when the stored one was empty/NULL. A stored
**automatic** mapping (`auto: true`) is non-empty, so a re-ingest with a
changed CSV schema returned `"preserved_manual"`: the old automatic mapping
was kept, ES ingested documents converted with the new in-memory mapping,
and capability recomputation rebuilt the profile from the **old** stored
mapping. The Phase 6.3.2 gate did not catch this because `"preserved_manual"`
counted as a successful persist.

The Phase 6.3.2 report flagged this as a known limitation; this phase closes
it.

## 2. Mapping ownership rules

Ownership is the `auto` boolean stored inside `column_mapping`:

| Stored `column_mapping` | Policy result | Stored mapping after |
|-------------------------|---------------|----------------------|
| empty / NULL / `'{}'` / `'null'` | `"persisted"` | the resolved mapping |
| `auto: true` (automatic) | `"refreshed_auto"` | the newly resolved mapping |
| `auto: false` (manual) or `auto` missing (legacy) | `"preserved_manual"` | unchanged (manual) |
| dataset missing | `"not_found"` | — |
| any exception | `"failed: <reason>"` | unchanged |

The resolved mapping written is the one the ingestion actually used: an
auto-resolved mapping (`auto_map`, `auto: true`) or a caller-supplied
mapping (`mapping=` argument, `auto` as supplied). A caller-supplied manual
mapping therefore replaces an automatic one and turns the stored mapping
into manual; a manual mapping is never replaced by an automatic one.

`value_type_hints` are replaced together with the mapping on persist and
refresh (hints are keyed by source column names, so old hints are stale
after a schema change). When a manual mapping is preserved, hints are filled
only when still empty (F4), as before.

## 3. Atomic persistence behavior

The ownership decision is made **inside SQLite**, not in application code.
`persist_resolved_mapping` runs one transaction (`with self.conn`) with two
guarded UPDATEs:

1. empty-mapping write — `WHERE column_mapping IS NULL OR column_mapping IN
   ('', '{}', 'null')`;
2. automatic refresh — `WHERE CASE WHEN json_valid(column_mapping) THEN
   json_extract(column_mapping, '$.auto') END = 1`.

There is no read-then-write: each UPDATE re-evaluates its ownership
predicate after SQLite grants the write lock, and `rowcount > 0` is the
only signal that a write happened. `json_valid` is checked before
`json_extract` because `json_extract` raises `OperationalError` on
malformed JSON; malformed/legacy mappings therefore fail the refresh
predicate (treated as non-auto, preserved).

## 4. Concurrency guarantees

A manual mapping committed by another connection can never be overwritten
by an automatic refresh:

- the guarded UPDATE's predicate is evaluated under the write lock, so a
  concurrent commit either happens before the transaction (the predicate
  then sees `auto: false` → 0 rows → `"preserved_manual"`) or after it
  commits (the manual write then overwrites the fresh auto mapping, which
  is the manual owner's right);
- in neither ordering does an automatic write clobber a manual mapping.

The test suite reproduces the race deterministically via
`sqlite3.Connection.set_trace_callback`: a second connection commits the
manual mapping at the moment the repository transaction begins (`BEGIN`),
before the refresh UPDATE executes; the result is `"preserved_manual"`,
the manual mapping is intact, and the capability profile reflects the
manual mapping (no `description` field).

## 5. Failure and retry semantics

Unchanged from Phase 6.3.2 and now covering refresh failures:

- refresh raises (`"failed: <reason>"`): capability recomputation is
  **skipped** (`"skipped: mapping persistence failed (failed: …)"`), the
  stored old automatic mapping is left untouched and is **not** used for
  recomputation, `metadata_consistency == "inconsistent"`; ES ingestion
  outcome (`success`, `indexed_docs`, alias switch, `completed` record) is
  preserved — no rollback, no misreport;
- retry: a second `ingest_dataset_csv` re-attempts the persist. On success
  the policy is `"refreshed_auto"`, recomputation runs against the new
  mapping, `metadata_consistency == "consistent"`; the failed attempt is
  already recorded as `failed:` + `inconsistent`.

`mapping_persistence` now distinguishes: `persisted`, `refreshed_auto`,
`preserved_manual`, `not_found`, `failed: <reason>` — an additive change
(new value); existing values keep their meaning.

## 6. Changes

| File | Change |
|------|--------|
| `financial_mcp/datasets/repository.py` | `persist_resolved_mapping`: ownership-aware guarded refresh UPDATE (`refreshed_auto`); docstring updated. |
| `financial_mcp/ingest.py` | Doc comments only: `IngestResult.mapping_persistence` value list, `_persist_resolved_mapping` policy, call-site comment. Gate logic unchanged (only `failed:*`/`not_found` block recomputation). |
| `tests/test_phase633_mapping_ownership.py` (new) | 6 tests over real temp SQLite + `FakeESClient` + real `recompute_capabilities`. |
| `docs/PHASE_6_3_3_MAPPING_OWNERSHIP_REPORT.md` (new) | This report. |
| `CHANGELOG_FIXES.md` | Fix #56. |

## 7. Test evidence

New tests (`tests/test_phase633_mapping_ownership.py`):

1. `test_empty_mapping_persisted` — empty mapping → `persisted`, `auto` true
   stored, profile written, recompute once, consistent, history `completed`.
2. `test_manual_mapping_never_overwritten` — manual mapping → byte-for-byte
   unchanged, `preserved_manual`, recompute uses it, consistent.
3. `test_changed_schema_refreshes_auto_mapping` — old auto mapping (column
   `date`) + CSV with `tanggal` → `refreshed_auto`, stored mapping now maps
   `transaction_date` → `tanggal`, profile written from the refreshed
   mapping, consistent.
4. `test_refresh_failure_skips_recomputation` — persist raises → ES outcome
   intact (`success`, `indexed_docs == 2`, dataset `active`, history
   `completed`), `mapping_persistence` starts `failed:` with the exception,
   recompute not called, `capability_recomputation` starts `skipped:`,
   `metadata_consistency == "inconsistent"`, stale mapping untouched, no
   profile written.
5. `test_refresh_failure_then_retry_recovers` — first run inconsistent and
   old mapping/profile state intact; retry → `refreshed_auto`, recompute
   runs, consistent, stored mapping and profile reflect the new schema.
6. `test_manual_commit_wins_inside_refresh_transaction` — concurrent manual
   commit at `BEGIN` → `preserved_manual`, manual mapping stored, profile
   built from the manual mapping.

Results:

- `pytest tests/test_phase633_mapping_ownership.py -q` → **6 passed**
- `pytest tests/test_phase631_recovery_gap_closure.py tests/test_phase632_mapping_consistency.py -q` → **31 passed**
- `pytest -q` → **1044 passed**, 1 warning (anyio deprecation)
- `mypy financial_mcp/ingest.py financial_mcp/datasets/repository.py financial_mcp/datasets/manager.py`
  → **Success: no issues found in 3 source files**
- `mypy financial_mcp/` (CI command) → **Success: no issues found in 25 source files**
- `git diff --check` → clean (exit 0)
- ruff: **not installed** in `.venv` and not on PATH; no lint tool configured
  in `pyproject.toml` — lint was not run.

## 8. Remaining limitations

- **Legacy mappings without an `auto` key** (persisted before Phase 6.3.1,
  e.g. hand-written JSON in the reference scripts' format) are treated as
  manual and never refreshed. Converting them is an explicit operator
  action, not automatic.
- **Caller-supplied mapping with `auto: true`** (e.g. a reference script
  passing a fixed mapping) is treated as automatic ownership and may be
  refreshed by a later auto-resolved ingest of a changed CSV. Callers that
  intend a fixed mapping must pass `auto: false`.
- **No automatic retry of the mapping write** — recovery remains an
  operator retry of `ingest_dataset_csv`.
- **ES document content is not re-derived from the stored mapping**: the
  ingestion converts with the in-memory mapping it resolved; the stored
  mapping records what was used. The guard only ensures the stored mapping
  matches the ingestion that produced the documents.
