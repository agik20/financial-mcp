# Phase 6.3.1 — Recovery Gap Closure Report

**Date:** 2026-12-24
**Branch:** `phase-6.3-ingestion-lifecycle-hardening` (no merge)
**Base commit:** `645e776` (Phase 6.3 — ingestion lifecycle hardening)
**Scope:** Close the four recovery gaps left open by Phase 6.3 (three P0, one P1).

---

## 1. Summary

| ID | Severity | Gap | Status |
|----|----------|-----|--------|
| P0-a | P0 | Ingestion start was two separate writes (status transition + record INSERT); a crash between them left INGESTING with no attempt row | **FIXED** |
| P0-b | P0 | Recovery ordered the writes the opposite way from the success path, so a crash between them left `ACTIVE + in_progress` that the next reconcile skipped | **FIXED** |
| P0-c | P0 | Staging-index metadata persistence was best-effort (`try/except` + log); a failure still proceeded to bulk ingest | **FIXED** |
| P1 | P1 | `ingest_dataset_csv` persisted `value_type_hints` but never the resolved `column_mapping`, and could clobber a valid manual mapping | **FIXED** |

Verification: `pytest -q` → **1033 passed**, 1 warning (anyio deprecation).
Phase 6.3.1 module: **26 passed** (2.94s). `mypy` on the three changed
production modules: **Success: no issues found in 3 source files**.

---

## 2. Changes

### 2.1 Repository (`financial_mcp/datasets/repository.py`)

- **`start_ingestion_atomic(...)` (new)** — one SQLite transaction performs
  the guarded status `UPDATE datasets … WHERE status=?` **and** the
  `INSERT INTO ingestion_history`. Returns `(ingestion_id, None)` only when
  the transition actually fired, else `(None, reason)` with no write applied.
  The FAILED → VALIDATED → INGESTING walk happens inside the same
  transaction (the state machine has no direct FAILED → INGESTING edge).
  `with self.conn` rolls the whole unit back on any `sqlite3.Error`.
- **`start_ingestion_atomic` rejects `status == 'ingesting'` explicitly.**
  Without this guard the status-guarded UPDATE would match the status it
  writes (`ingesting` → `ingesting`) and let a second concurrent attempt win.
- **`persist_resolved_mapping(...)` (new)** — policy `fill_if_empty`:
  a guarded `UPDATE datasets … WHERE column_mapping IS NULL OR IN ('', '{}', 'null')`.
  Returns `"persisted"`, `"preserved_manual"`, or `"not_found"`. A manual
  (non-empty) mapping is never overwritten; `value_type_hints` are filled
  independently when still empty, so preserving a manual mapping never drops
  the profiling-time type hints.
- **`ingestion_history()` ordering** — `ORDER BY created_at DESC, rowid DESC`.
  Timestamps have one-second granularity (`%Y-%m-%dT%H:%M:%SZ`); two
  attempts in the same second previously had an undefined order, which made
  "the latest attempt" ambiguous in tests and in recovery.

### 2.2 Manager (`financial_mcp/datasets/manager.py`)

- **`start_ingestion`** now delegates to `repo.start_ingestion_atomic` — the
  two-write window is gone.
- **`reconcile_stuck_ingestions` — record-first ordering** — the recovery
  path now closes the ingestion record **before** activating the dataset,
  matching the success path (`finish_ingestion_success`). Each intermediate
  state is resolvable on a repeat call:
  - `in_progress` + alias on staging → record completed, then activate;
  - `completed` + not-yet-active → activate;
  - `ACTIVE` + still-open record → repaired by the new ACTIVE branch.
- **`reconcile_stuck_ingestions` — ACTIVE + open record repair** — the
  legacy intermediate state (`ACTIVE` with an `in_progress` record) was
  skipped forever because reconcile only scanned INGESTING. It is now
  resolved against the live alias: alias on staging + dataset already on
  staging → close record `completed`; alias on the dataset's active index →
  close record `failed`; anything else → `ambiguous`, no state change.
- **`_resolve_alias_safely(resolver, alias)` (new)** — a resolver that
  **raises** (ES unreachable, socket error) is treated exactly like one
  returning `None`: the lookup is unresolvable, so recovery reports
  `ambiguous` and changes no durable state. Previously an exception escaped
  the reconcile loop.

### 2.3 Ingest (`financial_mcp/ingest.py`)

- **Durable staging metadata is a precondition for bulk.** `note_staging_index`
  is now hard-fail: a raised repository exception **and** a `False` return
  (record not `in_progress` / not found) both abort the run before the first
  bulk write or alias switch, via `RuntimeError`. Previously the exception
  was swallowed and only logged as a warning.
