# Phase 6.3 Final Integration Audit — MCP Prompt Dataset IDs

## Finding and root cause

The three FastMCP prompts (`monthly_report`, `spending_analysis`, and
`cashflow_check`) accepted `dataset_id=""` by default. In addition,
`check_prompt_capability()` returned `None` for an empty ID before calling
`require_dataset()`. Prompts could consequently emit query instructions
without a dataset scope, unlike financial query tools. The monthly prompt
docstring also described a global-alias fallback.

## Changes

- Removed the empty-ID early return from `check_prompt_capability()`. Prompt
  validation now goes through the same `require_dataset()` checks as query
  tools: non-empty ID, format, registry existence, and eligible dataset
  status.
- Made `dataset_id` required in all three MCP prompt schemas. For
  `monthly_report`, it is keyword-only so the optional `month` argument
  remains optional.
- Removed conditional omission of `dataset_id` from prompt hints and tool
  instructions. A generated query instruction always names the validated
  dataset.
- Removed stale global-alias fallback wording from the prompt docstrings.
- Added registered FastMCP interface tests for missing, empty, malformed,
  unknown, and valid IDs for each prompt. Added coverage for monthly-report
  explicit-month branch selection and the missing-month coverage warning.
- Updated direct prompt-format tests to pass an ID and revised the old
  empty-ID guard assertion. No ingestion path, query-tool implementation, or
  lifecycle behavior changed.

## Changed files

- `financial_mcp/server.py`
- `financial_mcp/tools/capability_guard.py`
- `tests/test_prompt_dataset_id_enforcement.py` (new)
- `tests/test_server.py`
- `tests/test_branch_aware_monthly_report.py`
- `CHANGELOG_FIXES.md`
- This report

## Verification

| Command | Result |
|---|---|
| `uv run python -m pytest -q tests/test_prompt_dataset_id_enforcement.py tests/test_server.py tests/test_branch_aware_monthly_report.py tests/test_phase626_mcp_boundary.py tests/test_phase627_mcp_stdio.py` | **54 passed**, one existing AnyIO deprecation warning. |
| `uv run python -m pytest tests/ -q` | **1087 passed**, one existing AnyIO deprecation warning. |
| `uv run python -m mypy financial_mcp/` | Success: no issues found in 25 source files. |
| `git diff --check` | Clean. |

The FastMCP in-process prompt interface was exercised for all required ID
cases. The valid monthly prompt test verifies that an unsupported tool in the
unselected no-month branch does not block the selected explicit-month branch,
and that absent month coverage still produces `PERINGATAN`. Existing MCP tool
and stdio regression tests passed as part of the focused and full suites.

## Limitations

- This change does not disable the separate legacy global ingestion path; it
  only requires a registered dataset for the three financial prompts.
- The prompt-argument tests use FastMCP's registered in-process interface;
  they do not exercise an external third-party MCP client.
- These are local test results. GitHub Actions status, if triggered by the
  push, is reported separately.
