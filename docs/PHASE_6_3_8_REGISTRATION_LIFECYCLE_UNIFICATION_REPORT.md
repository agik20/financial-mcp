# Phase 6.3.8 — Registration Ingestion Lifecycle Unification

- **Repository:** `agik20/financial-mcp`
- **Branch:** `phase-6.3-ingestion-lifecycle-hardening`
- **Starting HEAD:** `85abaeb2116787cc612c76913ca3ac790602bc09`
- **Implementation commit:** `7b9dd485eedd8b296b3410e33fd2d2e1deb0da9d`

## Root cause

Both registration functions opened an ingestion history record and moved the
dataset to `INGESTING` before calling `ingest_dataset_csv()`. The CSV pipeline
then attempted its own guarded lifecycle start. The guard correctly rejected
that second start, so Elasticsearch ingestion could not proceed. The wrappers
also tried to finalize attempts that they did not own.

## Lifecycle ownership

**Before:** `_ingest_one()` and `ingest_one()` called `begin_ingestion()`,
called `ingest_dataset_csv()` (which calls the mapping-aware transactional
start), and then called `complete_ingestion()` on success or failure.

**After:** both registration functions prepare their persisted mapping and
configuration, then invoke `ingest_dataset_csv()` exactly once. That pipeline
owns the guarded start, sole history record, conversion, Elasticsearch work,
capability recomputation, failure handling, and conditional activation.
Registration reports success only when Elasticsearch succeeded and
`metadata_consistency == "consistent"`; a capability or metadata-incomplete
result is reported as a failed registration without attempting to activate it.

The registration wrappers continue to pass the source-file SHA-256. An
optional `file_hash` is now threaded through `ingest_dataset_csv()`, the
manager, and the atomic repository start so the single history record retains
that metadata.

## Files changed

- `financial_mcp/datasets/manager.py`
- `financial_mcp/datasets/repository.py`
- `financial_mcp/ingest.py`
- `register_reference_datasets.py`
- `scripts/register_bc_only.py`
- `tests/test_register_bc_only.py`
- `tests/test_phase638_registration_lifecycle.py` (new)
- `CHANGELOG_FIXES.md`
- `docs/PHASE_6_3_8_REGISTRATION_LIFECYCLE_UNIFICATION_REPORT.md` (this report)

## Integration coverage

`tests/test_phase638_registration_lifecycle.py` invokes the real
`register_reference_datasets._ingest_one()` and
`scripts.register_bc_only.ingest_one()` functions. It does not stub those
functions or `ingest_dataset_csv()`; the test wraps the real pipeline only to
observe its result. Network-facing work is confined to a FakeESClient, with
capability recomputation using the real `DatasetManager.recompute_capabilities()`.

For both entry points, the success case verifies:

- one call into the CSV pipeline, one transactional lifecycle start, and one
  completed history record;
- the result is successful and metadata-consistent;
- the dataset is `ACTIVE`, the ES alias points at its persisted active index,
  and the source hash and authoritative mapping are persisted;
- actual documents passed through FakeES have the expected converted fields;
- the persisted capability profile has the expected canonical fields and
  computed transaction-month coverage.

For both entry points, an injected bulk failure verifies that the error is
reported, one failed history record is persisted, there is no active alias or
index, and no open/duplicate attempt remains. Existing registration tests
continue to cover dry-run and metadata-only behavior. The BC-only tests that
previously expected a stubbed pipeline exception to be finalized by the
wrapper now assert that pre-start exceptions propagate without manufacturing
an outer attempt.

## Verification results

All commands below ran locally; exit code was `0` for each:

| Check | Command/result |
|---|---|
| Dependency setup | `uv sync --locked --group dev` — completed |
| Focused registration suite | `uv run python -m pytest -q tests/test_phase638_registration_lifecycle.py tests/test_register_reference_datasets.py tests/test_register_bc_only.py` — **32 passed**, 1 existing pytest/AnyIO deprecation warning |
| Phase 6.3 + registration/isolation regressions | `uv run python -m pytest -q tests/test_phase631_recovery_gap_closure.py tests/test_phase632_mapping_consistency.py tests/test_phase633_mapping_ownership.py tests/test_phase635_recovery_aware_capabilities.py tests/test_phase636_completed_record_metadata_recovery.py tests/test_phase637_lifecycle_concurrency.py tests/test_phase638_registration_lifecycle.py tests/test_register_reference_datasets.py tests/test_register_bc_only.py tests/test_dataset_isolation.py` — **103 passed**, 1 existing deprecation warning |
| Full pytest suite | `uv run python -m pytest tests/ -q` — **1070 passed**, 1 existing pytest/AnyIO deprecation warning |
| Full configured mypy scope | `uv run python -m mypy financial_mcp/` — **Success: no issues found in 25 source files** |
| POSIX Docker checks | `python:3.14-slim`; stdio, Phase 6.3.7 concurrency, and Phase 6.3.8 registration tests — **14 passed** |
| Whitespace check | `git diff --check` — clean |
| Lint | Not run; no lint tool is configured in `pyproject.toml` |

No GitHub Actions workflow ran for this change. The repository workflow is
configured for pushes to `main` and pull requests; this branch was not merged
and no pull request was used for validation.

## Concurrency guarantee and limitations

The wrappers no longer create a competing lifecycle claim or complete an
attempt independently. The actual CSV lifecycle start remains guarded and
transactional in SQLite, and the mapping-aware ingestion path continues to
hold its established mapping/capability lifecycle protections. A concurrent
ingestion remains rejected by the existing guard; no bypass was added.

SQLite and Elasticsearch are not atomic together. If Elasticsearch changes
the alias and a later metadata/capability step fails or the process crashes,
the existing durable recovery/reconciliation flow remains responsible for
resolving that saga. Registration returns failure for incomplete metadata and
does not perform a second activation or history update. Errors raised before
the CSV pipeline creates its guarded attempt are propagated without
manufacturing an ingestion-history row.

The implementation is pushed to the existing branch and is not merged. No
independent review is represented by these local test results.
