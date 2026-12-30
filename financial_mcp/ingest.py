"""Safe staging-index ingestion for the financial-transactions pipeline.

This module never deletes or overwrites the index that is currently live.
Instead it:

1. Validates the entire JSON dataset *before* touching Elasticsearch.
2. Creates a brand-new versioned physical index (a "staging" index).
3. Bulk-indexes every validated document into the staging index.
4. Verifies the staging index (count + spot fetch + cluster health).
5. Atomically switches the ``financial-transactions-active`` alias from its
   previous target to the staging index in a single ``update_aliases`` call.
6. Performs a final verification of the alias target and document count.

If any step *before* the alias switch fails, the active alias is untouched
and the freshly created staging index is cleaned up.  The previous physical
index is never deleted by this module.

If the alias switch succeeds but final verification fails, both physical
indexes are preserved and :func:`rollback_alias` is available to atomically
move the alias back to the previous index.

Concurrency safety: a staging-name collision with any existing concrete
index aborts the run before creation; a concurrent run that created the
same staging name between our probe and creation is detected by the
``indices.exists`` guard in :func:`_create_staging_index`.

Concurrency scope: the alias transition lock is a host-local file lock.
It coordinates cooperating ingestion processes on the same host and is
released automatically when the lock block exits (including on exception).
It does NOT provide distributed mutual exclusion across multiple hosts;
a deployment spanning more than one machine would require an external
coordination mechanism.

Usage::

    python -m financial_mcp.ingest
"""

import json
import logging
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Iterator, Literal

from elasticsearch import Elasticsearch, helpers
from elasticsearch import exceptions as es_exceptions

from financial_mcp.config import (
    DATA_FILE_PATH,
    ES_INDEX,
    LEGACY_ES_INDEX,
    generate_physical_index_name,
)
from financial_mcp.es_client import (
    INDEX_MAPPING,
    build_actions,
    create_es_client,
    dataset_alias,
    dataset_index_prefix,
    load_validated_documents,
    validate_dataset_doc,
    validate_flexible_doc,
)
from financial_mcp.datasets.models import IngestionStartSnapshot

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Alias transition lock (cross-process serialization)
# ---------------------------------------------------------------------------
# The alias switch (update_aliases) is atomic within a single API call,
# but the *precondition check* and the *alias update* are two separate
# API calls.  A concurrent process could change the alias state between
# them.  A file lock serializes the entire check-then-update window
# across processes on the same host.
#
# Lock file location: a well-known path derived from ES_HOST.
# The lock is advisory (flock/mlock) -- a well-behaved process will
# acquire it; a misbehaving process that ignores the lock is NOT
# protected against.  This is a mitigation, not a guarantee.

def _alias_lock_path(alias: str = ES_INDEX) -> str:
    """Return the absolute path of the alias lock file for *alias*.

    One lock file per alias so concurrent ingests of different datasets
    never block each other while still serializing transitions of the
    same alias.
    """
    lock_dir = os.path.join(tempfile.gettempdir(), "financial-mcp")
    os.makedirs(lock_dir, exist_ok=True)
    safe = "".join(ch for ch in alias if ch.isalnum() or ch in "-_")
    return os.path.join(lock_dir, f"alias-{safe}.lock")

@contextmanager
def _alias_transition_lock(alias: str = ES_INDEX) -> Iterator[None]:
    """Acquire an exclusive lock covering the alias check-then-update window.

    Uses ``fcntl.flock`` (POSIX) or ``msvcrt.locking`` (Windows) to
    serialize concurrent alias transitions on the same host.

    The lock is held for the duration of the ``with`` block.  It is
    released automatically when the block exits (including on exception).

    This mitigates the race between precondition check and alias update.
    It does NOT protect against a process that deliberately bypasses
    the lock -- that is an operational, not code, failure mode.
    """
    lock_path = _alias_lock_path(alias)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    try:
        if os.name == "nt":
            # typeshed only declares msvcrt's members when mypy targets win32,
            # so these look-ups are untyped when checking for the POSIX CI.
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl  # type: ignore[import]
            fcntl.flock(fd, fcntl.LOCK_EX)  # type: ignore[attr-defined]
        yield
    finally:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl  # type: ignore[import]
            fcntl.flock(fd, fcntl.LOCK_UN)  # type: ignore[attr-defined]
        os.close(fd)


def _is_definitive_es_rejection(exc: BaseException) -> bool:
    """Return True when *exc* is a definitively safe-to-classify rejection.

    A definitive rejection means the server received the request and
    explicitly refused it, with a response that proves the alias update
    was **not** applied.  In elasticsearch-py 8.x these are specific
    4xx :class:`~elasticsearch.exceptions.ApiError` subclasses:

    - 400 (BadRequestError)
    - 403 (AuthorizationException)
    - 404 (NotFoundError)

    All other statuses are classified as **ambiguous** and the caller
    must treat the outcome as ``update_outcome_unknown``:

    - 408 (Request Timeout): the timeout may originate from a proxy or
      gateway in front of Elasticsearch; the update may have been applied
      before the timeout was returned.
    - 429 (Too Many Requests): the server may have applied the update
      before returning the rate-limit response.
    - 5xx (500–599): the server-side failure may have occurred after
      the alias update was applied.
    - Unknown status or missing metadata: fail safe as ambiguous.
    - Transport errors (timeout, connection reset, SSL error) and any
      non-Elasticsearch exception: the request may have reached the
      server and been applied before the client received the error.
    """
    if not isinstance(exc, es_exceptions.ApiError):
        return False
    status = getattr(getattr(exc, "meta", None), "status", None)
    return status in (400, 403, 404)


def _is_resource_already_exists(exc: es_exceptions.BadRequestError) -> bool:
    """Return True if *exc* is the specific ``resource_already_exists_exception``.

    In Elasticsearch 8.x the sync client wraps the HTTP 400 response in a
    ``BadRequestError``.  The parsed JSON body is available as ``exc.body``.
    The response structure is::

        {
            "error": {
                "type": "resource_already_exists_exception",
                "reason": "index [my-index] already exists",
                "root_cause": [...]
            },
            "status": 400
        }

    This function inspects ``exc.body["error"]["type"]`` for the exact
    string ``"resource_already_exists_exception"``.  No string matching
    against free-form reason text is used.

    Fails closed: if the response body has no structured error field, the
    function returns ``False`` and the caller re-raises the exception,
    treating it as a genuine creation failure (not an ownership conflict).
    """
    body: Any = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return False
    error = body.get("error")
    if not isinstance(error, dict):
        return False
    error_type = error.get("type", "")
    return error_type == "resource_already_exists_exception"


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------
@dataclass
class IngestResult:
    """Structured outcome of an ingestion run.

    The object makes every stage's result explicit so callers can log or
    report without parsing free-form text.  A run is considered successful
    only when :attr:`success` is ``True`` -- which is only set after the
    final verification passes.

    When a source CSV is ingested via :func:`ingest_dataset_csv` the
    conversion stats (rows_total, rows_skipped, skipped_details) are
    attached to :attr:`conversion_stats` so no invalid row is silently
    discarded.
    """

    success: bool = False
    staging_index: str = ""
    previous_active: Optional[str] = None
    previous_index_kept: bool = False
    expected_docs: int = 0
    indexed_docs: int = 0
    bulk_failed: int = 0
    error: Optional[str] = None

    # F-054: post-conversion signed_amount coverage per transaction type
    # ({"Income": "all", "Expense": "all", "Transfer": "none"} etc.).
    # None when no converted documents were produced.
    signed_coverage: Optional[Dict[str, str]] = None

    # Phase 6.2.2: sorted list of distinct "YYYY-MM" months present in the
    # canonical transaction_date values of the ingested documents.
    # - None      → producer was not called (unknown / uncomputed).
    # - []        → producer ran and found no valid dates (legitimately
    #               empty dataset).
    # - ["2025-01", "2025-02", ...] → months with transaction data.
    # Persisted in CapabilityProfile.transaction_month_coverage so the
    # monthly_report prompt can warn about months without data.
    transaction_month_coverage: Optional[List[str]] = None

    # F-058: structured configuration resolution report.
    # {"currency": ..., "allow_subunit": ..., "source": "persisted"|"explicit"}
    # Set when *dataset_id* is supplied; None on the legacy global path.
    config_resolution: Optional[Dict[str, Any]] = None

    # F-060: outcome of the automatic post-ingestion capability
    # recomputation: "ok", "failed: <reason>", or "skipped: <reason>".
    # None when no dataset_id was supplied.
    capability_recomputation: Optional[str] = None

    # F-060.1: outcome of the authoritative dataset metadata persistence
    # (active_index / active_alias / document_count / last_ingested_at)
    # that runs only after a confirmed alias switch + final verification:
    # "ok", or "failed: <reason>".  None when no dataset_id was supplied.
    # Phase 6.3: also carries the terminal-resolution outcome of FAILED
    # attempts ("ok" = record closed + previous state restored/FAILED) and
    # the "left for recovery" marker for ambiguous switch outcomes.
    metadata_persistence: Optional[str] = None

    # Phase 6.3: the durable ingestion_history record this attempt owns.
    # Set for every attempt that started (contract B.3); None for
    # rejected attempts and the dataset-less legacy path.
    ingestion_id: Optional[str] = None

    # Stages that ran cleanly.
    stages: List[str] = field(default_factory=list)

    # Conversion stats populated by ingest_dataset_csv:
    # {rows_total, rows_converted, rows_skipped,
    #  skipped_details: [{"row": int, "field": str|None,
    #                    "value": str|None, "reason": str}, ...],
    #  file_hash, id_strategy, currency, allow_subunit}
    conversion_stats: Optional[Dict[str, Any]] = None

    # Phase 6.3.1 (P1) / 6.3.3: outcome of persisting the resolved
    # column_mapping from ingest_dataset_csv: "persisted" (no previous
    # mapping), "refreshed_auto" (an automatic mapping was replaced),
    # "preserved_manual" (a manual mapping was kept), "not_found", or
    # "failed: <reason>".
    mapping_persistence: Optional[str] = None

    # Phase 6.3.2: overall metadata consistency of a confirmed ingestion.
    # "consistent": ES succeeded AND the mapping was persisted (or a manual
    # mapping was preserved, or no mapping write applies) AND dataset
    # metadata + capability profile were written.  "inconsistent": ES
    # succeeded but mapping persistence failed (capability recomputation
    # was skipped) or metadata/capability writes failed.  None when the
    # confirmed success path was not reached (or no dataset_id supplied).
    metadata_consistency: Optional[str] = None


