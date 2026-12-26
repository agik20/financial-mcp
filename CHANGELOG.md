# Changelog

Product-facing milestones, organized by project phase rather than release date.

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
