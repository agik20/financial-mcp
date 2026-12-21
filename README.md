# financial-mcp

> MCP server for querying and analyzing personal financial transaction data using natural language, backed by Elasticsearch.

`financial-mcp` is a personal/internal MCP server that exposes financial transaction data stored in Elasticsearch as tools that can be called by an MCP-compatible AI client such as Claude Desktop.

The server does **not** contain an LLM. Natural-language interpretation is handled by the MCP client, while `financial-mcp` validates tool inputs, builds Elasticsearch queries, executes them, and returns structured financial data.

## Overview

Personal financial transaction exports are often easy to store but cumbersome to query and analyze manually. `financial-mcp` provides an MCP interface over transaction data so an AI assistant can answer questions such as:

- How much did I spend this month?
- Which categories account for most of my spending?
- Compare income and expenses between two months.
- Show my recent transactions.

The project supports **multiple independent datasets** in a single instance. Each dataset has its own Elasticsearch alias, schema mapping, and capability profile. The three bundled reference datasets illustrate three distinct source formats: a semicolon-delimited household ledger, a 6-month finance export with decimal amounts, and the original Financ reference format with stable transaction IDs.

## Features

- Convert CSV transaction exports to normalized canonical JSON (multiple source schemas supported)
- Multi-dataset: each dataset has a permanent `dataset_id`, its own ES alias, schema mapping, and capability profile
- Safe staging-index ingestion per dataset: a new versioned physical index is created, fully loaded, and verified before the dataset's live alias is switched atomically — other datasets are never affected
- Flexible schema profiling: CSV headers are profiled and mapped to canonical fields automatically; ambiguous mappings raise a `MappingRequired` error
- Capability-aware analytics: tools and prompts check the dataset's capability profile before executing; unsupported operations return a structured explanation instead of fabricated results
- Query transactions by date range, type, category, source account — scoped to a specific dataset
- Perform daily, weekly, and monthly time-series aggregations
- Calculate spending by category; generate financial summaries
- Expose dataset management as MCP tools (`create_dataset`, `list_datasets`, `get_dataset_info`, `get_dataset_capabilities`, `get_dataset_ingestion_history`, `delete_dataset`)
- Provide MCP prompts (`monthly_report`, `spending_analysis`, `cashflow_check`) that are date-scoped and dataset-aware
- 722 automated tests covering ingestion, query, validation, schema mapping, capability profiles, and dataset lifecycle
- Default deployment runs against a local Elasticsearch instance (`ES_HOST` is configurable for remote setups)

## Multi-Dataset Architecture

Each dataset is an independent, permanent entity with its own:

| Artifact | Format | Example |
|---|---|---|
| Dataset ID | `ds_<8 hex chars>` | `ds_a1b2c3d4` |
| ES active alias | `financial-<dataset_id>-active` | `financial-ds_a1b2c3d4-active` |
| ES index prefix | `financial-<dataset_id>` | `financial-ds_a1b2c3d4` |
| Staging index | `financial-<dataset_id>-YYYYMMDD-HHMMSS` | `financial-ds_a1b2c3d4-20261221-104000` |
| Schema mapping | persisted in SQLite | `{"Date": "transaction_date", ...}` |
| Capability profile | persisted in SQLite | `{"tools": {...}, "prompts": {...}}` |

Datasets are stored in a SQLite metadata database (`datasets.sqlite3` at the repo root by default). No dataset can read another dataset's transactions: every query is scoped to the dataset's alias.

### Dataset lifecycle

```
created → profiling → mapping_required → validated → ingesting → active
              ↓            ↓                   ↓           ↓
           failed       failed             failed       failed
```

Invalid transitions are rejected by the lifecycle state machine. Deleting an `ingesting` dataset is refused.

### Ingestion safety

Each ingestion run is a full snapshot replacement: the new CSV replaces the dataset's entire transaction set. The staging index is verified before the alias switch; on failure the previous index remains active and the staging index is cleaned up. Other datasets' aliases are never touched.

## Reference Datasets

