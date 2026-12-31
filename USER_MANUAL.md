# Financial MCP User Manual

This manual covers local setup, the optional operations dashboard, dataset registration, CSV ingestion, and use of the Financial MCP tools and prompts. The MCP server communicates with an MCP client over stdio and does not host an LLM. The dashboard is a separate local HTTP process.

## 1. Prerequisites and installation

Install:

- Python 3.11 or newer
- [`uv`](https://docs.astral.sh/uv/)
- Docker Desktop with Docker Compose, for the included local Elasticsearch service
- Claude Desktop or another MCP client that supports stdio MCP servers

In PowerShell, clone and prepare the project:

```powershell
git clone https://github.com/agik20/financial-mcp.git
Set-Location financial-mcp
uv sync --locked
Copy-Item .env.example .env
```

The SQLite registry defaults to a per-user application data directory:
`%LOCALAPPDATA%\FinancialMCP\datasets.sqlite3` on Windows (or
`~\AppData\Local\FinancialMCP\datasets.sqlite3` if `LOCALAPPDATA` is unset),
`~/Library/Application Support/financial-mcp/datasets.sqlite3` on macOS,
and `$XDG_DATA_HOME/financial-mcp/datasets.sqlite3` (or
`~/.local/share/financial-mcp/datasets.sqlite3`) on other POSIX systems.
The path precedence is: an explicit `db_path` constructor argument, then
`FINANCIAL_MCP_DB_PATH`, then the platform default. Relative
`FINANCIAL_MCP_DB_PATH` values resolve against the current working directory.
For example, in PowerShell:

```powershell
$env:FINANCIAL_MCP_DB_PATH = "D:\FinancialData\datasets.sqlite3"
```

The database and missing parent directories are created when the application
first initializes the registry for writing; path resolution alone does not
create them.

When using the platform default, if a repository-root legacy
`datasets.sqlite3` exists but the per-user default does not, startup refuses
to silently create a new empty registry. Use the migration utility or
explicitly point `FINANCIAL_MCP_DB_PATH` at the legacy database. If both the
legacy file and the platform-default database exist, the platform-default
database is used; the files are not merged and the legacy file is not
overwritten. An explicitly configured path is used as selected and is not
automatically merged with another registry.

Before migration, stop application processes that may write to the registry
and make an independent, verified backup using a SQLite backup method
appropriate to the source schema. The included `copy_registry_snapshot.py`
utility in section 2.1 accepts only the current schema version; it is not a
backup procedure for older schemas. First inspect the discovered source and
target:

```powershell
uv run python scripts/migrate_legacy_db.py --discover
```

If the paths are correct and the target does not already exist, copy and
verify the legacy registry:

```powershell
uv run python scripts/migrate_legacy_db.py --migrate
```

The utility copies with SQLite's backup API to a temporary file, verifies
integrity, schema version, and registry table contents, then publishes the
copy at the target. It leaves the source untouched. If the target already
exists, migration refuses to overwrite it; it does not merge registries.
On a reported migration failure, retain both source and backup, inspect the
reported paths and error, and do not point the application at an unverified
partial copy. Keep the registry private and backed up with the care
appropriate for financial metadata.

## 2. Configure Elasticsearch

For local development, start the included single-node Elasticsearch service:

```powershell
docker compose up -d
Invoke-RestMethod -Uri http://localhost:9200/_cluster/health
```

The development service uses Elasticsearch 8.17.0, disables authentication, and binds to `127.0.0.1:9200`. It is not suitable for a publicly or LAN-exposed deployment.

The project-root `.env` file supports:

```dotenv
ES_HOST=http://localhost:9200
ES_API_KEY=
```

`ES_API_KEY` is optional for an unauthenticated local instance. For a secured Elasticsearch deployment, set its URL and API key as appropriate. Shell environment variables override values in `.env`. Do not commit credentials.

## 2.1 Backup and restore

Create a consistent SQLite snapshot with SQLite's online backup API. The
destination must not already exist; the script verifies integrity and schema
version before publishing the copy:

```powershell
uv run python scripts/copy_registry_snapshot.py `
  "$env:LOCALAPPDATA\FinancialMCP\datasets.sqlite3" `
  "D:\financial-mcp-backups\datasets-2026-12-28.sqlite3"
```

Restore by copying a verified snapshot to a new path, then configure
`FINANCIAL_MCP_DB_PATH` to that restored file before starting the application.
The script never replaces an existing database. Keep the original snapshot
and current registry until the restored service has been checked.

Elasticsearch transaction data requires an Elasticsearch snapshot repository
configured for the deployment. Use that cluster's snapshot and restore APIs or
Snapshot Lifecycle Management, and verify repository access and snapshot
completion before relying on it. The included unauthenticated Docker Compose
cluster is for local development; its named volume is persistence, not a
verified backup. SQLite and Elasticsearch snapshots are separate operations
and do not form one atomic cross-system backup.

## 2.2 Stuck ingestion recovery

Inspection is read-only, opens the existing registry in SQLite read-only mode,
and does not chain into apply. It will not create a missing registry, migrate
the schema, or fall back to a writable connection. The registry must have the
schema version supported by this application. Inspection also refuses a
database whose SQLite header indicates WAL journal mode, before opening it
through SQLite: opening a WAL database may create or alter `-wal`/`-shm`
sidecars, which inspection must avoid.

Inspection requires a quiescent rollback-journal registry. Stop the MCP
server, dashboard, and any other process that may write to the registry. If
the registry requires maintenance, first create and verify a separate backup
with a SQLite backup method suitable for its schema; do not delete, checkpoint,
or manually change journal sidecars as an inspection workaround. The included
`copy_registry_snapshot.py` backup command in section 2.1 requires the current
schema version. Point inspection at an existing, verified rollback-journal
copy when appropriate:

```powershell
uv run python scripts/reconcile_ingestions.py
uv run python scripts/reconcile_ingestions.py --dataset-id ds_a1b2c3d4
```

For example, set the path for the current PowerShell session before running
inspection:

```powershell
$env:FINANCIAL_MCP_DB_PATH = "D:\FinancialData\verified-registry.sqlite3"
uv run python scripts/reconcile_ingestions.py
```

Header validation and the later SQLite read-only open are separate operations.
They do not coordinate with external processes; a concurrent writer or
filesystem change between those operations is a TOCTOU limitation. Stop
writers and avoid concurrent external changes. Read-only mode is not a
guarantee against arbitrary concurrent filesystem activity.

Apply the automated decision tree only after reviewing inspection output:

```powershell
uv run python scripts/reconcile_ingestions.py --apply --dataset-id ds_a1b2c3d4
```

The force-fail path requires the exact dataset ID, a reason, and explicit
acknowledgment when Elasticsearch positively reports that the alias is absent:

```powershell
uv run python scripts/reconcile_ingestions.py --force-fail `
  --dataset-id ds_a1b2c3d4 --confirm-dataset-id ds_a1b2c3d4 `
  --reason "verified first-ingestion failure" --acknowledge-absent
```

Apply and force-fail are explicit mutation modes. Apply takes the
host-local alias transition lock, requires a resolved alias, and rechecks its
state before applying the automated recovery decision. It can recover when
the resolved alias points to the latest recorded staging index and the
registry state meets the reconciliation rules; ambiguous or unrelated targets
are reported without destructive recovery. Force-fail refuses a staging or
unrelated alias target and additionally requires exact dataset ID confirmation
and a non-empty reason; absent alias state requires `--acknowledge-absent`.
Both modes refuse uncertain/error alias state, invalid dataset state, and
corrupted dataset metadata. These safeguards do not coordinate other hosts or
external alias writers. Neither mode deletes Elasticsearch indexes.
SQLite and Elasticsearch do not provide a distributed transaction; stop
competing writers before supervised recovery.

## 3. Configure Claude Desktop on Windows

After installing dependencies, the project interpreter is normally at `.venv\Scripts\python.exe`. Open Claude Desktop's configuration file:

```powershell
notepad "$env:APPDATA\Claude\claude_desktop_config.json"
```

Add an MCP server entry, replacing the example project path with the absolute path on your computer:

```json
{
  "mcpServers": {
    "financial-mcp": {
      "command": "C:\\path\\to\\financial-mcp\\.venv\\Scripts\\python.exe",
      "args": ["-m", "financial_mcp.server"]
    }
  }
}
```

If Elasticsearch settings are not in the project-root `.env`, provide them in the entry's `env` object:

```json
"env": {
  "ES_HOST": "http://localhost:9200",
  "ES_API_KEY": "your-key"
}
```

Keep secrets out of shared configuration files. Save the JSON and fully restart Claude Desktop. The MCP server starts as a child process when the client connects; it does not open a browser page or listen on an HTTP port.

You can also start it directly from the project root:

```powershell
uv run python -m financial_mcp.server
```

This runs the stdio server in the current terminal. To use it in an MCP client, configure that client to launch the process rather than typing commands into its stdio stream.

### Optional local operations dashboard

In a separate PowerShell terminal, run:

```powershell
uv run financial-mcp-dashboard
```

Open `http://127.0.0.1:8765`. This launches a separate FastAPI/Uvicorn process; it does not replace the stdio MCP server. The dashboard uses the same SQLite registry and delegates CSV processing to the normal `ingest_dataset_csv()` pipeline. It shows dataset metadata, ingestion history, capability summaries, Elasticsearch index observations, dependency health, and MCP heartbeat observations. Heartbeats indicate process activity only and do not verify an active Claude Desktop session.

By default the dashboard binds to `127.0.0.1`. `FINANCIAL_MCP_DASHBOARD_HOST` accepts only loopback IP addresses or `localhost` when it resolves exclusively to loopback; non-loopback binds are refused because the dashboard has no authentication. `FINANCIAL_MCP_DASHBOARD_PORT` changes the local port. State-changing requests require a matching same-origin header.

CSV files are limited to 25 MiB by default. The raw multipart request is bounded to the file limit plus 1 MiB before multipart parsing, and at most two upload bodies are accepted concurrently. A total of eight queued or running ingestion admissions are allowed; capacity is reserved before the body is read. Set `FINANCIAL_MCP_MAX_UPLOAD_BYTES` to a positive byte count to change the per-file and corresponding request limit. Uploads use a private per-process temporary directory and generated filenames; identified orphan uploads are cleaned at startup. The dashboard does not send CSV contents to an LLM.

Dashboard job IDs and their live status exist only in memory. Durable ingestion attempts remain in SQLite. After a restart, an in-progress history record or dataset status of `ingesting` requires investigation; the dashboard does not automatically reconcile Elasticsearch aliases or lifecycle state. A heartbeat is a process observation, not an ingestion status.

## 4. Register a dataset

In the connected MCP client, call `create_dataset` with a name and the dataset's actual currency. For example:

```text
create_dataset(
  name="Personal transactions",
  description="Imported bank transactions",
  source_filename="transactions.csv",
  currency="USD",
  allow_subunit=true
)
```

The tool returns a generated ID such as `ds_a1b2c3d4e5f67890`. Use that exact ID for ingestion and all subsequent financial queries. The dataset starts in `created` state.

`currency` defaults to `IDR` when omitted. Choose it deliberately. Set `allow_subunit=true` when the currency data needs decimal/subunit precision. If you later change currency or subunit handling, use `update_dataset` and re-ingest; updating SQLite metadata does not retroactively change an existing Elasticsearch index.

`locale` (optional) selects the monetary separator convention for ingestion: `"id_ID"` (dot thousands, comma decimal) or `"en_US"` (comma thousands, dot decimal). Omitted/`null` preserves legacy parsing. The persisted value is authoritative for every future ingestion run and is never inferred from currency. An unsupported value is rejected. The dashboard API accepts and returns `locale`, but the dashboard frontend does not yet expose locale configuration; locale can be set through the MCP tools or the API. A dataset row whose persisted `locale` is corrupt is reported as a metadata error (isolated from healthy datasets in listings) and is never silently coerced to legacy parsing.

Malformed or unsupported persisted dataset metadata, including `locale`,
`column_mapping`, `value_type_hints`, and `capability_profile`, is reported as
field-specific corruption. A corrupt row is isolated from healthy dataset
listing results; its stored values are not substituted with defaults or
returned as a healthy dataset. API/MCP diagnostics identify the dataset and
field without returning the corrupt stored value.

Changing a dataset locale applies to future ingestion only; it does not rewrite
already indexed Elasticsearch documents. Historical separator ambiguity under
legacy parsing cannot be inferred retroactively from stored normalized values.
If source amounts may have been parsed with the wrong convention, preserve the
source CSV, choose the correct locale, and plan a controlled re-ingestion into
the dataset's staging workflow. Whole-unit amounts use Decimal `HALF_UP`
rounding. Monetary values are parsed and converted as `Decimal`; for
`allow_subunit` datasets the Elasticsearch mapping uses `scaled_float` with a
scaling factor of 100. Persisted monetary values support at most two
fractional digits. Values with more than two fractional digits are rejected
before indexing rather than silently rounded by the mapping. Decimal values
are serialized as exact numeric JSON tokens on the Elasticsearch bulk path;
this is not arbitrary-precision support end-to-end.

Use `list_datasets` to find IDs. Use `get_dataset_info` to inspect a dataset's status, active index/alias, mapping, and stored capability profile.

## 5. Ingest a CSV

The CSV command uses the dataset registry and the full CSV pipeline:

```powershell
uv run python -m financial_mcp.ingest `
  --csv `
  --dataset-id ds_a1b2c3d4e5f67890 `
  --data-path "C:\data\transactions.csv"
```

The pipeline profiles the CSV, attempts automatic column mapping, converts and validates rows, stages documents in a dataset-specific Elasticsearch index, verifies the staging data, switches the dataset alias, recomputes capabilities, and records the lifecycle outcome. It uses the currency and `allow_subunit` saved for the dataset.

The CSV command has no generic `--dry-run` option. Do not add `--currency`, `--allow-subunit`, or `--no-allow-subunit` unless the supplied value matches the dataset's stored configuration; mismatches are rejected. The legacy `--force-global-alias` flag is for compatibility and is not the supported path for new datasets.

The profile and automatic mapper recognize common transaction column names. Date, amount, and transaction type are required for ingestion; other fields may be absent and affect capability support. If the source headers are ambiguous or required fields are missing, the pipeline raises a mapping error before Elasticsearch indexing. There is no interactive MCP mapping editor. For an application-specific mapping, the Python API provides `profile_file`, `auto_map`, `resolve_ambiguities`, `ColumnMapping`, and `ingest_dataset_csv` under `financial_mcp.schema` and `financial_mcp.ingest`.

In the dashboard, an unresolved mapping is presented with automatic suggestions and source-to-canonical selectors. Review the assignments and submit the CSV again to continue. A persisted manual mapping is authoritative; the dashboard does not silently replace it.

After a successful run, check:

1. `get_dataset_info(dataset_id)` for `active` status, alias, index, document count, and capability profile.
2. `get_dataset_ingestion_history(dataset_id)` for the single attempt's status, document count, and any recorded error.
3. `get_dataset_capabilities(dataset_id)` for per-tool and per-prompt support.

The CLI exits unsuccessfully when ingestion fails. A failure before an alias switch is recorded and the previous active dataset is retained when one exists. If an alias-switch outcome is ambiguous, the attempt can remain in `ingesting` for safe recovery rather than claiming success.

## 6. Optional reference-dataset scripts

The repository includes scripts for its reference datasets, not for arbitrary CSV paths. Their source CSVs are not distributed or tracked. The scripts expect local files with these exact paths:

- `data/Daily Household Transactions.csv`
- `data/Data_Finance_6_Bulan.csv`
- `data/Financ - Transactions.csv`

With those files present, the root script can preview processing without writing SQLite, Elasticsearch, or ingestion history, or register/ingest them:

```powershell
uv run python register_reference_datasets.py --dry-run
uv run python register_reference_datasets.py
```

`--skip-ingest` registers or refreshes metadata without writing to Elasticsearch. `scripts/register_bc_only.py` handles only the B/C reference files and intentionally excludes the Daily Household Transactions dataset:

```powershell
uv run python scripts/register_bc_only.py --dry-run
```

`scripts/ingest_reference_datasets.py --dry-run` previews conversion for reference datasets already registered. These fixed-input scripts should not be used as a generic user-data importer.

## 7. Dataset lifecycle, mappings, and capabilities

The registry may show these lifecycle states:

| Status | Meaning |
| --- | --- |
| `created` | Dataset metadata exists; no completed ingestion is required yet. |
| `profiling` | Source structure is being analyzed. |
| `mapping_required` | A usable source-to-canonical mapping needs resolution. |
| `validated` | Dataset metadata and mapping are ready for ingestion. |
| `ingesting` | An ingestion attempt is in progress or needs recovery investigation. |
| `active` | The dataset has an active Elasticsearch alias and completed ingestion metadata. |
| `failed` | The initial ingestion failed; inspect history and retry after correcting the cause. |
| `deleting` / `deleted` | Deletion is being finalized / the dataset is no longer queryable. |

CSV ingestion stores its authoritative column mapping and source type hints in SQLite. Capability recomputation uses that persisted mapping and the ingested data. The profile reports available and missing canonical fields, supported/partial/unsupported tools and prompts, and transaction-month coverage when it has been computed.

Inspect capabilities with `get_dataset_capabilities`. `recompute_capabilities` is available for an already-ingested dataset with an active alias; normal CSV ingestion also recomputes capabilities as part of its lifecycle. A monthly report prompt can warn when known month coverage does not include the requested month. Unknown coverage is not the same as confirmed empty coverage.

The dataset tools do not provide a manual mapping-edit operation. If automatic mapping is ambiguous, resolve it through the Python mapping/ingestion API before indexing. Do not manually edit the SQLite mapping or mark a dataset active to bypass validation.

## 8. Available MCP tools

Use `list_datasets` to find a dataset ID before calling financial tools. Every financial query tool requires an explicit, valid, registered dataset ID; there is no implicit global-alias fallback.

### Transaction and analytics tools

| Tool | Purpose and main inputs |
| --- | --- |
| `get_all_transactions` | Returns a 50-row page for `dataset_id`. Omitting `offset` preserves the legacy response shape; passing `offset` (including `0` for the first page) adds `offset`, `has_more`, and `next_offset`. Offset is limited to 0-9950. |
| `query_transactions` | Raw records or date aggregation. Inputs include `dataset_id`, inclusive `start_date` / `end_date` (`YYYY-MM-DD`), `type` (`Expense`, `Income`, or `Transfer`), `category`, `source_account` (legacy `source_name` is also accepted), `aggregation` (`daily`, `weekly`, `monthly`), `limit` (1-10,000; default 50), and raw-record `offset` (bounded so offset plus limit is at most 10,000). |
| `get_spending_by_category` | Expense totals for up to 20 categories, ordered by total descending and category ascending for ties. Accepts date, category, and source-account filters; `type` defaults to `Expense`. |
| `get_financial_summary` | Income, expense, net cash flow, and expense-category totals for `dataset_id`. Transfers are excluded from consolidated cash-flow figures. |

### Dataset tools

| Tool | Purpose |
| --- | --- |
| `create_dataset` | Register a dataset and return its generated ID. |
| `list_datasets` | List datasets; deleted records are excluded by default. |
| `get_dataset_info` | Inspect dataset metadata and capability profile. |
| `get_dataset_capabilities` | Inspect per-tool and per-prompt support and missing fields. |
| `get_dataset_ingestion_history` | Inspect recent ingestion attempts. |
| `update_dataset` | Update name, description, currency, subunit handling, or monetary locale. |
| `recompute_capabilities` | Recompute capabilities from the active dataset and live Elasticsearch coverage. |
| `delete_dataset` | Mark a dataset deleted and purge registry history; it does not delete Elasticsearch indexes. |

For tools that accept a parameter object, `query_transactions` example:

```json
{
  "dataset_id": "ds_a1b2c3d4e5f67890",
  "start_date": "2025-01-01",
  "end_date": "2025-01-31",
  "type": "Expense",
  "aggregation": "weekly",
  "limit": 100
}
```

Dates are calendar dates without timezone conversion, inclusive at both ends,
and must use `YYYY-MM-DD`. Category and source-account matching is exact and
case-insensitive. A capability guard may reject an unsupported operation or
return a warning when support is partial.

## 9. Available MCP prompts

Prompts produce instructions for the LLM running in the MCP client; they are not independent model calls.

| Prompt | Inputs | Behavior |
| --- | --- | --- |
| `monthly_report` | Required `dataset_id`; optional `month` in `YYYY-MM` format. | Requests a report for the selected month or current month, scopes the suggested queries to that month, and warns when known coverage excludes it. |
| `spending_analysis` | Required `dataset_id`, `start_date`, and `end_date`. | Requests date-range transaction trends and a category breakdown. |
| `cashflow_check` | Required `dataset_id`. | Requests a cash-flow summary and monthly trend for that dataset. |

The prompts apply capability checks and include warnings for partial support. They require the same explicit dataset selection as financial query tools.

## 10. Troubleshooting

| Symptom | Checks |
| --- | --- |
| Elasticsearch connection error | Confirm `docker compose ps`, check `http://localhost:9200/_cluster/health`, and verify `ES_HOST`. |
| Authentication/authorization error | Verify the API key and Elasticsearch privileges. Do not disable security on a network-exposed service. |
| Dataset not found or invalid ID | Call `list_datasets` and copy the generated ID exactly; IDs use the `ds_` prefix and lowercase characters. |
| Dataset is not queryable | Check `get_dataset_info`; ingestion lifecycle states such as `ingesting`, `failed`, or `deleting` are not queryable. |
| Mapping error or zero usable rows | Check CSV headers and required date, amount, and transaction-type fields; inspect mapping issues and resolve ambiguous source columns before retrying. |
| Tool or prompt unsupported | Call `get_dataset_capabilities`; ingest valid source fields or review the missing-field reason. |
| Monthly prompt says no data | Check the requested month against the profile's transaction-month coverage; a warning is not a fabricated zero-valued report. |
| Ingestion remains `ingesting` | Inspect ingestion history and the dataset's Elasticsearch alias before acting. Do not manually change SQLite status or delete indexes. See recovery notes below. |

## 11. Recovery and operational limits

SQLite and Elasticsearch do not share a distributed transaction. Ingestion history and lifecycle states make outcomes inspectable and support recovery, but they cannot guarantee both systems commit atomically.

If an alias switch or a later metadata step has an ambiguous outcome:

1. Stop starting another ingestion for that dataset.
2. Inspect `get_dataset_info`, `get_dataset_ingestion_history`, and the dataset alias target in Elasticsearch.
3. Do not assume SQLite alone proves which physical index is serving data, and do not delete either candidate index while the alias outcome is unclear.
4. Run `python scripts/reconcile_ingestions.py --dataset-id <id>` for read-only predictions. After reviewing the result, apply only with `--apply --dataset-id <id>`. The supervised `--force-fail` path requires an exact ID confirmation and a meaningful reason; an absent alias additionally requires `--acknowledge-absent`. Unavailable or errored alias inspection always refuses mutation.

An unambiguous failure before an alias switch is recorded as failed; an existing active dataset is restored when possible. The previous physical index is retained for recovery. Old physical indexes are not automatically cleaned up. Deleting a dataset is a registry operation and does not remove its Elasticsearch indexes. Back up the SQLite registry and Elasticsearch data independently.

## 12. Security considerations

- Financial CSV files, generated indexes, `.env`, API keys, and SQLite databases are sensitive. Restrict local file and backup permissions.
- The included Elasticsearch container has no authentication. Keep its port bound to loopback and do not expose it to an untrusted network.
- The server passes tool results to the MCP client. The client may send selected context to its configured LLM provider; review that provider's data-use, retention, and privacy controls.
- Use TLS and least-privilege credentials for remote Elasticsearch deployments.
- Avoid placing financial data or credentials in shared prompts, logs, screenshots, or source control.

## 13. Tests and project files

The project declares Python support as `>=3.11`; this declaration is distinct
from the specific versions validated by CI. The workflow is configured for
Python 3.11, 3.12, 3.13, and 3.14. Hosted [Actions run #52750748602](https://github.com/agik20/financial-mcp/actions/runs/52750748602)
passed non-integration tests and clean-install/package smoke checks on all four
versions, plus mypy and dependency-drift checks on Python 3.14. Its separate
Elasticsearch integration job passed against the disposable Elasticsearch
8.17.0 service, and Gitleaks passed. This evidence applies to candidate commit
`bf78ac07e317a8638e7f7c89d5a25a744e0edda7`; it is hosted CI validation, not
proof of production deployment or production-data safety, and the candidate
has not been merged into `main`. Previously recorded local test evidence is
Python 3.12.3 and 3.14.

From the project root, run:

```powershell
uv sync --locked --group dev
uv run python -m pytest tests/ -m "not integration" -q
uv run python -m mypy financial_mcp/
uv run python scripts/check_dependency_drift.py
```

The command above runs the non-integration suite. Real Elasticsearch tests are
not part of that default command and fail closed without explicit opt-in and a
verified disposable cluster. To run them, use only a temporary Elasticsearch
8.17.0 service bound to loopback, with no persistent volume, no API key, and a
unique cluster name. Set `FINANCIAL_MCP_ES_INTEGRATION=1`,
`ES_HOST=http://127.0.0.1:9200`, an empty `ES_API_KEY`, and the matching
`FINANCIAL_MCP_ES_CLUSTER_NAME` and `FINANCIAL_MCP_ES_CLUSTER_UUID`. Verify
the live cluster name, UUID, and exact server version before running:

```powershell
uv run python -m pytest tests/test_dashboard_es_e2e.py -m integration -q
```

The fixture checks identity before index changes, uses per-test `tmp_path`
SQLite databases, and deletes only exact physical indices it recorded as
owned. Do not use a production or existing user Elasticsearch service. See
the [README testing instructions](README.md#testing-and-ci) for disposable
container startup and identity-verification commands. CI additionally runs
Python 3.11–3.14 unit and clean-install matrices, the separate integration
job, mypy, dependency-drift checks, and Gitleaks. No separate lint tool is
configured in the project.

See the [README](README.md) for the product overview, [CHANGELOG](CHANGELOG.md) for public milestones, and [LICENSE](LICENSE) for licensing terms.