- **`_persist_resolved_mapping(...)` (new)** — persists the resolved
  `column_mapping` (auto-generated or caller-supplied) plus the
  profiling-time `value_type_hints` **before** capability recomputation,
  which rebuilds its synthetic profile from the stored mapping. Records
  which policy applied on `IngestResult.mapping_persistence`
  (`persisted` / `preserved_manual` / `not_found` / `failed: …`). Never
  raises — the ingest proceeds with the in-memory mapping regardless.
- The old unconditional dataset-row overwrite that could clobber a manual
  mapping is gone; the guarded SQL UPDATE in the repository now decides.

### 2.4 Tests (`tests/test_phase631_recovery_gap_closure.py`, new — 1012 lines)

26 tests, real temp SQLite + mocked Elasticsearch (`FakeESClient` with
alias/index state, not just call assertions). Assertions read real SQLite
state (dataset row, ingestion history, alias target, index preservation).

| Class | Tests | Covers |
|-------|-------|--------|
| `TestBaselineLifecycle` | 01–04 | first ingest success/failure, re-ingest success/failure preserving previous ACTIVE |
| `TestAtomicStart` | 05a–05b | history INSERT failure rolls the status update back; both writes present on success |
| `TestCrashBoundaries` | 06–11 | crash after staging creation, after staging metadata, mid-bulk, after alias switch, after record completion, during dataset activation |
| `TestRepeatedReconcile` | 12, 12b | repeated reconcile is idempotent; legacy `ACTIVE + in_progress` repaired |
| `TestAliasResolverUnavailable` | 13, 13b | unresolvable alias never changes state; resolver raising is treated as unavailable |
| `TestStagingMetadataDurability` | 14a–14c | `False` return and repository exception both prevent bulk + alias; abort leaves no active dataset or alias |
| `TestConcurrentAttempts` | 15, 15b | second start rejected while INGESTING; concurrent start via stale status |
| `TestMappingPersistence` | 16a–16e | repository round-trip, manual mapping preserved, `ingest_dataset_csv` persists auto mapping, preserves manual mapping, capability recompute sees the persisted mapping |

---

## 3. Defects found while running the new tests

Three failures surfaced during the Phase 6.3.1 test run; all were in the
test harness or a latent production ordering issue, not regressions of the
four fixes:

1. **`ingestion_history()` same-second ordering** — `ORDER BY created_at DESC`
   with one-second timestamps returned the older record first when two
   attempts landed in the same second (tests 04/08 saw `completed` instead
   of `failed`). Fixed in production (`rowid DESC` tiebreak) and mirrored in
   the test helper. This also made recovery's "latest attempt" selection
   nondeterministic.
2. **Test 08 bulk patch signature** — `helpers.bulk` calls
   `client.bulk(*args, operations=…)`, so the patched stub needed
   `crash_mid_bulk(operations, **kw)`, not `(ops, **kw)`.
3. **Test 05a connection patch** — `repo.conn` is a read-only property;
   the crash-injection wrapper must be set on `repo._conn`.

---

## 4. Verification

```
pytest tests/test_phase631_recovery_gap_closure.py -q
  → 26 passed, 1 warning in 2.94s

pytest -q
  → 1033 passed, 1 warning in 47.29s

mypy financial_mcp/datasets/repository.py financial_mcp/datasets/manager.py financial_mcp/ingest.py
  → Success: no issues found in 3 source files
```

No linter (`ruff`/`flake8`/`pyflakes`) is installed in `.venv`; static
checking was done with `mypy` only.

---

## 5. Files changed

```
 financial_mcp/datasets/manager.py    | 194 ++++++++++++++++++++++++++--------
 financial_mcp/datasets/repository.py | 158 +++++++++++++++++++++++++++++++-
 financial_mcp/ingest.py              | 120 +++++++++++++++++++++++---
 tests/test_phase631_recovery_gap_closure.py (new, 1012 lines)
 docs/PHASE_6_3_1_RECOVERY_GAP_CLOSURE_REPORT.md (new)
 CHANGELOG_FIXES.md                   (Fix #54)
```

---

## 6. Residual notes

- Recovery still never deletes any physical index (Phase 6.3 C.9) and never
  drives a state change from an unresolvable alias lookup.
- `ACTIVE + in_progress` with the alias on a third, unknown index is left
  `ambiguous` for the operator; the reconcile tool's `force_fail_ids`
  remains the supervised override.
- No merge to `main`; the branch is pushed as-is.