| Dataset | File | Delimiter | Key characteristics |
|---|---|---|---|
| A — Daily Household | `data/Daily Household Transactions.csv` | `;` | No transaction IDs; `Mode` maps to `source_account`; mixed date/datetime; `#VALUE!` rows skipped |
| B — Data Finance 6 Bulan | `data/Data_Finance_6_Bulan.csv` | `,` | No transaction IDs; decimal amounts (`allow_subunit=True`); `Title` → `description`; `Account` → `source_account` |
| C — Financ Reference | `data/Financ - Transactions.csv` | `,` | Stable source transaction IDs; `Rp`-formatted amounts; full 12-field schema; regression baseline |

Dataset C serves as the compatibility baseline: all existing ingestion and analytics tests target this dataset.

### Capability profiles (measured from actual profiling)

| Dataset | `get_all_transactions` | `query_transactions` | `get_spending_by_category` | `get_financial_summary` |
|---|---|---|---|---|
| A — Daily Household | supported | partial* | supported | partial* |
| B — Data Finance 6 Bulan | supported | partial* | supported | partial* |
| C — Financ Reference | supported | supported | supported | supported |

\* Partial because these datasets lack a `signed_amount` column: `query_transactions`'s
aggregation (income figures use `signed_amount`) and `get_financial_summary`'s
`total_income` fall back to the `amount` field, so income totals are approximate.
All three prompts (`monthly_report`, `spending_analysis`, `cashflow_check`) are
supported on all three datasets; `monthly_report` on A and B uses the fallback
income figure.

Missing fields per dataset:

| Dataset | Missing canonical fields |
|---|---|
| A | `signed_amount`, `destination_account`, `parent_category`, `pay_cycle`, `transaction_id` (generated) |
| B | `signed_amount`, `sub_category`, `destination_account`, `parent_category`, `pay_cycle`, `transaction_id` (generated) |
| C | `sub_category` |

## Quick Start

```bash
# Start Elasticsearch locally
docker compose up -d es

# Ingest the reference dataset into the global alias
python -m financial_mcp.ingest

# Or ingest a specific dataset
python -m financial_mcp.ingest --dataset-id ds_a1b2c3d4 --data-path path/to/converted.json

# Register and ingest a new CSV end-to-end (profiles, maps, converts, ingests)
python register_reference_datasets.py --db-path datasets.sqlite3

# Start the MCP server
python -m financial_mcp.server
```

## Running Tests

```bash
pytest                      # full suite (722 tests)
pytest tests/test_schema.py # schema profiler / mapper / normalizer / converter
pytest tests/test_multi_dataset.py  # dataset lifecycle + capability profiles
pytest tests/test_ingest.py # staging, alias switching, rollback
mypy financial_mcp/         # type checking
```

Tests that require a live Elasticsearch connection are marked `@pytest.mark.es_integration` and are skipped by default.

## Architecture

### Ingestion: Safe Staging Workflow

`ingest.py` uses a versioned physical index + alias architecture so that the
currently live data is never destroyed by an ingestion failure:

```text
  financial-transactions-active   ←  stable alias (what queries use)
  │
  ├── financial-transactions-20260101-120000-00   ← physical index v1
  ├── financial-transactions-20260102-093000-00   ← physical index v2  (live)
  └── (future runs create v3, v4, …)
```

Each ingestion run:

1. **Preflight** — validates the entire JSON dataset *before* touching Elasticsearch.
2. **Create staging index** — a new versioned physical index is created with the
   canonical 12-field mapping.
3. **Bulk load** — all documents are bulk-indexed into the staging index.
4. **Verify staging** — count, spot-fetch, and index health are checked on the
   new index before the switch.
5. **Atomic alias switch** — the `financial-transactions-active` alias is moved
   from the old physical index to the new one in a single `update_aliases` call.
6. **Final verify** — the alias target and document count are confirmed.

If any step before the alias switch fails, the staging index is cleaned up and
the alias is untouched. The previous physical index is always kept — the
operator can manually roll back at any time via
`ingest.py::rollback_alias(client, new_index, previous_index)`:
preconditions are checked first (both indexes exist, alias currently targets
the new index), the alias is moved back atomically, and the new index is
left in place. If the post-switch readback shows the alias in an unexpected
state, `run_ingest` reports the ambiguity in `IngestResult.error` and names
`rollback_alias` as the recovery path.

### Query path

All MCP tools query the `financial-transactions-active` alias, never a
physical index name.