@dataclass
class SwitchOutcome:
    """Structured result of an alias-switch attempt.

    ``state`` captures *where* the attempt stopped:

    - ``"confirmed"``: update + postcondition both succeeded; the alias
      now targets the staging index.
    - ``"postcondition_failed"``: update succeeded but the postcondition
      read showed a target other than staging, or the postcondition read
      itself raised.  The alias may point to staging, to another index,
      or have been re-pointed by a third process.  The caller must
      **not** auto-delete the staging index.
    - ``"not_attempted"``: the initial alias read (``_resolve_alias_target``)
      raised, so ``update_aliases`` was never called.  The staging index
      was never referenced by the alias.  The caller *may* clean up the
      staging index.
    - ``"update_failed"``: ``update_aliases`` raised a **definitive
      Elasticsearch rejection** — an HTTP 400, 403, or 404
      :class:`~elasticsearch.exceptions.ApiError` subclass.  The
      server explicitly refused the request; the update was **not**
      applied server-side.  The caller *may* clean up the staging index.
    - ``"update_outcome_unknown"``: ``update_aliases`` raised an
      **ambiguous exception** — HTTP 408 (timeout), HTTP 429 (rate
      limit), any 5xx :class:`~elasticsearch.exceptions.ApiError`
      (the server may have applied the update before the error was
      returned), a :class:`~elasticsearch.exceptions.TransportError`
      subclass (connection timeout, reset, SSL error), or any non-ES
      exception.  The server *may* have applied the update before the
      client received the error.  The caller must **not** auto-delete
      the staging index.  The operator must inspect the alias manually.
    """
    state: Literal[
        "confirmed",
        "postcondition_failed",
        "not_attempted",
        "update_failed",
        "update_outcome_unknown",
    ]
    previous_active: Optional[str] = None
    detail: str = ""


# ---------------------------------------------------------------------------
# Step 1 -- Preflight
# ---------------------------------------------------------------------------
def preflight(data_path: str = DATA_FILE_PATH) -> int:
    """Validate the entire JSON dataset and return the expected document count.

    The dataset is read and validated exactly once (via
    :func:`load_validated_documents`).  No Elasticsearch state is touched.
    A :class:`FileNotFoundError`, :class:`ValueError` (schema / duplicate /
    bad root), or :class:`json` error is raised and the caller is expected
    to abort before creating any index.
    """
    return len(load_validated_documents(data_path))


# ---------------------------------------------------------------------------
# Step 2 -- Connect + state probe
# ---------------------------------------------------------------------------
def _resolve_alias_target(
    client: Elasticsearch, alias: str = ES_INDEX
) -> Optional[str]:
    """Return the physical index currently targeted by *alias*, or ``None``.

    The alias may target at most one index in this architecture.  If it
    targets two or more, the state is ambiguous and we raise :class:`RuntimeError`
    so the operator can fix it manually -- we never silently merge.
    """
    try:
        mapping = client.indices.get_alias(name=alias)
    except es_exceptions.NotFoundError:
        return None

    if not mapping:
        return None
    # mapping: {physical_index_name: {"<alias>": {...}}}
    if len(mapping) > 1:
        raise RuntimeError(
            f"Alias {alias!r} targets multiple indexes: {list(mapping)}; "
            "manual resolution required before ingestion"
        )
    only_key = next(iter(mapping))
    # ES 8.x returns {'index': {'aliases': {'alias_name': {}}}}
    aliases = mapping[only_key].get("aliases", mapping[only_key])
    if alias in aliases:
        return only_key
    return None


def resolve_alias_target(alias: str) -> Optional[str]:
    """Public recovery helper (Phase 6.3): return the physical index the
    live Elasticsearch alias *alias* currently targets, or ``None`` when
    the alias is absent or the lookup fails.  Used by the
    ``reconcile_ingestions`` MCP tool so recovery always inspects the
    actual alias target — never stale SQLite metadata — without the
    tool owning an ES client itself."""
    client = create_es_client()
    if client is None:
        return None
    try:
        return _resolve_alias_target(client, alias)
    except Exception:  # noqa: BLE001 — unresolvable is ambiguous by contract
        return None
    finally:
        if hasattr(client, "close"):
            client.close()


def _existing_index_names(client: Elasticsearch) -> set:
    """Return the set of concrete index names in the cluster.

    Only concrete indexes appear here (aliases are resolved away by the
    ``get()`` API).  This set is used to prevent staging-name collisions
    with anything already in the cluster.
    """
    try:
        resp = client.indices.get(index="*")
        return set(resp.keys())
    except es_exceptions.NotFoundError:
        return set()


class ConfigMismatchError(ValueError):
    """F-058: explicit CLI argument disagrees with the dataset's persisted
    configuration.  Deliberate configuration changes must go through the
    dataset record first (``update_dataset``), never via a silent override
    that would diverge SQLite metadata from the ES mapping."""


def _dataset_manager():
    """Indirection for the default :class:`DatasetManager` so tests can
    point the ingestion flows at a temporary SQLite database.  The real
    implementation always returns the default manager (no arguments)."""
    from financial_mcp.datasets.manager import DatasetManager
    return DatasetManager()


def _run_capability_recomputation(
    dataset_id: str,
    transaction_month_coverage: Optional[List[str]] = None,
    ingestion_id: Optional[str] = None,
) -> str:
    """F-060: one authoritative post-ingestion capability update.

    Measures ``signed_amount`` coverage from the actual documents now
    active on the dataset's alias (canonical post-conversion coverage,
    not source-column presence), then calls
    :meth:`DatasetManager.recompute_capabilities` and persists the
    profile.

    Phase 6.2.2: *transaction_month_coverage* — when supplied (from the
    in-memory producer in ``ingest_dataset_csv``), is forwarded to
    ``recompute_capabilities`` so it is persisted into the capability
    profile.  ``None`` means the producer was not called (e.g. legacy
    JSON ingest path without the in-memory docs); the existing stored
    value is preserved in that case.

    Returns a structured outcome string: ``"ok"``,
    ``"failed: <reason>"`` (ingestion success is preserved and the
    failure is explicitly reported), or ``"skipped: <reason>"``.
    """
    from financial_mcp.datasets.manager import DatasetNotFound
    from financial_mcp.es_client import create_es_client

    try:
        mgr = _dataset_manager()
        ds = mgr.get_dataset(dataset_id)
    except DatasetNotFound:
        return f"skipped: dataset {dataset_id!r} not found"

    alias = ds.active_alias
    if not alias:
        return "skipped: no active alias"

    # 1. Measure coverage from the live canonical documents via the
    # synchronous client (run_ingest is sync; the async
    # query_elasticsearch wrapper is unavailable here).  Per-type filter
    # aggs — the same shape the recompute_capabilities MCP tool uses, so
    # the manual flow and the automatic flow can never diverge.
    client = create_es_client()
    if client is None:
        return "failed: could not connect to Elasticsearch"
    try:
        resp = client.search(index=alias, body={
            "size": 0,
            "aggs": {
                **{f"pop_{t}": {"filter": {"term": {"type": t}}}
                   for t in ("Income", "Expense", "Transfer")},
                **{f"sc_{t}": {
                        "filter": {"term": {"type": t}},
                        "aggs": {"count": {
                            "value_count": {"field": "signed_amount"}}},
                   } for t in ("Income", "Expense", "Transfer")},
            },
        })
        body = resp.body if hasattr(resp, "body") else resp

        def _cov(t: str) -> str:
            aggs = body.get("aggregations", {})
            pop = (aggs.get(f"pop_{t}") or {}).get("doc_count", 0) or 0
            scv = ((aggs.get(f"sc_{t}") or {}).get("count") or {}).get(
                "value", 0) or 0
            if pop == 0:
                return "all"  # vacuous: empty population
            if scv == 0:
                return "none"
            return "all" if scv >= pop else "partial"

        signed_coverage = {t: _cov(t) for t in ("Income", "Expense", "Transfer")}

        # 2. Recompute + persist via the supported manager flow.
        # Phase 6.2.2: forward transaction_month_coverage so it is
        # persisted into the profile.  None (producer not called) →
        # recompute_capabilities preserves the existing stored value.
        recompute_options: Dict[str, Any] = {
            "signed_coverage": signed_coverage,
            "transaction_month_coverage": transaction_month_coverage,
        }
        if ingestion_id is not None:
            recompute_options["ingestion_id"] = ingestion_id
        mgr.recompute_capabilities(dataset_id, **recompute_options)
        return "ok"
    except Exception as e:  # noqa: BLE001 — report, never fail the ingest
        logger.warning(
            "F-060: capability recomputation failed for dataset %s: %s",
            dataset_id, e, exc_info=True,
        )
        return f"failed: {e}"
    finally:
        if hasattr(client, "close"):
            client.close()


