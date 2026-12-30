# Financial MCP

Financial MCP is a local Model Context Protocol (MCP) server that lets an MCP client query and analyze transaction data stored in Elasticsearch. It supports multiple registered datasets, with dataset-specific indexing and capability-aware tools and prompts.

The server does not run or host an LLM. The MCP client (for example, Claude Desktop) connects to the server, presents its tools and prompts to the configured model, and controls how model requests are processed.

## Key features

- Register and inspect datasets, ingestion history, and data capabilities.
- Manage datasets and submit CSV ingestion from an optional local operations dashboard.
- Convert CSV transactions into a canonical schema and ingest them through a staged Elasticsearch workflow.
- Query transactions and produce category, summary, and time-series analyses.
- Scope financial queries and prompts to an explicit dataset.
- Report when a dataset only partially supports an operation or lacks requested month coverage.
- Persist dataset metadata, mappings, capability profiles, and ingestion history in SQLite.

## Architecture overview

```text
MCP client and its configured LLM
              |
              v
     Financial MCP server
       +-- SQLite registry, mappings, capabilities, ingestion history
       +-- Elasticsearch transaction indexes and dataset aliases

Browser --> separate local FastAPI dashboard process
                  +-- same SQLite registry
                  +-- same CSV ingestion pipeline and Elasticsearch cluster
```

The MCP server uses stdio; the optional dashboard is a separate HTTP process and does not replace or change the MCP transport. Both use SQLite as the metadata and lifecycle registry and Elasticsearch for converted transaction documents. Each dataset uses a stable alias such as `financial-ds_a1b2c3d4-active` pointing at a physical index created for an ingestion. CSV ingestion stages and verifies data before switching that alias. The dashboard delegates CSV uploads to the same `ingest_dataset_csv()` pipeline.

SQLite and Elasticsearch are separate systems. The ingestion flow records lifecycle state and supports recovery, but it is not a distributed atomic transaction across the database and Elasticsearch.

## Dataset management and ingestion lifecycle

Create a dataset with the `create_dataset` MCP tool, then ingest a CSV using the dataset's ID. The CSV pipeline profiles the file, resolves or validates a column mapping, converts and validates documents, writes to a staging index, switches the dataset alias, and recomputes capabilities. The dataset's currency, subunit setting, and optional monetary parsing `locale` (`id_ID`/`en_US`; omitted = legacy) are persisted in its SQLite record. The dashboard API accepts and returns `locale`, but the dashboard frontend does not yet expose locale configuration; use MCP or the API to set it.

Dataset lifecycle states include `created`, `profiling`, `mapping_required`, `validated`, `ingesting`, `active`, `failed`, `deleting`, and `deleted`. An ingestion attempt has a corresponding history record. Queries are scoped to one registered dataset; financial tools and prompts do not silently fall back to the legacy global alias.

The mapping used for CSV conversion is persisted as dataset metadata and is also used to compute the dataset capability profile. The MCP tools expose capability inspection and recomputation; there is no interactive MCP mapping editor. For command examples and operational details, see the [User Manual](USER_MANUAL.md).

Transaction dates are canonical calendar dates (`YYYY-MM-DD`) without a
retained timezone. User-supplied date filters include both calendar-date
endpoints. Raw transaction queries use stable date and transaction ID ordering
and return `offset`, `has_more`, and `next_offset`. Category and account filters
are exact keyword matches that ignore case.

## Technology stack

- Python 3.11 or newer
- FastMCP / MCP Python SDK
- FastAPI and Uvicorn for the optional local dashboard
- Elasticsearch 8.x Python client and Elasticsearch 8.x server
- SQLite for dataset metadata and ingestion records
- Pydantic for data models and validation
- pandas for CSV conversion
- `uv` for Python environment and dependency management
- Docker Compose for the included local Elasticsearch setup

## Installation and prerequisites