```text
                    Bank / Fintech CSV
                           │
                           ▼
              financial_mcp/converter.py
                           │
                           ▼
           Normalized Transaction JSON
           (12-field canonical schema)
                           │
                           ▼
               financial_mcp/ingest.py
               (staging index + alias switch)
                           │
                           ▼
  Elasticsearch: financial-transactions-active
  (alias → versioned physical index)
                           │
                           ▼
              financial_mcp/server.py
                    FastMCP / stdio
                           │
                           ▼
                Claude Desktop / MCP Client
                           │
                           ▼
                  Natural Language
                    Interaction
```

The important distinction is that the natural-language reasoning happens on the **client side**.

For example:

```text
User:
"Berapa pengeluaran makanan saya bulan Maret?"

Claude Desktop:
    ↓
query_transactions(
    start_date="2026-03-01",
    end_date="2026-03-31",
    category="Food & Drink",
    type="Expense"
)

    ↓
financial-mcp
    ↓
Elasticsearch
    ↓
Structured result
    ↓
Claude Desktop
    ↓
Natural-language response
```

`financial-mcp` therefore acts as the data-access and analytics layer rather than an AI/LLM layer.

## Tech Stack

| Component | Technology |
|---|---|
| Language | Python 3.14 (minimum `requires-python >= 3.10`) |
| MCP | `mcp[cli]` / FastMCP |
| Search & Analytics | Elasticsearch 8.x |
| Data Validation | Pydantic 2.x |
| Data Processing | pandas 2.x |
| Dependency Management | uv |
| Build Backend | setuptools |
| MCP Transport | stdio |
| LLM | None on server; handled by MCP client |
| Containerization | Docker Compose for Elasticsearch (`docker-compose.yml`) |
| Testing | pytest + 579 tests (mocked ES client, no live cluster required) |
| CI/CD | GitHub Actions (`.github/workflows/ci.yml`) — gitleaks secret scan + pytest + mypy on every push/PR |

## Project Structure

```text
financial-mcp/
├── financial_mcp/
│   ├── __init__.py
│   ├── config.py          # alias names, index prefix, data paths
│   ├── es_client.py       # client, validation, INDEX_MAPPING (12-field canonical schema)
│   ├── models.py          # Pydantic models (QueryTransactionParams)
│   ├── server.py          # FastMCP entry point + prompts
│   ├── ingest.py          # staging-index workflow (never deletes live index)
│   ├── converter.py       # CSV → normalized JSON
│   └── tools/
│       ├── __init__.py
│       ├── transactions.py
│       └── analytics.py
│
├── tests/                 # 579 pytest tests (mocked, no live ES needed)
├── docs/
└── USER_MANUAL.md
├── data/
├── backup/
├── pyproject.toml
└── README.md
```

### Core modules

| Module | Responsibility |
|---|---|
| `config.py` | Alias name, physical index prefix, data file paths |
| `es_client.py` | ES client, transaction validation, `INDEX_MAPPING` (12-field canonical schema) |
| `models.py` | Pydantic models (`QueryTransactionParams`) |
| `converter.py` | CSV → normalized JSON conversion |
| `ingest.py` | Staging-index workflow: create → load → verify → atomic alias switch |
| `server.py` | FastMCP server and MCP registration |
| `tools/transactions.py` | Transaction retrieval and filtering tools |
| `tools/analytics.py` | Financial analytics tools |

## Prerequisites

- Python 3.14 (CI target; package metadata allows >= 3.10)
- Elasticsearch 8.x
- `uv`
- Claude Desktop or another MCP-compatible client

Elasticsearch must be available locally at:

```text
http://localhost:9200
```

Elasticsearch can be installed natively or run locally using Docker.

## Installation

Clone the repository and install the project dependencies:

```bash
git clone https://github.com/agik20/financial-mcp.git
cd financial-mcp
uv sync
```

`uv sync` installs the dependencies defined in `pyproject.toml`.

Current dependencies include:

```toml
dependencies = [
    "elasticsearch[async]>=8.0.0,<9.0.0",
    "mcp[cli]>=1.26.0",
    "pydantic>=2.12.5",
    "pandas>=2.0.0",
    "python-dotenv>=1.0.0",
]
```

## Elasticsearch Configuration

By default, the server expects Elasticsearch at:

```text
http://localhost:9200
```

Configuration is provided through environment variables:

| Variable | Required | Description |
|---|---|---|
| `ES_HOST` | No | Elasticsearch host URL |
| `ES_API_KEY` | No | Elasticsearch API key |

