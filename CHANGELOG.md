# Changelog

Product-facing milestones, organized by project phase rather than release date.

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