Install Python 3.11 or newer, [`uv`](https://docs.astral.sh/uv/), and Docker with the Compose plugin. From a local checkout:

```powershell
git clone https://github.com/agik20/financial-mcp.git
Set-Location financial-mcp
uv sync --locked
Copy-Item .env.example .env
```

Edit `.env` if Elasticsearch is not available at the default `http://localhost:9200`. The application loads the project-root `.env`; environment variables already set in the shell take precedence.

## Elasticsearch setup

The included `docker-compose.yml` provides a single-node Elasticsearch 8.17.0 service for local development:

```powershell
docker compose up -d
Invoke-RestMethod -Uri http://localhost:9200/_cluster/health
```

The development container disables Elasticsearch authentication and binds port 9200 to loopback only. Do not expose this configuration to a network. For an authenticated Elasticsearch deployment, configure `ES_HOST` and, when applicable, `ES_API_KEY`. See the [User Manual](USER_MANUAL.md) for connection and troubleshooting guidance.

## Claude Desktop integration

Run the server as a stdio MCP process. For Claude Desktop on Windows, add the project interpreter and `-m financial_mcp.server` to the MCP server configuration. The [User Manual](USER_MANUAL.md) includes a Windows configuration example and restart steps.

The client and its configured model determine what conversation data is sent to an LLM provider. Review that provider's privacy and retention settings before using sensitive financial information.

## Available MCP tools and prompts

The server registers 12 tools and 3 prompts.

**Transaction and analytics tools**

- `get_all_transactions` - retrieve the most recent transactions.
- `query_transactions` - filter records by date, type, category, or account; optionally aggregate by day, week, or month.
- `get_spending_by_category` - summarize expenses by category, with optional filters.
- `get_financial_summary` - summarize income, expenses, and net cash flow; transfers are excluded from consolidated cash-flow totals.

**Dataset tools**

- `create_dataset`
- `list_datasets`
- `get_dataset_info`
- `get_dataset_capabilities`
- `get_dataset_ingestion_history`
- `update_dataset`
- `recompute_capabilities`
- `delete_dataset`

**Prompts**

- `monthly_report` - requests a month-scoped report and can warn when the selected month is not covered by known transaction data.
- `spending_analysis` - requests a date-range spending analysis.
- `cashflow_check` - requests a dataset-scoped cash-flow check.

Financial tools and prompts require an explicit dataset ID. Use `list_datasets` to discover IDs. Capability-aware guards can reject unsupported operations or include warnings for partial support.

## Security and data privacy

- Keep `.env`, SQLite database files, financial CSVs, and credentials out of source control.
- Use an authenticated, appropriately secured Elasticsearch service outside local development.
- The included Docker Compose service is unauthenticated; its loopback binding is a local-development safeguard, not production security.
- The server communicates with its MCP client over stdio. The MCP client and configured LLM provider determine how prompts and returned financial data are handled.

The optional local operations dashboard runs separately:

```powershell
uv run financial-mcp-dashboard
```

It binds to `127.0.0.1:8765` by default and refuses non-loopback bind addresses. It has no login, so keep it local and do not expose it to a LAN or the internet. State-changing requests require a matching same-origin header. Upload request bodies are bounded before multipart parsing; the default file limit is 25 MiB, with at most two bodies accepted at once. See the [User Manual](USER_MANUAL.md) for upload, mapping, and status details.
- Restrict access to the computer, project files, Elasticsearch service, and any backups containing financial information.

## Testing and CI

Run the local non-integration suite and static checks from the repository root:

```powershell
uv sync --locked --group dev
uv run python -m pytest tests/ -m "not integration" -q
uv run python -m mypy financial_mcp/
uv run python scripts/check_dependency_drift.py
```

The real Elasticsearch tests are marked `integration`. They fail closed unless
explicitly enabled and given a verified disposable cluster; they do not
silently skip or connect when configuration is absent. Use only a temporary,
unauthenticated Elasticsearch 8.17.0 service with no persistent volume, bound
to loopback. Do not point these tests at an existing or production cluster.
Choose one unique cluster name and use the exact same value in both PowerShell
windows. The following starts an isolated container in the first window:

```powershell
$clusterName = "financial-mcp-local-replace-with-unique-suffix"
Write-Output $clusterName
docker run --rm --name financial-mcp-es-it `
  --publish 127.0.0.1:9200:9200 `
  --env "discovery.type=single-node" `
  --env "xpack.security.enabled=false" `
  --env "cluster.name=$clusterName" `
  --env "ES_JAVA_OPTS=-Xms512m -Xmx512m" `
  docker.elastic.co/elasticsearch/elasticsearch:8.17.0
```

In another window, set `$clusterName` to that same value. Set integration
opt-in only after the container is ready. Verify that the live cluster name,
UUID, and exact version match before running the tests:

```powershell
$clusterName = "financial-mcp-local-replace-with-unique-suffix"
$info = Invoke-RestMethod http://127.0.0.1:9200/
if ($info.cluster_name -ne $clusterName -or
    $info.version.number -ne "8.17.0" -or
    -not $info.cluster_uuid) {
  throw "Elasticsearch identity or version does not match the disposable service."
}
$env:FINANCIAL_MCP_ES_INTEGRATION = "1"
$env:ES_HOST = "http://127.0.0.1:9200"
$env:ES_API_KEY = ""
$env:FINANCIAL_MCP_ES_CLUSTER_NAME = $clusterName
$env:FINANCIAL_MCP_ES_CLUSTER_UUID = $info.cluster_uuid
uv run python -m pytest tests/test_dashboard_es_e2e.py -m integration -q
```

The test fixture verifies that identity again before index operations, uses
per-test `tmp_path` SQLite databases, and deletes only exact physical indices
recorded as owned by that test. Stopping the container removes the disposable
cluster. The CI integration job additionally uses a run-and-attempt-specific
cluster name and database path and publishes its results separately. The
complete Python matrix, clean-install checks, secret scan, integration test,
mypy, and dependency-drift validation run in GitHub Actions; a local unit run
does not claim those hosted checks.

The GitHub Actions workflow is configured to run non-integration tests and clean-install/package smoke checks on Python 3.11, 3.12, 3.13, and 3.14. Hosted run [#52670889956](https://github.com/agik20/financial-mcp/actions/runs/52670889956) passed both matrices, mypy, dependency-drift checks, Elasticsearch integration against disposable Elasticsearch 8.17.0, and Gitleaks on candidate commit `b14a06a729ddd51d5cb38b04f1d3682b71dd905b`. These results validate that commit in CI; they do not establish production deployment or production-data safety, and the candidate has not been merged into `main`. The repository does not currently configure a separate lint job.

## Known limitations

- SQLite and Elasticsearch updates are coordinated as a recoverable ingestion lifecycle, not one atomic transaction. An ambiguous Elasticsearch alias outcome may require operator investigation and recovery.
- Stuck ingestion reconciliation is available through `scripts/reconcile_ingestions.py`; inspection and apply are separate commands, and recovery is not exposed as an MCP tool.
- Deleting a dataset changes its registry lifecycle state; it does not automatically remove Elasticsearch indexes.
- Reference-dataset scripts expect local CSV files that are not distributed with the repository. They are not generic CSV registration commands.
- Automatic mapping may not resolve every CSV layout. The MCP interface has no interactive mapping editor; ambiguous mappings require an explicit mapping through the Python ingestion API or a suitable application-specific workflow.
- The legacy global-alias ingestion path remains for compatibility. New dataset ingestion should use a registered dataset ID.

## License

This project is licensed under the [MIT License](LICENSE). See the [User Manual](USER_MANUAL.md) for operational instructions and [CHANGELOG.md](CHANGELOG.md) for product-facing milestones.