For a local Elasticsearch instance without authentication:

```text
ES_HOST=http://localhost:9200
ES_API_KEY=
```

A `.env` file at the project root is loaded automatically (via
`python-dotenv`); shell environment variables take precedence over any
`.env` values.  A `.env` file is optional — all settings have safe
defaults or may be exported directly in the shell.  Copy
`.env.example` to `.env` as a starting point.

## Running Elasticsearch with Docker

For local development, `docker-compose.yml` starts a single-node
Elasticsearch 8.17 with security disabled (dev only):

```bash
docker compose up -d
docker compose logs -f elasticsearch   # wait for health check to pass
curl http://localhost:9200/_cluster/health
```

Stop and remove the container (the volume preserves data):

```bash
docker compose down
```

The MCP server itself is not containerized — it runs from source and points
at `http://localhost:9200` by default.

## CI

GitHub Actions (`.github/workflows/ci.yml`) runs on every push to `main` and
on every pull request, on Python 3.14:

1. `uv sync --locked --group dev`
2. `uv run python -m pytest tests/ -q` — full suite (579 tests, mocked ES client; no
   live cluster required)
3. `uv run python -m mypy financial_mcp/`

A separate `secret-scan` job runs `gitleaks` across the full git history on
every push to `main` and every pull request.

## Data Conversion

`converter.py` converts the source CSV into the normalized JSON format used by Elasticsearch.

The converter reads the source CSV and produces canonical 12-field JSON
documents. The converter performs:

- Currency parsing (Indonesian Rupiah format normalization)
- Date parsing (source `MM/DD/YYYY` → ISO `YYYY-MM-DD`)
- Field validation against the canonical schema
- Sign conventions enforcement (`signed_amount`)
- Transfer invariant checks (destination required, source ≠ destination,
  amount > 0, signed_amount < 0)

For example:

```text
Rp588,000
```

is normalized into:

```text
588000
```

Indonesian-formatted values are also supported: `Rp1.234.567` → `1234567`
and `Rp 1.234,56` → `1235` (decimals rounded half-up to the nearest rupiah).

The resulting JSON is stored under the `data/` directory.

## Data Ingestion

`ingest.py` implements a safe staging workflow that never deletes or overwrites
the currently active index:

1. **Preflight** — validates the entire JSON dataset (schema, duplicates, types)
   before touching Elasticsearch.
2. **Create staging index** — a new versioned physical index is created under
   the prefix `financial-transactions-YYYYMMDD-HHMMSS[-seq]`.
3. **Bulk load** — all documents are bulk-indexed; partial success is never
   treated as complete.
4. **Verify staging** — count, spot-fetch, and index health are checked.
5. **Atomic alias switch** — the `financial-transactions-active` alias is moved
   from the previous target to the new index in a single `update_aliases` call.
6. **Final verify** — the alias target and document count are confirmed.

If any step before the alias switch fails, the staging index is deleted and the
alias is left untouched. The previous physical index is always preserved so the
operator can manually roll back.

Run with:

```bash
python -m financial_mcp.ingest                 # default data/ path
python -c "from financial_mcp.ingest import run_ingest; print(run_ingest('synthetic/transactions.json'))"
```

Output on success:

```text
OK  alias=financial-transactions-active staging=financial-transactions-20260101-120000-00 previous=None docs=106
```

## MCP Server

The MCP server is implemented using **FastMCP** and uses the `stdio` transport.

Run the server with:

```bash
python -m financial_mcp.server
```

The server is designed to be launched by an MCP client such as Claude Desktop rather than accessed directly through a browser or REST endpoint.

## Claude Desktop Configuration

Add the following MCP server configuration to Claude Desktop:

```json
{
  "mcpServers": {
    "financial": {
      "command": "python",
      "args": ["-m", "financial_mcp.server"],
      "cwd": "/path/to/financial-mcp",
      "env": {
        "ES_HOST": "http://localhost:9200",
        "ES_API_KEY": ""
      }
    }
  }
}
```

Replace:

```text
/path/to/financial-mcp
```

with the absolute path to the local repository.

The `cwd` is required because the application resolves data paths relative to the project root.

`ES_API_KEY` is optional. Leave it empty when Elasticsearch is running locally without authentication.

## MCP Tools

The server currently exposes four MCP tools.

