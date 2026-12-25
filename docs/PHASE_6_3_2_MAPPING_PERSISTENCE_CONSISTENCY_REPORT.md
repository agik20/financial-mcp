# Phase 6.3.2 — Mapping Persistence Consistency Closure Report

**Date:** 2026-12-25
**Branch:** `phase-6.3-ingestion-lifecycle-hardening` (no merge)
**Base commit:** `1aaafab` (Phase 6.3.1 — recovery gap closure)
**Scope:** Close the remaining P1 consistency gap between mapping persistence
and post-ingestion capability recomputation.

---

## 1. Root cause

`_persist_resolved_mapping()` (`financial_mcp/ingest.py`) is best-effort: it
catches every exception and returns `"failed: <reason>"` (or `"not_found"`
when the mapping dict is empty). `ingest_dataset_csv` called it before
`run_ingest`, but only attached the outcome to the result **after**
`run_ingest` returned. `run_ingest` therefore never saw it, and the
capability recomputation gate at the confirmed-success path was blind to it:

- **empty stored mapping + persist failure** → `recompute_capabilities`
  raised `ValueError("no stored column_mapping …")`, reported as a
  capability failure that never mentioned persistence;
- **stale stored mapping + persist failure** → `recompute_capabilities`
  silently read the *old* mapping and returned `"ok"`, so the profile
  described the previous schema while ES served the new documents.

Neither case was distinguishable in `IngestResult`: there was no field
expressing overall metadata consistency.

## 2. Chosen consistency semantics

`IngestResult.metadata_consistency` (new, additive, default `None`):

| Value | Meaning |
|-------|---------|
| `"consistent"` | ES ingestion succeeded, dataset metadata was written (`metadata_persistence == "ok"`), and capability recomputation ran successfully (`capability_recomputation == "ok"`). |
| `"inconsistent"` | ES ingestion succeeded, but mapping persistence failed (recomputation skipped) **or** the metadata/capability write failed. |
| `None` | The confirmed-success path was not reached (preflight/switch failure, rejected start) or no `dataset_id` was supplied (legacy path). |

Existing fields keep their meaning and remain independently readable:

- `success`, `indexed_docs`, `previous_active`, `stages` — Elasticsearch outcome;
- `mapping_persistence` — authoritative mapping-write outcome:
  `"persisted"` (auto mapping written), `"preserved_manual"` (existing manual
  mapping untouched), `"not_found"` (dataset missing / empty mapping dict),
  `"failed: <reason>"`;
- `metadata_persistence` — dataset metadata write outcome;
- `capability_recomputation` — `"ok"`, `"failed: <reason>"`, or
  `"skipped: <reason>"`.

No field changed type or meaning; the only contract addition is the new
optional field plus the optional keyword-only `run_ingest(...,
mapping_persistence=None)` argument.

## 3. Behaviour

### 3.1 Persistence succeeds (`"persisted"` / `"preserved_manual"`)

Recomputation runs exactly as before, against the freshly stored mapping
(or the preserved manual mapping). On success:
`metadata_consistency == "consistent"`.

### 3.2 Persistence fails (`"failed: …"` or `"not_found"`)

In `run_ingest`, on the confirmed-success path and **before** the
recomputation call:

```python
result.capability_recomputation = "skipped: mapping persistence failed (<policy>)"
```

- The recomputation is **not executed** — the stale or empty mapping is
  never treated as current;
- `result.metadata_consistency = "inconsistent"`;
- `result.success`, `result.indexed_docs`, the alias switch and the
  `completed` ingestion record are preserved unchanged — the ES ingestion
  is neither rolled back nor misreported;
- `mapping_persistence` carries the exact failure reason
  (`"failed: <exception>"`).

### 3.3 Manual mapping

`repo.persist_resolved_mapping` (`fill_if_empty`) leaves a non-empty
mapping untouched and returns `"preserved_manual"`. Recomputation then runs
against that preserved mapping and the result reports
`mapping_persistence == "preserved_manual"`,
`metadata_consistency == "consistent"`.

### 3.4 Retry

A second `ingest_dataset_csv` re-attempts the persist. If it succeeds the
recomputation runs and consistency flips to `"consistent"`; the earlier
attempt is already recorded with `mapping_persistence="failed: …"` and
`metadata_consistency="inconsistent"`, so no false-success state exists for
it.

## 4. Changes

| File | Change |
|------|--------|
| `financial_mcp/ingest.py` | `IngestResult.metadata_consistency`; `run_ingest(..., mapping_persistence=None)`; recomputation gate + consistency computation on the confirmed path; `ingest_dataset_csv` passes the policy into `run_ingest`. |
| `tests/test_phase632_mapping_consistency.py` (new) | 5 fault-injection tests over real temp SQLite + the Phase 6.3.1 `FakeESClient` harness, using the real `recompute_capabilities` (profile is persisted and asserted). |
| `docs/PHASE_6_3_2_MAPPING_PERSISTENCE_CONSISTENCY_REPORT.md` (new) | This report. |
| `CHANGELOG_FIXES.md` | Fix #55. |

## 5. Test evidence

New tests (`tests/test_phase632_mapping_consistency.py`):

1. `test_persist_succeeds_consistent` — auto mapping persisted, hints
   filled, capability profile written, recomputation called once,
   `metadata_consistency == "consistent"`, history `completed`.
2. `test_persist_failure_gates_recomputation` — `persist_resolved_mapping`
   raises: `success is True`, `indexed_docs == 2`, dataset `active` with
   `document_count == 2`, history `completed`; `mapping_persistence`
   starts with `failed:` and carries the exception; recomputation not
   called; `capability_recomputation` starts with `skipped:`;
   `metadata_consistency == "inconsistent"`; stored mapping empty and
   capability profile not written.
3. `test_stale_mapping_not_used_on_persist_failure` — pre-existing old
   mapping + persist failure: recomputation not called, result inconsistent,
   stored mapping untouched (stale).
4. `test_manual_mapping_used_for_recompute` — manual mapping preserved
   (`auto` still False), recomputation ran once, `mapping_persistence ==
   "preserved_manual"`, consistent.
5. `test_failure_then_retry_recovers` — first attempt inconsistent with no
   profile written; retry persists, recomputes, consistent, profile written,
   mapping correct, two `completed` history rows.

Results:

- `pytest tests/test_phase632_mapping_consistency.py -q` → **5 passed**
- `pytest tests/test_phase631_recovery_gap_closure.py -q` → **26 passed**
- `pytest -q` → **1038 passed**, 1 warning (anyio deprecation)
- `mypy financial_mcp/ingest.py financial_mcp/datasets/manager.py financial_mcp/datasets/repository.py`
  → **Success: no issues found in 3 source files**
- ruff: **not installed** in `.venv` (and not on PATH); no configured lint
  tool in `pyproject.toml` — lint was not run.

## 6. Known limitations

- **`fill_if_empty` cannot tell a stale auto mapping from a manual one.**
  After a failed persist over an older *auto* mapping, a retry returns
  `"preserved_manual"` (the old mapping is non-empty) rather than replacing
  it. The stored mapping carries `"auto": bool`; relaxing the guard to
  "overwrite auto with auto" is a possible follow-up, out of scope for
  Phase 6.3.2.
- **No automatic retry of the mapping write.** Recovery is an operator
  retry of `ingest_dataset_csv`; the inconsistent result is explicit but
  not self-healing.
- **JSON/CLI path without `mapping_persistence`** (`run_ingest` called
  directly) has no mapping write to gate on; recomputation runs as before
  and `metadata_consistency` reflects only `metadata_persistence` and
  `capability_recomputation`.