# ---------------------------------------------------------------------------
# Step 3 -- Create staging index
# ---------------------------------------------------------------------------
def _create_staging_index(
    client: Elasticsearch,
    staging: str,
    *,
    allow_subunit: bool = False,
) -> bool:
    """Create the staging index and report whether this process owns it.

    When *allow_subunit* is True the index mapping uses
    :data:`INDEX_MAPPING_SUBUNIT` (``scaled_float`` for monetary fields)
    instead of the default :data:`INDEX_MAPPING` (``long``).

    Returns:
        ``True``  -- this process successfully called ``indices.create`` and
            owns the index.  Safe to delete on cleanup.
        ``False`` -- the index already existed when we tried to create it
            (concurrent run).  This process did **not** create it and
            must never delete it.

    The ownership flag is only set after ``indices.create`` returns
    successfully.  A race between the ``exists`` probe and ``create`` is
    still possible (another process creates the same name in that window),
    but ``indices.create`` will raise ``ResourceAlreadyExistsError`` in that
    case, so the function will return ``False`` and the caller will never
    delete an index it did not create.
    """
    from financial_mcp.es_client import INDEX_MAPPING_SUBUNIT

    es_mapping = INDEX_MAPPING_SUBUNIT if allow_subunit else INDEX_MAPPING

    if client.indices.exists(index=staging):
        logger.warning(
            "Staging index %r already exists -- another ingestion may be in "
            "flight.  Aborting to protect concurrent runs.",
            staging,
        )
        return False

    try:
        client.indices.create(
            index=staging,
            settings=es_mapping["settings"],
            mappings=es_mapping["mappings"],
        )
    except es_exceptions.BadRequestError as exc:
        # ES 8.x raises HTTP 400 (BadRequestError) when the index already
        # exists.  The response body contains a structured error:
        #   { "error": { "type": "resource_already_exists_exception",
        #                 "reason": "index [x] already exists" } }
        # We must only treat this specific error type as an ownership
        # conflict.  Any other 400 error (invalid mapping, malformed
        # request, etc.) must propagate as a genuine failure.
        if _is_resource_already_exists(exc):
            logger.warning(
                "Staging index %r was created by a concurrent run between "
                "probe and create.  This process does NOT own it.",
                staging,
            )
            return False
        # Not an "already exists" error -- re-raise as a genuine failure
        raise

    logger.info("Created staging index %s", staging)
    return True


# ---------------------------------------------------------------------------
# Step 4 -- Bulk ingestion
# ---------------------------------------------------------------------------
def _bulk_ingest(client: Elasticsearch, staging: str,
                 documents: List[Dict[str, Any]], expected: int) -> int:
    """Bulk-index the already-validated *documents* into *staging* and
    return the success count.

    Partial success is never treated as complete: any non-empty ``failed``
    list from :func:`helpers.bulk` raises, and the caller cleans up.
    """
    actions = build_actions(documents, staging)
    success, failed = helpers.bulk(client, actions)
    # ``failed`` is a list of ``{"index": {...error...}}`` dicts from
    # helpers.bulk; it can also be an int in edge cases (ES 8.x changed the
    # return type in some versions), so normalise both forms.
    failed_items = failed if isinstance(failed, list) else [failed] * int(failed)
    if failed_items:
        raise RuntimeError(
            f"bulk ingestion reported {len(failed_items)} failures "
            f"(success={success}). Aborting; staging index will be cleaned up."
        )
    if success != expected:
        raise RuntimeError(
            f"bulk indexed {success} docs, expected {expected}. Aborting."
        )
    return success


# ---------------------------------------------------------------------------
# Step 5 -- Staging verification
# ---------------------------------------------------------------------------
def _verify_staging(client: Elasticsearch, staging: str,
                    expected: int) -> None:
    """Verify the staging index before the alias switch.

    Acceptance conditions (all must hold):

    1. The index exists (``indices.get`` returns metadata for it).
    2. The index state is ``open`` (confirmed via ``cat.indices``;
       a closed index cannot serve queries).
    3. Document count equals *expected*.
    4. A spot-fetch returns exactly one document.
    5. Cluster health for the index: ``status`` is ``green`` or ``yellow``
       and ``unassigned_shards`` is 0.

    When any condition cannot be confirmed the function raises
    :class:`RuntimeError` and the caller cleans up the staging index.

    Note on index state:
        ``client.indices.get()`` returns metadata for both open AND closed
        indexes.  The ``cat.indices`` API exposes a per-index ``state``
        field (``open`` or ``close``) that is not available via
        ``indices.get``.  A closed index will pass the existence check but
        will fail ``count`` and ``search`` calls, so we reject it early
        with a clear error message rather than letting it fail silently.
    """
    client.indices.refresh(index=staging)

    # 1. Index must exist in the cluster (metadata is retrievable).
    metadata = client.indices.get(index=staging)
    if staging not in metadata:
        raise RuntimeError(
            f"staging index {staging!r} not found after creation -- "
            "refusing to activate"
        )

    # 2. Index must be open (a closed index cannot serve queries).
    #    The CAT indices API with format="json" returns a JSON *array* of
    #    index objects.  Each object has:
    #      - "index":  the index name
    #      - "status": "open" or "close"  (this is the index state)
    #      - "health": "green", "yellow", "red", or "unavailable"
    #
    #    Note: the field is called "status" in the JSON response, NOT
    #    "state" (the text/CSV format labels the column "status" too).
    #
    #    Fail-closed policy: ANY response shape we cannot parse with full
    #    confidence is treated as a verification failure.  We never default
    #    an unknown status to "open".
    cat_resp = client.cat.indices(index=staging, format="json")
    # The client returns an ObjectApiResponse; .body is the parsed JSON.
    # For format="json" the body is a *list* of index objects.
    cat_body: Any = getattr(cat_resp, "body", cat_resp)

    if not isinstance(cat_body, list):
        raise RuntimeError(
            f"cat.indices returned an unexpected response type "
            f"({type(cat_body).__name__}, expected list) for index {staging!r} "
            "-- failing closed; refusing to activate"
        )

    # Match entries by the "index" field (the index name).
    # An entry is a dict; malformed entries (non-dict) are rejected.
    matching: List[Dict[str, Any]] = []
    for entry in cat_body:
        if not isinstance(entry, dict):
            raise RuntimeError(
                f"cat.indices returned a malformed entry "
                f"({type(entry).__name__}) in the response for index "
                f"{staging!r} -- failing closed; refusing to activate"
            )
        if entry.get("index") == staging:
            matching.append(entry)

    if len(matching) == 0:
        raise RuntimeError(
            f"cat.indices returned no entry for staging index {staging!r} "
            "-- failing closed; refusing to activate"
        )
    if len(matching) > 1:
        raise RuntimeError(
            f"cat.indices returned {len(matching)} entries matching "
            f"staging index {staging!r} -- duplicate entries; failing "
            "closed; refusing to activate"
        )

    entry = matching[0]
    status = entry.get("status")
    if not isinstance(status, str) or status == "":
        raise RuntimeError(
            f"cat.indices entry for {staging!r} has no 'status' field or it "
            f"is not a string -- failing closed; refusing to activate"
        )
    if status != "open":
        raise RuntimeError(
            f"staging index {staging!r} is in status {status!r} "
            f"(expected 'open') -- refusing to activate a closed index"
        )

    # 3. Document count.
    count = client.count(index=staging)["count"]
    if count != expected:
        raise RuntimeError(
            f"staging count {count} != expected {expected} -- refusing to "
            "activate a partial index"
        )

    # 4. Spot-fetch a representative document to prove the data is queryable.
    sample = client.search(
        index=staging,
        body={"query": {"match_all": {}}, "size": 1},
    ).body
    if len(sample["hits"]["hits"]) < 1:
        raise RuntimeError(
            f"spot-fetch returned 0 docs from {staging!r} -- "
            "refusing to activate an empty index"
        )

    # 5. Cluster health for the specific index.
    health = client.cluster.health(index=staging).body
    status = health.get("status", "unknown")
    unassigned = health.get("unassigned_shards", -1)
    if unassigned != 0:
        raise RuntimeError(
            f"staging index has {unassigned} unassigned shards -- "
            "refusing to activate an unhealthy index"
        )
    if status not in ("green", "yellow"):
        raise RuntimeError(
            f"staging index cluster health status is {status!r} "
            f"(expected green or yellow) -- refusing to activate"
        )

    logger.info("Staging index %s verified (%d docs, state=open)", staging, expected)


# ---------------------------------------------------------------------------
# Step 6 -- Atomic alias switch
# ---------------------------------------------------------------------------
def _atomic_alias_switch(
    client: Elasticsearch,
    staging: str,
    *,
    alias: str = ES_INDEX,
) -> SwitchOutcome:
    """Attempt to switch the alias to *staging*.

    The complete check-then-update sequence is executed while holding the
    cross-process alias transition lock:

    1. Read the current alias target (``previous_active``).
       - If this raises (transient API error or multi-target RuntimeError),
         no update was attempted: returns ``state="not_attempted"``.
    2. Build the ``update_aliases`` actions.
    3. Call ``update_aliases``.
       - If this raises (any exception), the update did not complete:
         returns ``state="update_failed"``.
    4. Re-read the alias target and verify it now points to *staging*.
       - If it doesn't, the alias state is ambiguous:
         returns ``state="postcondition_failed"``.
       - If it does, the switch is confirmed:
         returns ``state="confirmed"``.

    The postcondition check is done *inside* the lock so that a concurrent
    process cannot change the alias between our update and our verification.

    ``remove`` and ``add`` are bundled into one request so Elasticsearch
    applies them atomically.  If the previous active index is the legacy
    concrete index, it is left in place -- the alias is removed from it but
    the index itself is not deleted.

    Note on lock scope:
        This is a *local file lock* that coordinates cooperating processes
        on the **same host** only.  It does NOT provide multi-host safety;
        a cluster spanning multiple machines would require a distributed
        lock (e.g. an ES-based mutex) which is out of scope for this
        single-node deployment.
    """
    with _alias_transition_lock(alias):
        # 1. Read current alias target while holding the lock.
        try:
            previous_active = _resolve_alias_target(client, alias)
        except Exception as exc:
            logger.warning(
                "Pre-switch alias read failed: %s -- update not attempted", exc,
            )
            return SwitchOutcome(
                state="not_attempted",
                previous_active=None,
                detail=str(exc),
            )

        # 2. Build the update actions
        actions: List[Dict[str, Any]] = []
        if previous_active:
            actions.append(
                {"remove": {"index": previous_active, "alias": alias}}
            )
        actions.append({"add": {"index": staging, "alias": alias}})

        # 3. Execute the atomic alias update
        try:
            client.indices.update_aliases(actions=actions)
        except Exception as exc:
            if _is_definitive_es_rejection(exc):
                # 400/403/404: the server explicitly rejected the request —
                # the update was NOT applied.  Safe to treat as a clean failure.
                logger.error(
                    "update_aliases definitively rejected: %s: %s",
                    type(exc).__name__, exc,
                )
                return SwitchOutcome(
                    state="update_failed",
                    previous_active=previous_active,
                    detail=f"definitive rejection: {exc}",
                )
            # 408, 429, 5xx ApiError, transport error, connection reset, or
            # non-ES exception: the request MAY have been applied
            # server-side.  We cannot confirm, so the staging index must
            # NOT be auto-deleted.
            logger.error(
                "update_aliases outcome UNKNOWN: %s: %s -- the request may "
                "have been applied before the client received the error. "
                "Staging index will be PRESERVED; inspect the alias manually.",
                type(exc).__name__, exc,
            )
            return SwitchOutcome(
                state="update_outcome_unknown",
                previous_active=previous_active,
                detail=f"outcome unknown: {type(exc).__name__}: {exc}",
            )

        # 4. Postcondition: verify the alias now targets staging
        try:
            post_target = _resolve_alias_target(client, alias)
        except Exception as exc:
            # Transient API error during the postcondition read:
            # we know update_aliases succeeded but cannot confirm the
            # alias state -- treat as ambiguous, do NOT auto-delete staging.
            logger.warning(
                "Post-switch alias re-read failed: %s -- alias state ambiguous",
                exc,
            )
            return SwitchOutcome(
                state="postcondition_failed",
                previous_active=previous_active,
                detail=f"postcondition read raised {type(exc).__name__}: {exc}",
            )

        if post_target != staging:
            logger.warning(
                "Post-switch verification failed: alias %r targets %r, "
                "expected %r -- alias state ambiguous",
                alias, post_target, staging,
            )
            return SwitchOutcome(
                state="postcondition_failed",
                previous_active=previous_active,
                detail=(
                    f"alias {alias!r} targets {post_target!r}, "
                    f"expected {staging!r}"
                ),
            )

    logger.info(
        "Alias %s switched: %s -> %s",
        alias, previous_active or "(none)", staging,
    )
    return SwitchOutcome(
        state="confirmed",
        previous_active=previous_active,
    )