### `get_all_transactions`

Returns the 50 most recent transactions.

### `query_transactions`

Queries transactions using optional filters including:

- Date range
- Transaction type
- Category
- Source

It also supports time-series aggregation:

```text
daily
weekly
monthly
```

This allows the same tool to support both transaction-level retrieval and time-based analysis.

### `get_spending_by_category`

Calculates spending grouped by category, including:

- Total spending
- Percentage of total spending
- Average spending

### `get_financial_summary`

Returns a high-level financial summary including:

- `total_income` — sum of `signed_amount` for Income documents
- `total_expense` — sum of `amount` for Expense documents
- `net_cash_flow` — `total_income - total_expense` (Transfers are excluded
  entirely; they represent money moving between the owner's own accounts
  and must not be counted as gains or losses)
- `top_categories` — the 10 highest-magnitude categories by `amount`
  (Income + Expense only; Transfers excluded)
- `total_documents` — total transaction count (includes Transfers, which
  remain stored and queryable)

The tool deliberately does **not** report a balance figure: the canonical data
model has no balance column.

## MCP Prompts

The server also provides three MCP prompts for common analysis workflows:

- `monthly_report`
- `spending_analysis`
- `cashflow_check`

These prompts provide structured entry points for common financial-analysis tasks while the underlying data retrieval remains handled by the MCP tools.

## Demo Script (Claude Desktop)

End-to-end demo assuming `docker compose up -d` is running and the synthetic
dataset is ingested:

1. **Ingest** — run the pipeline against the shipped synthetic data:
   ```bash
   uv run python -c "from financial_mcp.ingest import run_ingest; print(run_ingest('synthetic/transactions.json'))"
   ```
   Expected: `IngestResult(success=True, staging_index=..., docs=5)`.
   The plain CLI entry `python -m financial_mcp.ingest` ingests the default
   `data/` path instead.
2. **Verify alias** — confirm the live alias target:
   ```bash
   curl "http://localhost:9200/_aliases?filter_path=*.aliases"
   ```
3. **Register the MCP server** — add the Claude Desktop configuration from
   the "Claude Desktop Configuration" section, with `cwd` set to the repo
   root. Restart Claude Desktop.
4. **Query** — ask Claude, e.g. `"Berapa total pengeluaran saya?"` and
   `"Tampilkan transaksi terakhir saya"`. The client calls
   `get_financial_summary` / `query_transactions` against the alias and
   returns the synthetic results (5 documents: 1 income, 3 expenses —
   Food & Drink, Utilities, and Transport — and 1 transfer;
   transfer excluded from totals).
5. **Rollback drill (optional)** — with both old and new indexes present,
   call `rollback_alias` to move the alias back; both indexes remain.

No screenshots are bundled; the steps above are the reproducible script.

## Example Queries

Once connected to Claude Desktop, examples of natural-language requests include:

```text
"Berapa total pengeluaran saya?"
```

```text
"Kategori apa yang paling banyak menghabiskan uang?"
```

```text
"Bandingkan pengeluaran vs pemasukan bulan September dan Oktober."
```

```text
"Tampilkan 20 transaksi terakhir saya."
```

Claude translates these requests into appropriate MCP tool calls.

For example:

```text
User
  │
  │ "Berapa pengeluaran makan bulan Maret?"
  ▼
Claude Desktop
  │
  │ query_transactions(...)
  ▼
financial-mcp
  │
  │ Elasticsearch query
  ▼
Elasticsearch
  │
  │ structured result
  ▼
financial-mcp
  │
  ▼
Claude Desktop
  │
  ▼
Natural-language answer
```

## Example Financial Summary

A financial summary returned by the server can contain data such as:

```json
{
  "total_income": 1250000,
  "total_expense": 8400000,
  "net_cash_flow": -7150000,
  "top_categories": [
    {
      "category": "Loan",
      "total": 5880000
    },
    {
      "category": "Food & Drink",
      "total": 1200000
    }
  ],
  "total_documents": 106
}
```

Values shown above represent an example response structure, not live financial data.

## Data Model

The canonical transaction schema (12 fields, `dynamic: strict` — any extra
key is rejected at index time) is:

| Field | Type | Notes |
|---|---|---|
| `transaction_id` | `keyword` | Document `_id` — must match exactly, no hashing |
| `transaction_date` | `date` | `YYYY-MM-DD` (required) |
| `category` | `keyword` | Must be a known category (validated against `CATEGORY_MAPPING`) |
| `type` | `keyword` | `Expense`, `Income`, or `Transfer` |
| `parent_category` | `keyword` | `Living`, `Lifestyle`, or `Financial` |
| `source_account` | `keyword` | e.g. `"BNI"` |
| `destination_account` | `keyword` | `null` for non-transfers; must differ from `source_account` when `type=Transfer` |
| `amount` | `long` | Positive integer magnitude (IDR) |
| `signed_amount` | `long` | Positive for `Income`, negative for `Expense`/`Transfer` |
| `currency` | `keyword` | `"IDR"` |
| `description` | `text` | Free-form transaction detail |
| `pay_cycle` | `date` / `null` | `YYYY-MM-DD` for salary/income cycles, `null` otherwise |

`signed_amount` is used for Income totals; `amount` is used for Expense
magnitudes and Transfer magnitudes. `net_cash_flow` is computed as
`total_income − total_expense` with Transfer transactions excluded entirely
(Transfers represent money moving between the owner's own accounts and do
not count as gains or losses). There is no balance field in the schema —
the source CSV does not carry balance snapshots.

## Elasticsearch Analytics

The server uses Elasticsearch for structured querying and aggregation rather than semantic search.

Current query capabilities include:

- Boolean filtering
- Date filtering
- `sum` aggregations
- `terms` aggregations
- `date_histogram` aggregations
- Filtered aggregations
- Script-based calculations where required

There are currently:

- No embeddings
- No vector database
- No semantic search
- No server-side LLM
- No external AI API dependency

## Data Privacy & Security

This project is intended as a **personal/internal tool**.

The default deployment uses a locally hosted Elasticsearch instance. The
MCP server does not require an external LLM API.

```text
Financial Data
     │
     ▼
Local Elasticsearch
     │
     ▼
Local MCP Server
     │
     ▼
MCP Client
```

Elasticsearch connectivity is configurable through `ES_HOST`. The default
Docker Compose setup runs Elasticsearch locally. When `ES_HOST` is set to
a remote instance, transaction data is transmitted to that configured
server. Users are responsible for securing the remote infrastructure and
ensuring compliance with their data-handling requirements.

When using an external MCP client or LLM provider, users should understand
how that client handles tool inputs and outputs.

### Important

**Do not commit sensitive financial information to the repository.**

Never commit:

- Real financial transaction exports
- `.env` files
- Elasticsearch API keys
- Passwords
- Authentication tokens
- Other personal or financial information

The `data/` directory is intended to remain excluded from version control
and has never been committed to this repository's history.

`synthetic/transactions.json` is a small, clearly-labeled fake dataset
(5 records: 1 income, 3 expenses, 1 transfer) provided so the
converter/ingestion pipeline can be exercised without real transaction data.
Expense categories: Food & Drink, Utilities, and Transport.

## Development Status

This project is currently in **development**.

Current state:

- 579 automated tests (pytest, mocked ES — no live cluster required)
- mypy-clean type checking (`uv run mypy financial_mcp/` → 0 errors)
- Staging-index ingestion with atomic alias switch
- Canonical 12-field schema with strict validation
- GitHub Actions CI (gitleaks + pytest + mypy) and Docker Compose for local Elasticsearch
- Synthetic sample dataset (`synthetic/transactions.json`) validated end-to-end
- No release tags
- No linting configuration
- No pre-commit hooks
- Single-source transaction dataset
- No documented public roadmap yet

## Current Capabilities

The current implementation supports:

- CSV → JSON conversion
- Canonical 12-field schema validation
- Safe staging-index ingestion (alias switch, no live-index destruction)
- Four MCP tools
- Three MCP prompts
- Date-range filtering (`transaction_date`)
- Transaction type filtering
- Category filtering
- Source-account filtering
- Daily / weekly / monthly time-series aggregation
- Category-level spending analysis
- Financial summary generation
- 579 automated tests (pytest)

## Demo

## Screenshots

## Roadmap

A formal roadmap has not yet been defined.

Potential future improvements may include testing, observability, additional financial analytics, broader data-source support, and deployment improvements.

## License

MIT — see [`LICENSE`](LICENSE).

## Repository

GitHub:

https://github.com/agik20/financial-mcp