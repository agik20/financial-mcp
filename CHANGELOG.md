# Changelog

Product-facing milestones, organized by project phase rather than release date.

## Unreleased (local candidate; not yet released)

### User-visible changes

- Added explicit `id_ID` and `en_US` monetary locale parsing for CSV ingestion while preserving legacy parsing when no locale is selected.
- Preserved monetary values as `Decimal` through conversion and Elasticsearch bulk serialization. Whole-unit datasets retain `HALF_UP` rounding; subunit values are accepted only at the precision supported by the Elasticsearch mapping.
- Isolated malformed persisted `column_mapping`, `value_type_hints`, locale, and capability-profile metadata during listing and exposed sanitized, field-specific diagnostics instead of returning corrupted records as healthy datasets.
- Clarified transaction query behavior: date ranges include both endpoints, category and account filters are exact case-insensitive matches, and raw transaction results support bounded offset pagination.

### Compatibility changes

- Subunit monetary values with more than two fractional digits are rejected rather than being silently rounded by the Elasticsearch `scaled_float` mapping.
- Dataset locale is persisted and applies to future ingestion only. Existing indexed data is not rewritten when locale or subunit settings change.
- The default SQLite registry location is now per-user application data. Existing explicit `FINANCIAL_MCP_DB_PATH` configurations remain supported, and repository-root legacy registries require an explicit migration or path selection.

### Operational changes

- Added a verified, copy-based legacy SQLite registry migration utility. It refuses to overwrite an existing target and leaves the source registry untouched.
- Added read-only recovery inspection, WAL-mode refusal, and explicit apply/force-fail gates with alias-state safeguards; inspection does not automatically proceed to mutation.
- Configured CI unit tests and clean-install smoke checks for Python 3.11, 3.12, 3.13, and 3.14.
- Recorded hosted validation for candidate commit `b14a06a729ddd51d5cb38b04f1d3682b71dd905b`: [Actions run #52670889956](https://github.com/agik20/financial-mcp/actions/runs/52670889956) passed both Python matrices, mypy, dependency-drift checks, disposable Elasticsearch 8.17.0 integration tests, and Gitleaks. This is CI evidence only, not a production deployment or production-data safety assessment; the candidate remains unreleased and unmerged.

## Phase 7 - Local operations dashboard

- Added an optional web dashboard, loopback-bound by default, for dataset status, CSV uploads, ingestion history, Elasticsearch index observations, and local service health.
- Routed dashboard uploads through the existing dataset ingestion lifecycle and added process heartbeat observations for the separate MCP stdio server.
- Kept SQLite and Elasticsearch as separate systems; the dashboard does not introduce a cross-system atomic transaction.
- Hardened local uploads with pre-parser request limits, early capacity reservations, private temporary storage, cleanup, loopback enforcement, and same-origin checks.
- Restored Indonesian interface text, CSV drag-and-drop, and live Elasticsearch index search and sorting.
- Made the dashboard report metadata-inconsistent outcomes for manual investigation rather than presenting them as successful ingestion.
- Made MCP runtime heartbeats fail-open so heartbeat I/O errors never block MCP startup or shutdown.
- Raised the minimum `python-multipart` to 0.0.37 (and `requires-python` to 3.11) to clear known multipart DoS advisories.
- Classified ambiguous ingestion outcomes (open durable attempt or recovery-required alias switch) as `needs_investigation` without automatic recovery.
- Reduced peak upload memory by spooling multipart file parts to disk beyond 1 MiB.

## Phase 6.3 - Ingestion lifecycle hardening

- Added dataset-scoped CSV ingestion with durable attempt history, staged Elasticsearch indexing, and dataset-alias switching.
- Kept SQLite dataset metadata, mappings, and capability profiles aligned through guarded lifecycle transitions and recovery-aware completion.
- Unified registration scripts with the CSV pipeline so each ingestion attempt has one lifecycle owner.
- Improved concurrency handling for ingestion, mapping ownership, metadata updates, and dataset deletion.
- Isolated tests from local reference CSVs so CI can run with deterministic synthetic inputs.

## Phase 6.1-6.2 - Dataset-aware MCP workflows

- Added dataset registration and management tools alongside transaction and analytics tools.
- Scoped financial queries and prompts to an explicit registered dataset.
- Added per-dataset capability profiles, partial-support warnings, and month-coverage awareness for monthly reports.

## Earlier project milestones

- Introduced MCP tools for transaction retrieval, filtering, category spending, and financial summaries over Elasticsearch.
- Added CSV profiling, source-column mapping, transaction conversion, and validation for common financial data exports.