# ---------------------------------------------------------------------------
# Step 7 -- Final verification
# ---------------------------------------------------------------------------
def _final_verify(
    client: Elasticsearch,
    staging: str,
    expected: int,
    alias: str = ES_INDEX,
) -> None:
    target = _resolve_alias_target(client, alias)
    if target != staging:
        raise RuntimeError(
            f"post-switch alias target is {target!r}, expected {staging!r}"
        )
    count = client.count(index=alias)["count"]
    if count != expected:
        raise RuntimeError(
            f"alias count {count} != expected {expected} after switch"
        )


# ---------------------------------------------------------------------------
# Top-level orchestration
# ---------------------------------------------------------------------------
def run_ingest(
    data_path: str = DATA_FILE_PATH,
    *,
    dataset_id: Optional[str] = None,
    allow_subunit: Optional[bool] = None,
    transaction_month_coverage: Optional[List[str]] = None,
    ingestion_id: Optional[str] = None,
    mapping_persistence: Optional[str] = None,
    previous_state: Optional[IngestionStartSnapshot] = None,
) -> IngestResult:
    """Execute the full staging ingestion workflow.

    When *allow_subunit* is True the staging index is created with
    :data:`INDEX_MAPPING_SUBUNIT` (``scaled_float`` for monetary fields)
    instead of the default ``long`` mapping, so sub-unit Decimal values
    such as ``15907.28`` are stored and aggregated with full precision.

    The synchronous Elasticsearch client is always closed in a ``finally``
    block, on both success and failure.  No index or alias is modified on
    the failure path.

    When *dataset_id* is given the run targets the dataset-specific alias
    (``financial-{id}-active``) and dataset-scoped index prefix, and every
    document is validated against the dataset's configured currency via
    :func:`validate_dataset_doc`.  Without a dataset the legacy global
    alias + ``validate_transaction`` path runs unchanged.

    .. note::
       The dataset-less (global alias) write path is intentional legacy
       compatibility for single-dataset deployments that have not yet
       registered their data via
       :class:`~financial_mcp.datasets.manager.DatasetManager`.  It is
       preserved so existing global-alias queries keep working.  The
       supported multi-dataset path always passes *dataset_id*; the
       dataset-less write is deprecated for new datasets — call
       :func:`ingest_dataset_csv` (or :func:`run_ingest` with an explicit
       *dataset_id*) once a dataset record exists.  The write guard lives
       in the CLI :func:`main` and :func:`ingest_dataset_csv`, not here,
       so programmatic callers that intentionally use the legacy path are
       unaffected.

    Configuration precedence (F-058): when *dataset_id* is given, the
    dataset's persisted configuration (currency, allow_subunit) is
    authoritative.  An explicit *allow_subunit* argument that disagrees
    with the persisted value is rejected with :class:`ConfigMismatchError`
    before Elasticsearch is touched — deliberately updating the dataset
    record via the ``update_dataset`` tool is the only supported way to
    change the mapping; SQLite metadata and the ES mapping can never
    silently diverge.  The resolution is reported in
    :attr:`IngestResult.config_resolution`.

    Capability lifecycle (F-060): after the alias switch and final
    verification succeed, :func:`recompute_capabilities` is run once
    against the newly active alias and its outcome is reported in
    :attr:`IngestResult.capability_recomputation`.  A failure here does
    not roll back the ingestion; the result carries both outcomes.

    Metadata persistence (F-060.1): on the same confirmed path, the
    dataset's active metadata (``active_index``, ``active_alias``,
    ``document_count``, ``last_ingested_at``) is persisted exactly once
    via ``mark_active`` — the single authoritative write every ingestion
    entrypoint reaches.  Failed preflight, uncertain alias-switch
    outcomes, and post-switch verification failures never mark the
    dataset active; the outcome is reported in
    :attr:`IngestResult.metadata_persistence`.

    Phase 6.3 lifecycle ownership: with *dataset_id*, run_ingest owns
    the full ingestion lifecycle — a guarded transition to INGESTING
    plus a durable ``in_progress`` ingestion record (via
    :meth:`DatasetManager.start_ingestion`, or the caller-passed
    *ingestion_id* when ``ingest_dataset_csv`` already opened it), the
    staging name persisted on the record before any bulk write, and a
    terminal resolution on every path: SUCCESS closes the record and
    conditionally activates the dataset; unambiguous failures close the
    record and restore the previous ACTIVE state (B.5) or transition to
    FAILED; ambiguous switch outcomes stay INGESTING with an open record
    so :meth:`DatasetManager.reconcile_stuck_ingestions` can resolve
    them against the live alias (C.3/C.7).
    """
    from financial_mcp.datasets.manager import DatasetNotFound

    result = IngestResult()
    # Phase 6.2.4 (Defect A): the caller's producer value is authoritative
    # for the recomputation below.  Set it on the result up-front so
    # ``_run_capability_recomputation`` sees it *before* the profile is
    # persisted — never rely on an assignment after the return.
    result.transaction_month_coverage = transaction_month_coverage
    dataset_currency = ""
    if dataset_id:
        # F-058: resolve the authoritative persisted configuration before
        # touching Elasticsearch; unknown dataset IDs fail here, pre-ES.
        mgr = _dataset_manager()
        try:
            ds = mgr.get_dataset(dataset_id)
        except DatasetNotFound:
            result.error = (
                f"unknown dataset_id {dataset_id!r} — "
                "rejected before Elasticsearch"
            )
            logger.error(result.error)
            return result
        dataset_currency = ds.currency
        explicit = allow_subunit is not None
        if explicit and allow_subunit is not ds.allow_subunit:
            result.error = (
                f"allow_subunit mismatch: persisted={ds.allow_subunit} "
                f"but caller passed {allow_subunit!r} for dataset "
                f"{dataset_id!r} — rejected; update the dataset record "
                "(update_dataset tool) first, then re-ingest"
            )
            logger.error(result.error)
            return result
        if not explicit:
            allow_subunit = ds.allow_subunit
        result.config_resolution = {
            "currency": dataset_currency,
            "allow_subunit": allow_subunit,
            "source": "explicit" if explicit else "persisted",
        }
        alias = dataset_alias(dataset_id)
        prefix = dataset_index_prefix(dataset_id)

        # --- Phase 6.3 (B/C): guarded lifecycle begin -------------------
        # run_ingest is the single chokepoint that owns the ingestion
        # lifecycle.  ingest_dataset_csv may pass an already-open
        # *ingestion_id* (it opens the record before conversion so pre-ES
        # failures are durable too); the JSON path opens it here.
        if ingestion_id is None:
            ingestion_id, start_err, previous_state = mgr.start_ingestion(
                dataset_id,
                source_filename=os.path.basename(data_path),
                with_snapshot=True,
            )
            if ingestion_id is None:
                # Concurrent attempt won, or the state machine refuses the
                # transition — no ES state was touched, nothing to record.
                result.error = f"ingestion start rejected: {start_err}"
                logger.error(result.error)
                return result
        else:
            # CSV opens the attempt before conversion. Rehydrate its
            # transactionally captured recovery intent instead of trusting
            # the Dataset object read above.
            previous_state = mgr.get_ingestion_start_snapshot(ingestion_id)
        result.ingestion_id = ingestion_id

        def _finalize_failure(error_msg: str) -> None:
            """Close the attempt as FAILED (record + dataset status).

            Only ever called when the alias switch was NOT confirmed, so
            the previous ACTIVE state is restored (B.5) or the dataset
            transitions INGESTING -> FAILED (first ingest)."""
            try:
                outcome = _dataset_manager().finish_ingestion_failure(
                    dataset_id,
                    ingestion_id or "",
                    error_msg,
                    previous_state=previous_state,
                )
                result.metadata_persistence = outcome
            except Exception as exc:  # noqa: BLE001
                result.metadata_persistence = f"failed: {exc}"
    else:
        alias, prefix = ES_INDEX, None  # type: ignore[assignment]
        if allow_subunit is None:
            allow_subunit = False

    assert allow_subunit is not None  # narrowed above

    # --- Step 1: Preflight ---
    # Read and validate the dataset exactly once; the same in-memory list
    # is reused for the bulk index so the file is never read a second
    # time (avoids the TOCTOU window where the file changes between
    # preflight and bulk, and saves the redundant validation pass).
    documents: List[Dict[str, Any]] = []
    try:
        if dataset_id:
            if allow_subunit:
                # Sub-unit datasets carry float/Decimal monetary values that
                # the strict legacy validator rejects; validate with the
                # dataset-aware flexible validator in-memory.
                with open(data_path, "r", encoding="utf-8") as _f:
                    _raw = json.load(_f)
                documents = _load_dataset_documents_from_payload(
                    json.dumps(_raw, default=str),
                    dataset_id,
                    currency=dataset_currency,
                    allow_subunit=True,
                )
            else:
                documents = _load_dataset_documents(data_path, dataset_id)
        else:
            documents = load_validated_documents(data_path)
        result.expected_docs = len(documents)
        result.stages.append("preflight")
        logger.info("Preflight OK: %d docs ready", result.expected_docs)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        result.error = f"preflight failed: {exc}"
        logger.error(result.error)
        if dataset_id and ingestion_id:
            _finalize_failure(result.error)
        return result

    client: Optional[Elasticsearch] = create_es_client()
    if client is None:
        result.error = "could not connect to Elasticsearch"
        logger.error(result.error)
        if dataset_id and ingestion_id:
            _finalize_failure(result.error)
        return result

    staging = ""
    switch_succeeded = False
    owns_staging = False
    try:
        # --- Step 2: Connect + probe state ---
        # Read the current alias target for the name-collision check.
        # The authoritative previous-target value for result.previous_active
        # is set later, from the lock-protected read in Step 6.
        existing = _existing_index_names(client)

        # --- Step 3: Create staging index ---
        # owns_staging is True only when THIS process successfully called
        # indices.create.  If the index already existed (concurrent run),
        # owns_staging stays False and we will never delete it.
        if prefix:
            staging = generate_physical_index_name(existing, prefix=prefix)
        else:
            staging = generate_physical_index_name(existing)
        owns_staging = _create_staging_index(client, staging, allow_subunit=allow_subunit)
        if not owns_staging:
            raise RuntimeError(
                f"staging index {staging!r} already existed -- concurrent "
                "run detected; aborting to protect both runs"
            )
        result.staging_index = staging
        result.stages.append("create_staging")
        # Phase 6.3 (C.1/C.2): persist the staging name on the durable
        # record BEFORE any bulk write or alias change, so a crash
        # mid-ingestion leaves enough intent to identify the orphaned
        # staging index during recovery.
        #
        # Phase 6.3.1 (P0): this persistence is a PRECONDITION for the
        # bulk write, not a best-effort side note.  Both failure modes
        # abort the run before the first bulk write or alias switch:
        #   - a raised repository exception (``note_staging_index`` throws)
        #   - a False return (the record was not in_progress / not found)
        # Without a durable staging name the record cannot drive recovery,
        # so proceeding would recreate the very gap this phase closes.
        if dataset_id and ingestion_id:
            staging_persisted = False
            staging_error = ""
            try:
                staging_persisted = bool(
                    _dataset_manager().note_staging_index(ingestion_id, staging)
                )
            except Exception as exc:  # noqa: BLE001
                staging_error = f"{type(exc).__name__}: {exc}"
                logger.error(
                    "Phase 6.3.1: could not persist staging index on record "
                    "%s: %s", ingestion_id, staging_error,
                )
            if not staging_persisted:
                detail = staging_error or (
                    "note_staging_index returned False (record is not "
                    "in_progress or does not exist)"
                )
                raise RuntimeError(
                    f"staging metadata persistence failed for ingestion "
                    f"{ingestion_id!r}: {detail}; aborting before bulk "
                    f"ingestion and alias switching"
                )

        # --- Step 4: Bulk ingest ---
        indexed = _bulk_ingest(client, staging, documents, result.expected_docs)
        result.indexed_docs = indexed
        result.stages.append("bulk_ingest")

        # --- Step 5: Verify staging ---
        _verify_staging(client, staging, result.expected_docs)
        result.stages.append("verify_staging")

        # --- Step 6: Atomic alias switch ---
        # _atomic_alias_switch does the full critical section under the
        # lock: read previous target, update, and verify postcondition.
        # It returns a SwitchOutcome; run_ingest branches on outcome.state.
        outcome = _atomic_alias_switch(client, staging, alias=alias)
        result.previous_active = outcome.previous_active
        previous = outcome.previous_active

        if outcome.state == "confirmed":
            switch_succeeded = True
            result.stages.append("alias_switch")
            result.previous_index_kept = True

            # --- Step 7: Final verification ---
            _final_verify(client, staging, result.expected_docs, alias=alias)
            result.stages.append("final_verify")
            result.success = True
            logger.info(
                "Ingestion complete: alias %s -> %s (%d docs; previous=%s kept=%s)",
                alias, staging, result.indexed_docs,
                previous or "(none)", result.previous_index_kept,
            )
            # F-060.1 / Phase 6.3 (C.4-C.6): persist the authoritative
            # active metadata exactly once, only when the switch is
            # confirmed AND final verification passed.  Uncertain outcomes
            # (update_outcome_unknown / postcondition_failed) fall through
            # to the error path below and must NOT mark the dataset active.
            # Saga ordering: the ingestion record is completed FIRST. CSV
            # mapping runs defer activation until capability recomputation
            # finishes, keeping the mapping guard for the entire lifecycle.
            if dataset_id and ingestion_id:
                mapping_is_locked = mapping_persistence in (
                    "persisted", "refreshed_auto", "preserved_manual",
                )
                try:
                    result.metadata_persistence = (
                        _dataset_manager().finish_ingestion_success(
                            dataset_id,
                            ingestion_id,
                            active_index=staging,
                            active_alias=alias,
                            doc_count=result.indexed_docs,
                            defer_activation=mapping_is_locked,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "F-060.1: metadata persistence failed for dataset "
                        "%s: %s", dataset_id, exc,
                    )
                    result.metadata_persistence = f"failed: {exc}"
                # F-060: authoritative automatic capability update, once,
                # after the alias switch + final verification against the
                # newly active alias (never the unverified staging index).
                # The recomputation re-reads the freshly persisted
                # active_alias via _dataset_manager(), so it queries the
                # correct alias even for first-time ingestion.
                #
                # Phase 6.3.2: a failed/absent mapping write means the
                # stored mapping is stale or empty — recomputing against
                # it would silently describe the old schema.  Skip the
                # recomputation and report the inconsistency; the ES
                # ingestion outcome (success/indexed_docs/alias) stands.
                if mapping_persistence is not None and (
                    mapping_persistence.startswith("failed:")
                    or mapping_persistence == "not_found"
                ):
                    result.capability_recomputation = (
                        "skipped: mapping persistence failed "
                        f"({mapping_persistence})"
                    )
                else:
                    result.capability_recomputation = (
                        _run_capability_recomputation(
                            dataset_id,
                            transaction_month_coverage=(
                                result.transaction_month_coverage
                            ),
                            ingestion_id=(
                                ingestion_id if mapping_is_locked else None
                            ),
                        )
                    )
                if mapping_is_locked and result.capability_recomputation == "ok":
                    capability_state = (
                        _dataset_manager().repo.ingestion_capability_status(
                            ingestion_id
                        )
                    )
                    if capability_state != "completed":
                        result.capability_recomputation = (
                            "failed: capability recomputation returned without "
                            "durably completing its ingestion state"
                        )
                if mapping_is_locked and result.capability_recomputation != "ok":
                    capability_error = result.capability_recomputation
                    _dataset_manager().fail_capability_recomputation(
                        ingestion_id, capability_error,
                    )
                    if result.metadata_persistence == "ok":
                        result.metadata_persistence = (
                            "pending: capability recomputation did not complete; "
                            "dataset remains INGESTING for operator recovery"
                        )
                if mapping_is_locked and result.metadata_persistence == "ok":
                    result.metadata_persistence = (
                        _dataset_manager().activate_after_capability_recomputation(
                            dataset_id,
                            ingestion_id=ingestion_id,
                            active_index=staging,
                            active_alias=alias,
                            doc_count=result.indexed_docs,
                        )
                    )
                # Phase 6.3.2: "consistent" requires the dataset metadata
                # write to have succeeded AND the capability recomputation
                # to have run successfully.  A skipped recomputation (e.g.
                # mapping persistence failed) is inconsistent.
                result.metadata_consistency = (
                    "consistent"
                    if result.metadata_persistence == "ok"
                    and result.capability_recomputation == "ok"
                    else "inconsistent"
                )
            return result

        # outcome.state is one of: "not_attempted", "update_failed",
        # "update_outcome_unknown", "postcondition_failed"  -- switch was
        # NOT confirmed.
        #
        #   not_attempted:
        #     The alias read failed before update_aliases was ever called.
        #     The staging index was never referenced by the alias.
        #     Safe to delete the staging index we own.
        #   update_failed:
        #     update_aliases raised a DEFINITIVE Elasticsearch rejection
        #     (HTTP 400, 403, or 404 from the server).  The update was
        #     NOT applied.  Safe to delete the staging index we own.
        #   update_outcome_unknown:
        #     update_aliases raised an AMBIGUOUS exception: HTTP 408
        #     (timeout), HTTP 429 (rate limit), any 5xx ApiError, a
        #     TRANSPORT error (connection reset, SSL error), or a
        #     non-ES exception.  The request MAY have reached the
        #     server and been applied.  The alias may now target the
        #     staging index.  We must NOT delete it.
        #   postcondition_failed:
        #     update_aliases succeeded but the postcondition read showed a
        #     target other than staging (or the read itself raised).
        #     The alias may or may not point to staging.  We must NOT
        #     delete it.
        can_cleanup_staging = outcome.state in ("not_attempted", "update_failed")

        if can_cleanup_staging and owns_staging and staging and staging != LEGACY_ES_INDEX:
            _safe_delete(client, staging, is_own_staging=True)
            logger.info(
                "Cleaned up staging index %s; active alias untouched",
                staging,
            )
        else:
            logger.info(
                "NOT deleting staging index %s -- alias state is ambiguous "
                "(outcome=%s); the index may be referenced by the alias. "
                "Inspect manually before deleting.",
                staging or "(not created)", outcome.state,
            )

        preserved_reason = {
            "update_outcome_unknown": (
                "update outcome unknown -- transport error; the request "
                "may have been applied server-side"
            ),
            "postcondition_failed": (
                "alias state ambiguous -- postcondition check failed"
            ),
        }.get(outcome.state, "state unknown")

        result.error = (
            f"alias switch state={outcome.state} "
            f"(previous={previous!r}, detail={outcome.detail!r}). "
            f"Staging index {staging!r} "
            f"{'deleted' if can_cleanup_staging else f'PRESERVED ({preserved_reason})'}; "
            f"previous index {previous!r} preserved. "
            f"Inspect the alias before deleting the staging index. "
            f"Use rollback_alias() to restore the alias if needed."
        )
        result.previous_index_kept = True
        logger.error(result.error)

        if dataset_id and ingestion_id:
            if can_cleanup_staging:
                # Definitive rejection: the alias was never updated
                # server-side, so the attempt unambiguously failed.
                _finalize_failure(result.error)
            else:
                # Phase 6.3 (C.3): ambiguous outcome — deliberately left
                # INGESTING with an open record; reconcile_stuck_ingestions
                # resolves it against the live alias (never stale SQLite).
                result.metadata_persistence = (
                    f"left for recovery: alias switch outcome "
                    f"{outcome.state!r} is ambiguous; run the "
                    f"reconcile_ingestions tool to resolve"
                )
        return result
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        logger.exception("Ingestion aborted")

        if switch_succeeded:
            # The alias switch has already been confirmed (state="confirmed"),
            # so both the previous and new indexes exist.
            # We do NOT delete either one.
            result.previous_index_kept = True
            try:
                current = _resolve_alias_target(client, alias)
            except Exception:
                current = None

            if current != staging:
                result.error = (
                    f"{result.error} -- alias {alias!r} targets "
                    f"{current!r}, not the staging index {staging!r}. "
                    f"Use rollback_alias() to restore the previous index "
                    f"if needed. Both indexes are preserved."
                )
            else:
                result.error = (
                    f"{result.error} -- alias {alias!r} still targets "
                    f"the new staging index {staging!r}. To roll back, run "
                    f"rollback_alias() with previous_index="
                    f"{previous!r}. Both indexes are preserved; no automatic "
                    f"deletion is performed."
                )
            logger.error(
                "Post-switch verification failed; alias targets %r. "
                "Previous index %s is preserved for rollback.",
                current, previous or "(none)",
            )
            if dataset_id and ingestion_id:
                # Phase 6.3 (C.11): the switch itself was confirmed but the
                # run failed after it (e.g. final verification).  The alias
                # moved, so the previous state must NOT be blindly restored
                # — the attempt stays INGESTING + open for recovery to
                # resolve against the live alias.
                result.metadata_persistence = (
                    "left for recovery: confirmed switch followed by a "
                    "post-switch failure; both indexes preserved; run the "
                    "reconcile_ingestions tool to resolve"
                )
        else:
            # Failure BEFORE the alias switch (preflight, create, bulk,
            # verify_staging, or the switch attempt itself failed before
            # update was confirmed).  Clean up the staging index only when
            # this process owns it AND the alias state is unambiguous.
            result.previous_index_kept = True
            if owns_staging and staging and staging != LEGACY_ES_INDEX:
                _safe_delete(client, staging, is_own_staging=True)
                logger.info(
                    "Cleaned up staging index %s; active alias untouched",
                    staging,
                )
            else:
                logger.info(
                    "Not deleting staging index %s -- not owned by this "
                    "process (concurrent run or creation failure)",
                    staging or "(not created)",
                )
            if dataset_id and ingestion_id:
                # Unambiguous pre-switch failure — close the attempt and
                # restore the previous ACTIVE state (B.5) or mark FAILED.
                _finalize_failure(result.error)
        return result
    finally:
        client.close()


def rollback_alias(
    client: Elasticsearch,
    new_index: str,
    previous_index: Optional[str],
    *,
    alias: str = ES_INDEX,
) -> None:
    """Atomically move a dataset alias back to *previous_index*
    after a failed ingestion.

    Precondition checks (all must pass before the alias is moved):

    1. ``previous_index`` is not ``None`` (there is something to restore).
    2. ``new_index`` and ``previous_index`` are different (no-op guard).
    3. Both physical indexes exist in the cluster.
    4. The alias currently targets ``new_index`` (the expected state).

    Postcondition:

    - The alias targets ``previous_index`` after the atomic switch.
    - Neither physical index is ever deleted.

    Args:
        client: A connected Elasticsearch client.
        new_index: The staging index that the alias currently (or
            incorrectly) points to.
        previous_index: The physical index to restore the alias to, or
            ``None`` if there was no previous index (first ingestion).

    Raises:
        RuntimeError: when any precondition check fails, when
            *previous_index* is ``None``, or the rollback operation fails.
    """
    # --- Precondition 1: must have a previous index to restore to ---
    if previous_index is None:
        raise RuntimeError(
            "No previous index to roll back to -- this was the first "
            "ingestion. The alias currently targets the new index; "
            "verify it before deleting."
        )

    # --- Precondition 2: new and previous must differ (no-op guard) ---
    if new_index == previous_index:
        raise RuntimeError(
            f"new_index and previous_index are both {new_index!r} -- "
            "nothing to roll back; alias already targets the correct index."
        )

    # --- Precondition 3–5 under cross-process lock ---
    # The lock serialises the check-then-update window so that two
    # concurrent rollback_alias calls (or a rollback racing with
    # _atomic_alias_switch) cannot both succeed in moving the alias.
    with _alias_transition_lock(alias):
        # --- Precondition 3: both indexes must exist ---
        existing = _existing_index_names(client)
        if new_index not in existing:
            raise RuntimeError(
                f"new_index {new_index!r} does not exist in the cluster -- "
                "cannot roll back to a missing index. "
                "The alias may have already been rolled back or the index was deleted."
            )
        if previous_index not in existing:
            raise RuntimeError(
                f"previous_index {previous_index!r} does not exist in the cluster -- "
                "cannot restore the alias to a missing index. "
                "Create the index manually or use a different rollback target."
            )

        # --- Precondition 4: alias must currently target new_index ---
        current_target = _resolve_alias_target(client, alias)
        if current_target != new_index:
            raise RuntimeError(
                f"Alias {alias!r} currently targets {current_target!r}, "
                f"not the expected {new_index!r}.  Refusing to roll back in an "
                "unexpected state -- inspect the alias manually before proceeding."
            )

        # --- Execute the atomic alias move ---
        actions: List[Dict[str, Any]] = [
            {"remove": {"index": new_index, "alias": alias}},
            {"add": {"index": previous_index, "alias": alias}},
        ]
        client.indices.update_aliases(actions=actions)

        # --- Postcondition: verify the alias now targets previous_index ---
        post_target = _resolve_alias_target(client, alias)
        if post_target != previous_index:
            raise RuntimeError(
                f"Post-rollback verification failed: alias {alias!r} targets "
                f"{post_target!r}, expected {previous_index!r}. "
                "Both indexes are preserved; investigate manually."
            )

    logger.info(
        "Rollback: alias %s moved back to %s (new index %s preserved)",
        alias, previous_index, new_index,
    )


def _safe_delete(client: Elasticsearch, index: str,
                 is_own_staging: bool = True) -> None:
    """Delete a newly-created staging index if it still exists.

    Only called on the specific index *this* run created (the caller
    passes ``is_own_staging=True`` for that case).  A concurrent run that
    created an index with the same name *after* our probe is protected by
    the ``_create_staging_index`` exists-check; this function never deletes
    an index it did not create.

    A deletion failure is logged but not re-raised: the purpose is cleanup
    of a *newly-created* staging index, and a stale empty index is far less
    dangerous than an unhandled exception here.
    """
    if not is_own_staging:
        logger.warning(
            "Refusing to delete %s: not this run's staging index", index,
        )
        return
    try:
        if client.indices.exists(index=index):
            client.indices.delete(index=index)
    except es_exceptions.NotFoundError:
        pass
    except Exception:
        logger.exception(
            "Could not clean up staging index %s -- leaving it in place",
            index,
        )


def _load_dataset_documents(
    filepath: str,
    dataset_id: str,
) -> List[Dict[str, Any]]:
    """Load and validate JSON documents for a specific dataset.

    Uses the dataset-aware validator which permits open category labels,
    nullable source_account for income rows, and requires the dataset's
    configured currency.  The caller must have resolved the dataset's
    currency setting and embedded it into each document before calling
    here — this function reads the JSON array and validates every record
    with :func:`validate_dataset_doc`.
    """
    with open(filepath, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise ValueError("JSON root must be a list of transactions")
    if not data:
        raise ValueError("Transaction dataset is empty")

    seen_ids = set()
    validated: List[Dict[str, Any]] = []
    for row_number, doc in enumerate(data, start=1):
        if not isinstance(doc, dict):
            raise ValueError(f"Invalid transaction at row {row_number}: expected object")
        currency = doc.get("currency", "")
        try:
            validate_dataset_doc(doc, currency=currency)
        except ValueError as exc:
            raise ValueError(f"Validation failed at row {row_number}: {exc}") from exc
        tid = doc["transaction_id"]
        if tid in seen_ids:
            raise ValueError(f"Duplicate transaction_id: {tid}")
        seen_ids.add(tid)
        validated.append(doc)
    return validated


# ---------------------------------------------------------------------------
# Dataset-aware CSV ingestion entry point
# ---------------------------------------------------------------------------
def _payload_docs(docs):
    """Return payload docs with provenance keys stripped (list, JSON-safe)."""
    return [
        {k: v for k, v in doc.items() if not k.startswith("_")}
        for doc in docs
    ]


def _serialize_payload_docs(docs: List[Dict[str, Any]]) -> str:
    """Encode the temporary ingestion payload without converting Decimal to float."""
    def decimal_as_text(value: Any) -> str:
        from decimal import Decimal

        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ValueError("non-finite monetary value cannot be serialized")
            return str(value)
        raise TypeError(
            f"Object of type {type(value).__name__} is not JSON serializable"
        )

    return json.dumps(
        _payload_docs(docs), ensure_ascii=False, default=decimal_as_text,
    )


def _load_dataset_documents_from_payload(
    payload: str,
    dataset_id: str,
    *,
    currency: str = "",
    allow_subunit: bool = False,
) -> List[Dict[str, Any]]:
    """Validate a JSON payload in-memory with the dataset-aware flexible
    validator.  No temp file is written; the payload is parsed and each doc
    is checked with :func:`validate_flexible_doc`, which — unlike the strict
    legacy :func:`validate_dataset_doc` — accepts float/Decimal monetary
    values used by the sub-unit path."""
    import json as _json2
    from financial_mcp.es_client import validate_flexible_doc

    docs = _json2.loads(payload)
    if not isinstance(docs, list):
        raise ValueError("JSON root must be a list of transactions")
    if not docs:
        raise ValueError("Transaction dataset is empty")

    seen: set = set()
    out: List[Dict[str, Any]] = []
    for row_number, doc in enumerate(docs, start=1):
        if not isinstance(doc, dict):
            raise ValueError(
                f"Invalid transaction at row {row_number}: expected object"
            )
        doc_clean = {k: v for k, v in doc.items() if not k.startswith("_")}
        if allow_subunit:
            # Decimal values cross this temporary JSON boundary as strings;
            # restore them exactly before validation and Elasticsearch bulk
            # serialization instead of passing through binary float.
            from decimal import Decimal, InvalidOperation

            for field in ("amount", "signed_amount"):
                value = doc_clean.get(field)
                if isinstance(value, str):
                    try:
                        parsed = Decimal(value)
                    except InvalidOperation:
                        raise ValueError(
                            f"Validation failed at row {row_number}: "
                            f"invalid monetary value in {field}"
                        ) from None
                    if not parsed.is_finite():
                        raise ValueError(
                            f"Validation failed at row {row_number}: "
                            f"non-finite monetary value in {field}"
                        )
                    doc_clean[field] = parsed
        try:
            validate_flexible_doc(
                doc_clean,
                currency=currency,
                allow_subunit=allow_subunit,
            )
        except ValueError as exc:
            raise ValueError(
                f"Validation failed at row {row_number}: {exc}"
            ) from exc
        tid = doc["transaction_id"]
        if tid in seen:
            raise ValueError(f"Duplicate transaction_id: {tid}")
        seen.add(tid)
        out.append(doc_clean)
    return out



def _persist_resolved_mapping(
    dataset_id: str,
    mapping: "Any",
    hints: Dict[str, str],
    mapping_source: str,
) -> str:
    """Persist the resolved column mapping + value-type hints (Phase 6.3.1
    P1, ownership-aware since Phase 6.3.3).

    Policy ``ownership``: ownership is the stored mapping's ``auto`` flag,
    decided atomically inside the repository's SQLite transaction:

    - empty stored mapping → ``"persisted"``;
    - stored automatic mapping (``auto: true``) → replaced by the newly
      resolved mapping → ``"refreshed_auto"``;
    - stored manual mapping (``auto: false``) → never overwritten →
      ``"preserved_manual"``.

    ``value_type_hints`` are filled when still empty even when a manual
    mapping is preserved.

    Returns ``"persisted"``, ``"refreshed_auto"``, ``"preserved_manual"``,
    ``"not_found"``, or ``"failed: <reason>"``.  Never raises: the ingest
    proceeds with the in-memory mapping regardless, and ``run_ingest``
    gates capability recomputation on the returned policy.
    """
    try:
        if not dataset_id:
            return "not_found"
        to_dict = getattr(mapping, "to_dict", None)
        if callable(to_dict):
            mapping_dict = to_dict()
        else:
            mapping_dict = {
                "source_to_canonical": dict(
                    getattr(mapping, "source_to_canonical", {}) or {}
                ),
                "canonical_to_source": dict(
                    getattr(mapping, "canonical_to_source", {}) or {}
                ),
                "issues": [],
                "auto": bool(getattr(mapping, "auto", False)),
            }
        if not mapping_dict.get("canonical_to_source"):
            return "not_found"
        policy = _dataset_manager().repo.persist_resolved_mapping(
            dataset_id, mapping_dict, hints or None,
        )
        logger.info(
            "Phase 6.3.1: resolved mapping (%s) for dataset %s: %s",
            mapping_source, dataset_id, policy,
        )
        return policy
    except Exception as _exc:  # noqa: BLE001
        logger.warning(
            "F4/Phase 6.3.1: could not persist resolved mapping + "
            "value_type_hints for dataset %s: %s",
            dataset_id, _exc,
        )
        return f"failed: {_exc}"


def ingest_dataset_csv(
    csv_path: str,
    dataset_id: str,
    *,
    mapping: "Any" = None,
    currency: Optional[str] = None,
    allow_subunit: Optional[bool] = None,
    delimiter: str = "",
    file_hash: str = "",
    source_filename: Optional[str] = None,
    value_type_hints: Optional[Dict[str, str]] = None,
) -> IngestResult:
    """Full pipeline: CSV → profile → map → normalize → ingest.

    When *mapping* is not provided, the source file is profiled and an
    automatic mapping is derived.  If the automatic mapping has unresolved
    issues (ambiguous or missing required columns), a
    :class:`MappingRequired` exception is raised with the issues listed;
    the caller must resolve them and retry with an explicit mapping.

    Args:
        csv_path: Path to the source CSV file.
        dataset_id: Permanent dataset ID — used for the ES alias, index
            prefix, and generated transaction IDs.
        mapping: Optional pre-resolved :class:`ColumnMapping`.
        currency: The dataset's configured currency code.  F-058: when
            non-empty this must match the persisted dataset currency;
            a mismatch raises :class:`ConfigMismatchError`.  Empty uses
            the persisted value.
        allow_subunit: Preserve sub-unit monetary precision (Dataset B).
            F-058: when non-None this must match the persisted value;
            a mismatch raises :class:`ConfigMismatchError`.  ``None``
            (the default) uses the persisted value.
        delimiter: CSV delimiter; auto-detected when empty.
        file_hash: Optional source hash to persist with the lifecycle record.
        source_filename: Optional display filename to persist instead of
            the server-side temporary upload name.
        value_type_hints: Optional profiler hints for a caller-supplied
            mapping, such as a mapping resolved through the dashboard.

    Returns:
        The :class:`IngestResult` from the staging workflow.

    Raises:
        MappingRequired: when the automatic mapping has unresolved issues.
        ConfigMismatchError: when an explicit argument disagrees with the
            persisted dataset configuration.
    """
    from financial_mcp.schema.profiler import profile_file
    from financial_mcp.schema.mapper import auto_map
    from financial_mcp.schema.converter import convert_csv
    from financial_mcp.datasets.manager import DatasetNotFound

    # F-058: resolve the authoritative configuration from the dataset
    # record before any conversion or ES work; reject explicit arguments
    # that would silently diverge SQLite metadata from the ES mapping.
    try:
        _ds = _dataset_manager().get_dataset(dataset_id)
    except DatasetNotFound:
        _ds = None
    if _ds is not None:
        if currency is not None and currency != _ds.currency:
            raise ConfigMismatchError(
                f"currency mismatch: persisted={_ds.currency!r} but caller "
                f"passed {currency!r} for dataset {dataset_id!r} — rejected; "
                "update the dataset record first"
            )
        if allow_subunit is not None and allow_subunit is not _ds.allow_subunit:
            raise ConfigMismatchError(
                f"allow_subunit mismatch: persisted={_ds.allow_subunit} "
                f"but caller passed {allow_subunit!r} for dataset "
                f"{dataset_id!r} — rejected; update the dataset record first"
            )
        currency = currency or _ds.currency
        allow_subunit = _ds.allow_subunit if allow_subunit is None else allow_subunit
    else:
        # No persisted record (legacy/unknown dataset): explicit caller
        # values stand; fall back to the historical defaults.
        currency = currency or "IDR"
        allow_subunit = allow_subunit or False

    # Phase 8.2: the persisted Dataset.locale is the single authoritative
    # source for monetary parsing.  There is deliberately NO independent
    # locale override parameter and locale is never inferred from currency.
    # An invalid persisted value is rejected earlier by
    # repository._row_to_dataset (CorruptLocaleError) before this function
    # receives the dataset record, so it fails closed before conversion or
    # ingestion work starts.  validate_locale remains as defense-in-depth
    # for callers that construct Dataset objects without repository I/O.
    locale: Optional[str] = None
    if _ds is not None:
        from financial_mcp.datasets.models import validate_locale
        locale = validate_locale(_ds.locale)

    hints: Dict[str, str] = dict(value_type_hints or {})
    has_mapping = bool(getattr(mapping, "canonical_to_source", None))
    if (
        not has_mapping
        and _ds is not None
        and _ds.column_mapping
        and not _ds.column_mapping.get("auto", False)
    ):
        from financial_mcp.schema.mapper import ColumnMapping
        mapping = ColumnMapping.from_dict(_ds.column_mapping)
        has_mapping = True
    if not has_mapping:
        # F-064: treat an empty/skeleton ColumnMapping the same as "no
        # mapping" — otherwise convert_csv resolves no fields and every row
        # silently becomes a skipped record ("0/N rows converted").
        profile = profile_file(csv_path)
        resolved = auto_map(profile)
        if not resolved.auto:
            raise MappingRequired(
                f"Automatic mapping has {len(resolved.issues)} unresolved issue(s): "
                + "; ".join(f"[{i.issue}] {i.detail}" for i in resolved.issues),
                issues=resolved.issues,
                profile=profile,
                mapping=resolved,
            )
        mapping = resolved
        # F4 fix: capture source-column type hints now, while the CSV is
        # still profiled in hand.  Later live recompute paths
        # (run_ingest / recompute_capabilities) never re-read the CSV,
        # so these are the only hints they will see.
        profiled_hints = {
            c["name"]: c["value_type_hint"]
            for c in (getattr(profile, "columns", None) or [])
            if isinstance(c, dict) and "name" in c
        }
        profiled_hints.update(hints)
        hints = profiled_hints

    mapping_dict = mapping.to_dict()
    lifecycle_filename = source_filename or os.path.basename(csv_path)
    if (
        lifecycle_filename.replace("\\", "/").rsplit("/", 1)[-1]
        != lifecycle_filename
        or any(ord(char) < 32 for char in lifecycle_filename)
    ):
        raise ValueError("source_filename must be a plain filename")
    manager = _dataset_manager()
    (
        ingestion_id,
        start_error,
        result_mapping_policy,
        authoritative_mapping,
        previous_state,
    ) = (
        manager.start_ingestion_with_mapping(
            dataset_id,
            lifecycle_filename,
            mapping_dict,
            hints or None,
            file_hash=file_hash,
            with_snapshot=True,
        )
    )
    if ingestion_id is None:
        result = IngestResult(
            error=(
                "authoritative mapping unavailable; Elasticsearch ingestion "
                f"aborted: {start_error}"
            ),
            mapping_persistence=result_mapping_policy,
        )
        logger.error(result.error)
        return result
    from financial_mcp.schema.mapper import ColumnMapping
    mapping = ColumnMapping.from_dict(authoritative_mapping)

    try:
        docs, stats = convert_csv(
            csv_path,
            dataset_id,
            mapping,
            currency=currency,
            allow_subunit=allow_subunit,
            delimiter=delimiter,
            locale=locale,
        )
        for idx, doc in enumerate(docs, start=1):
            doc_clean = {k: v for k, v in doc.items() if not k.startswith("_")}
            try:
                validate_flexible_doc(
                    doc_clean,
                    currency=currency,
                    allow_subunit=allow_subunit,
                )
            except ValueError as exc:
                raise ValueError(
                    f"Flexible validation failed at doc {idx}: {exc}"
                ) from exc

        seen: set = set()
        for doc in docs:
            tid = doc["transaction_id"]
            if tid in seen:
                raise ValueError(
                    f"Duplicate transaction_id in source data: {tid}"
                )
            seen.add(tid)

        from financial_mcp.schema.coverage import (
            compute_post_conversion_coverage,
            compute_transaction_month_coverage,
        )
        _signed_coverage = compute_post_conversion_coverage(docs)
        _tx_month_coverage = compute_transaction_month_coverage(docs)

        payload = _serialize_payload_docs(docs)
        _load_dataset_documents_from_payload(
            payload, dataset_id, currency=currency,
            allow_subunit=allow_subunit,
        )
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        ) as tmp:
            tmp.write(payload)
            tmp_path = tmp.name
    except Exception as exc:
        manager.finish_ingestion_failure(
            dataset_id,
            ingestion_id,
            str(exc),
            previous_state=previous_state,
        )
        raise

    try:
        # F-058: run_ingest re-resolves the persisted configuration
        # (same value we validated above; rejected on mismatch inside
        # run_ingest, so a stale explicit value cannot slip through).
        # F-060: run_ingest now owns the authoritative post-ingestion
        # capability recomputation — the inline block that used to live
        # here is gone; exactly one flow updates the profile.
        # Phase 6.2.4 (Defect A): pass the producer value INTO run_ingest
        # so _run_capability_recomputation sees it BEFORE the profile is
        # persisted (previously assigned only after the return → the
        # recomputation always saw None).
        result = run_ingest(
            tmp_path,
            dataset_id=dataset_id,
            allow_subunit=allow_subunit,
            transaction_month_coverage=_tx_month_coverage,
            ingestion_id=ingestion_id,
            mapping_persistence=result_mapping_policy,
            previous_state=previous_state,
        )
        result.conversion_stats = {
            "rows_total": stats["rows_total"],
            "rows_converted": stats["rows_converted"],
            "rows_skipped": stats["rows_skipped"],
            # Full list of dicts: {"row", "field", "value", "reason"}
            "skipped_details": stats.get("skipped_details", []),
            "file_hash": stats["file_hash"],
            "id_strategy": stats["id_strategy"],
            "currency": stats["currency"],
            "allow_subunit": stats["allow_subunit"],
        }
        result.signed_coverage = _signed_coverage
        result.mapping_persistence = result_mapping_policy
        # ``result.transaction_month_coverage`` is already set by
        # run_ingest from the value passed in above (Phase 6.2.4 Defect A);
        # re-assign defensively for the mocked/patched-run_ingest case.
        if result.transaction_month_coverage is None:
            result.transaction_month_coverage = _tx_month_coverage
        return result
    finally:
        os.unlink(tmp_path)


class MappingRequired(Exception):
    """Raised when automatic mapping has unresolved issues.

    The caller can inspect :attr:`issues` and call
    :func:`financial_mcp.schema.mapper.resolve_ambiguities` with user
    choices, then retry :func:`ingest_dataset_csv` with the resolved mapping.
    """

    def __init__(self, message: str, *, issues, profile, mapping) -> None:
        super().__init__(message)
        self.issues = issues
        self.profile = profile
        self.mapping = mapping


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------
def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Ingest transactions into Elasticsearch")
    parser.add_argument(
        "--dataset-id",
        default=None,
        help="Ingest for a specific dataset (financial-{id}-active alias). "
             "F-058: when given, the persisted dataset configuration "
             "(currency, allow_subunit) is authoritative.",
    )
    parser.add_argument(
        "--data-path",
        default=DATA_FILE_PATH,
        help="Path to the JSON data file (default: configured DATA_FILE_PATH).",
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        help="Treat the input as a source CSV (runs the full profile → map → "
             "convert → ingest pipeline via ingest_dataset_csv).",
    )
    parser.add_argument(
        "--currency",
        default="",
        help="ISO currency code override.  F-058: when a dataset_id is "
             "given and this disagrees with the persisted currency, the "
             "run is rejected (ConfigMismatchError).",
    )
    parser.add_argument(
        "--allow-subunit",
        action="store_true",
        default=None,
        help="Explicit allow_subunit override.  F-058: when a dataset_id "
             "is given and this disagrees with the persisted value, the "
             "run is rejected (ConfigMismatchError).",
    )
    parser.add_argument(
        "--no-allow-subunit",
        dest="allow_subunit",
        action="store_false",
        help="Explicit allow_subunit=False override (same mismatch rules "
             "as --allow-subunit).",
    )
    parser.add_argument(
        "--force-global-alias",
        action="store_true",
        default=False,
        help="Phase 4 opt-out: allow the dataset-less legacy global-alias "
             "write even when a dataset registry already exists.  This "
             "path is deprecated for new data; it is preserved only so "
             "operators with a pre-registration single-dataset "
             "deployment can still ingest into the global alias.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    # F-058 precedence: when a dataset_id is present the persisted config
    # wins; explicit overrides that disagree are rejected.  Without a
    # dataset_id, an omitted flag falls back to the legacy default (False).

    # The explicit legacy override bypasses only the non-empty-registry
    # refusal, never an unavailable or corrupt registry.
    if not args.dataset_id:
        import sqlite3
        import sys

        from financial_mcp.datasets.manager import DatasetManager
        from financial_mcp.datasets.repository import CorruptDatasetRowError

        manager = None
        try:
            manager = DatasetManager()
            existing = [
                dataset
                for dataset in manager.list_datasets(include_deleted=True)
                if dataset.status != "deleted"
            ]
        except CorruptDatasetRowError as exc:
            print(
                "FAIL dataset-less ingestion is blocked: registry metadata "
                f"is corrupt for dataset {exc.dataset_id!r} "
                f"(field {exc.metadata_field}). Repair or restore the "
                "registry before retrying. No Elasticsearch operation was "
                "attempted.",
                file=sys.stderr,
            )
            raise SystemExit(1) from exc
        except (
            OSError,
            sqlite3.Error,
            RuntimeError,
            ValueError,
        ) as exc:
            print(
                "FAIL dataset-less ingestion is blocked: registry could not "
                f"be verified ({type(exc).__name__}). Check the registry "
                "path, permissions, and schema. No Elasticsearch operation "
                "was attempted.",
                file=sys.stderr,
            )
            raise SystemExit(1) from exc
        finally:
            if manager is not None:
                manager.repo.close()

        if existing and not args.force_global_alias:
            ids = ", ".join(d.dataset_id for d in existing[:3])
            more = "..." if len(existing) > 3 else ""
            print(
                f"FAIL dataset-less ingestion into the global alias "
                f"'{LEGACY_ES_INDEX}' is blocked: "
                f"dataset registry already contains "
                f"{len(existing)} dataset(s) ({ids}{more}). "
                f"Pass --dataset-id to target a specific dataset, "
                f"or --force-global-alias to use the legacy global "
                f"write intentionally.",
            )
            raise SystemExit(1)

    if args.csv:
        from financial_mcp.ingest import ingest_dataset_csv as _csv_pipeline
        try:
            result = _csv_pipeline(
                args.data_path,
                args.dataset_id,
                currency=args.currency or None,
                allow_subunit=(
                    args.allow_subunit if args.allow_subunit is not None
                    else (False if not args.dataset_id else None)
                ),
            )
        except ConfigMismatchError as e:
            print(f"FAIL {e}")
            raise SystemExit(1)
    else:
        result = run_ingest(
            args.data_path,
            dataset_id=args.dataset_id,
            allow_subunit=(
                args.allow_subunit if args.allow_subunit is not None
                else (False if not args.dataset_id else None)
            ),
        )
    if result.success:
        print(
            f"OK  alias={args.dataset_id or 'global'} "
            f"staging={result.staging_index} "
            f"previous={result.previous_active or '(none)'} "
            f"docs={result.indexed_docs}"
        )
        if result.capability_recomputation:
            print(f"capability: {result.capability_recomputation}")
    else:
        print(f"FAIL {result.error}")
        if result.capability_recomputation:
            print(f"capability: {result.capability_recomputation}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
