# Phase 6.3.9 — CI Test Fixture Isolation & Reproducibility

## Root cause

The schema, reference-dataset, and BC-only registration tests opened CSVs under
the ignored local `data/` directory. A clean GitHub Actions checkout contains
none of those files, so tests failed before profiling or auto-mapping could
reach the behavior they were intended to verify. The reported empty-mapping
failure was a cascade: profiling the missing file failed before `auto_map()`
was reached, not an independently demonstrated production regression.

## CSV dependency inventory

All content-dependent reference CSV tests now use the small tracked files in
`tests/fixtures/`. The required characteristics and dependent assertions are:

| Test(s) / test family | CSV | Required synthetic characteristics | Assertions that depend on them |
|---|---|---|---|
| `test_schema.py::TestProfileFile`, `TestAutoMap`, `TestConvertCsv`, `TestCapabilityProfile` | `daily_household.csv` | Semicolon delimiter; `Date`, `Mode`, `Category`, `Subcategory`, `Note`, `Amount`, and `Income/Expense` aliases; ISO dates; nine valid rows and one `#VALUE!` amount; no signed amount or source ID. | Delimiter/header detection; auto-map aliases; invalid-row skipping; generated IDs; partial capability coverage for missing `signed_amount`. |
| Same schema test families | `finance_b.csv` | CSV delimiter; `Date`, `Title`, `Amount`, `Type`, `Category`, and `Account`; ISO dates; decimal amounts `15907.28` and `100.50`; no source ID. | Alias/profile mapping; two converted rows; subunit precision; stable generated IDs; partial capability profile. |
| Same schema test families | `financ_c.csv` | Full canonical headers including `ID`, `Signed Amount`, `Destination Account`, `Detail Transaction`, `Pay Cycle`, and `Parent`; ISO dates; `TX-` source IDs; signed income/expense values. | Full mapping and source-ID strategy; conversion; field/capability and prompt coverage. |
| `test_reference_datasets.py::test_dataset_a_schemas_auto_map`, `test_dataset_b_schemas_auto_map`, `test_dataset_c_schemas_auto_map`, `test_convert_csv_doc_counts`, `test_id_strategy`, `test_no_duplicate_generated_ids`, `test_capability_profile_computed`, and reference capability/prompt tests | All three above | Dataset-specific columns, row totals (10/2/2), converted totals (9/2/2), distinct source-ID availability, and signed amount availability. | Mapping, row counts, unique IDs, source/generated ID strategy, capabilities, field partitions, and prompt status. |
| `test_reference_datasets.py::test_ingest_result_conversion_stats_structure`, `test_ingest_result_conversion_stats_no_skips`, `test_subunit_decimal_precision_preserved`, and profile persistence tests | Daily, B, and C as named by each test | The invalid amount and exact decimal/source-ID cases above. | Ingest conversion statistics and skip detail; Decimal preservation; capability profile persistence through SQLite. |
| `test_register_bc_only.py::TestEmptyMapping::test_ingest_dataset_csv_empty_mapping_auto_maps`, `test_valid_explicit_mapping_is_not_overridden`, and `TestFailureLifecycle` cases receiving `reference_csv_paths` | B; C for the cross-dataset case | B's six aliases and convertible synthetic row; C's capability aliases. Some lifecycle cases patch schema functions, but their file argument is still a tracked fixture path. | Empty mapping reaches real auto-mapping before a deliberate unknown-dataset error; explicit mapping bypasses auto-map; registration/lifecycle failure isolation. |
| `test_phase638_registration_lifecycle.py::test_registration_success_uses_one_real_csv_lifecycle`, `test_registration_failure_is_recorded_once_by_csv_lifecycle`, and `test_empty_mapping_auto_maps_and_ingests_with_resolved_mapping` | `tmp_path/synthetic.csv` created by the test | One deterministic transaction with the six B-style headers. | Real registration-to-`ingest_dataset_csv()` flow; one lifecycle/history record; actual FakeES document fields; mapping/capability persistence; failure recording; empty-map auto-mapping and conversion. |

The audit also searched test sources for `data/`, CSV paths, and file-reading
calls. Other `.csv` occurrences are temporary files created under `tmp_path`,
synthetic files written inside tests, or source-filename metadata used without
opening a local reference CSV. `test_register_reference_datasets.py` uses
specification filenames but replaces the profile/conversion boundary with
fakes; its behavior does not depend on local CSV contents. The private files
`Daily Household Transactions.csv`, `Data_Finance_6_Bulan.csv`, and
`Financ - Transactions.csv` are not committed.

## Fixture strategy and changes

- Added `tests/conftest.py::reference_csv_paths`, returning the explicit paths
  to the tracked synthetic fixtures.
- Added the three compact CSVs listed above; no production or personal data is
  included.
- Redirected schema and reference-dataset tests to `tests/fixtures/` and
  updated row/conversion expectations to match deterministic samples.
- Removed reference-file existence skips so a missing tracked fixture fails
  visibly rather than silently reducing test coverage.
- Updated BC-only tests that need a file path to use the explicit fixture
  fixture.
- Added an integration regression that exercises the actual CSV pipeline with
  an empty mapping and asserts auto-mapping occurs, the dataset becomes active,
  and FakeES receives fields produced by the resolved mapping.
- No production ingestion code or Phase 6.3.8 lifecycle behavior changed.

## Verification

Executed locally on the current Windows worktree:

| Command | Result |
|---|---|
| `uv run python -m pytest -q tests/test_reference_datasets.py tests/test_schema.py tests/test_register_bc_only.py tests/test_phase638_registration_lifecycle.py` | **141 passed**, 1 existing AnyIO deprecation warning (exit 0). |
| `uv run python -m pytest tests/ -q` | **1071 passed**, 1 existing AnyIO deprecation warning (exit 0). |
| `uv run python -m mypy financial_mcp/` | Success: no issues found in 25 source files (exit 0). |
| `git diff --check` | Clean (exit 0). |
| GitHub Actions [run 51899662818](https://github.com/agik20/financial-mcp/actions/runs/51899662818), commit `3ec5d0cfe33375de2f4ca40f73aad24a533a3249` | Workflow **CI: success**. `secret-scan`: success. `test (3.14)`: success; **1071 passed**, mypy clean in 25 source files. Both jobs checked out the repository and ran without provisioning local `data/` files. |

No POSIX portability workflow is configured in `.github/workflows/`; no
POSIX-specific check was run. The local results above and the GitHub Actions
run are reported separately. The successful clean-checkout run confirms the
suite no longer relies on the ignored local `data/` directory. GitHub Actions
reported a non-failing Node.js 20 deprecation notice for workflow actions;
this did not affect either job conclusion.

## Limitations and remaining risks

- The synthetic samples cover the documented schema, conversion, capability,
  invalid-row, and subunit cases, but do not reproduce all statistical
  distributions or data anomalies of private production datasets.
- Any future test that requires a new source-data property must encode that
  property in a tracked synthetic fixture or generate it in a temporary
  directory; it must not depend on a developer's ignored `data/` directory.
- The GitHub Actions CI currently has one Python matrix entry (3.14); other
  Python versions were not tested by that workflow.
