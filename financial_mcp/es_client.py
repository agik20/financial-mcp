
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, AsyncGenerator, Dict, Iterator, List, Optional, cast

from elasticsearch import AsyncElasticsearch, Elasticsearch
from elasticsearch.serializer import JsonSerializer, NdjsonSerializer

import re as _re
import time as _time

from financial_mcp.config import ES_API_KEY, ES_HOST, ES_INDEX
from financial_mcp.es_integration import (
    ElasticsearchIntegrationConfigError,
    integration_identity_for_client,
    verify_cluster_identity,
)
from financial_mcp.money_limits import (
    ELASTICSEARCH_LONG_MAX,
    ELASTICSEARCH_LONG_MIN,
    MAX_AMOUNT_NEGATIVE_EXPONENT,
    MAX_AMOUNT_POSITIVE_EXPONENT,
    MAX_AMOUNT_SIGNIFICANT_DIGITS,
    SUBUNIT_DECIMAL_PLACES,
    SUBUNIT_SCALING_FACTOR,
)

logger = logging.getLogger(__name__)


class _ExactDecimalSerializerMixin:
    """Serialize Decimal values as exact JSON numbers, never binary floats."""

    def json_dumps(self, data: Any) -> bytes:
        prefix = f"__financial_mcp_decimal_{uuid.uuid4().hex}_"
        values: Dict[str, str] = {}

        def encode_default(value: Any) -> Any:
            if isinstance(value, Decimal):
                if not value.is_finite():
                    raise ValueError("non-finite Decimal cannot be serialized")
                marker = f"{prefix}{len(values)}__"
                values[marker] = str(value)
                return marker
            return cast(JsonSerializer, self).default(value)

        encoded = json.dumps(
            data, default=encode_default, ensure_ascii=False,
            separators=(",", ":"),
        )
        for marker, decimal_text in values.items():
            encoded = encoded.replace(json.dumps(marker), decimal_text)
        return encoded.encode("utf-8", "surrogatepass")


class ExactDecimalJsonSerializer(_ExactDecimalSerializerMixin, JsonSerializer):
    """Elasticsearch JSON serializer that preserves Decimal wire precision."""


class ExactDecimalNdjsonSerializer(_ExactDecimalSerializerMixin, NdjsonSerializer):
    """Elasticsearch NDJSON serializer that preserves Decimal wire precision."""


def _install_exact_decimal_serializers(client: Elasticsearch) -> None:
    serializers = client.transport.serializers.serializers
    serializers["application/json"] = ExactDecimalJsonSerializer()
    serializers["application/x-ndjson"] = ExactDecimalNdjsonSerializer()
    serializers["application/vnd.elasticsearch+json"] = ExactDecimalJsonSerializer()
    serializers["application/vnd.elasticsearch+x-ndjson"] = ExactDecimalNdjsonSerializer()


def _validate_scaled_amount(value: Any, field: str, transaction_id: str) -> None:
    """Reject scaled values that cannot fit Elasticsearch's signed long."""
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{transaction_id}{field} must be a finite amount") from None
    if not amount.is_finite():
        raise ValueError(f"{transaction_id}{field} must be a finite amount")
    parts = amount.as_tuple()
    exponent = parts.exponent
    if not isinstance(exponent, int):
        raise ValueError(f"{transaction_id}{field} must be a finite amount")
    if (
        exponent > MAX_AMOUNT_POSITIVE_EXPONENT
        or exponent < -MAX_AMOUNT_NEGATIVE_EXPONENT
    ):
        raise ValueError(
            f"{transaction_id}{field} exponent is outside the supported monetary range"
        )
    if len(parts.digits) > MAX_AMOUNT_SIGNIFICANT_DIGITS:
        raise ValueError(
            f"{transaction_id}{field} exceeds the supported Decimal precision"
        )
    if not any(parts.digits):
        return
    if len(parts.digits) + exponent - 1 > 18:
        raise ValueError(
            f"{transaction_id}{field} exceeds Elasticsearch's signed 64-bit range"
        )

    scaled_exponent = exponent + SUBUNIT_DECIMAL_PLACES
    digits = parts.digits
    if scaled_exponent < 0:
        discarded = -scaled_exponent
        if discarded >= len(digits) or any(digits[-discarded:]):
            raise ValueError(
                f"{transaction_id}{field} has more than two decimal places; "
                "the dataset mapping supports at most two"
            )
        digits = digits[:-discarded]
        scaled_exponent = 0

    scaled_digit_count = len(digits) + scaled_exponent
    if scaled_digit_count > 19:
        raise ValueError(
            f"{transaction_id}{field} exceeds Elasticsearch's signed 64-bit range"
        )
    scaled_magnitude = int("".join(str(digit) for digit in digits))
    scaled = scaled_magnitude * (10 ** scaled_exponent)
    if parts.sign:
        scaled = -scaled
    if not ELASTICSEARCH_LONG_MIN <= scaled <= ELASTICSEARCH_LONG_MAX:
        raise ValueError(
            f"{transaction_id}{field} exceeds Elasticsearch's signed 64-bit range"
        )


def _validate_long_amount(value: Any, field: str, transaction_id: str) -> None:
    if value < ELASTICSEARCH_LONG_MIN or value > ELASTICSEARCH_LONG_MAX:
        raise ValueError(
            f"{transaction_id}{field} exceeds Elasticsearch's signed 64-bit range"
        )

#: Valid dataset_id: lowercase alphanumerics and underscores, 3-40 chars.
DATASET_ID_RE = _re.compile(r"^ds_[a-z0-9_]{3,40}$")


def dataset_alias(dataset_id: str) -> str:
    """Return the dataset-specific ES alias name.

    ``ds_a001`` -> ``financial-ds_a001-active``.
    """
    if not DATASET_ID_RE.match(dataset_id):
        raise ValueError(f"invalid dataset_id: {dataset_id!r}")
    return f"financial-{dataset_id}-active"


def dataset_index_prefix(dataset_id: str) -> str:
    """Return the physical index prefix for a dataset."""
    if not DATASET_ID_RE.match(dataset_id):
        raise ValueError(f"invalid dataset_id: {dataset_id!r}")
    return f"financial-{dataset_id}"


def dataset_index_name(dataset_id: str, timestamp: Optional[str] = None) -> str:
    """Return a concrete physical index name for a dataset ingestion run.

    ``financial-{id}-{YYYYMMDD-HHMMSS}``.  When *timestamp* is None the
    current UTC time is used; pass an explicit timestamp to make the name
    reproducible in tests.
    """
    if not DATASET_ID_RE.match(dataset_id):
        raise ValueError(f"invalid dataset_id: {dataset_id!r}")
    ts = timestamp or _time.strftime("%Y%m%d-%H%M%S", _time.gmtime())
    return f"{dataset_index_prefix(dataset_id)}-{ts}"


# ---------------------------------------------------------------------------
# F-007: sanitized Elasticsearch error classification
# ---------------------------------------------------------------------------

ES_REASONS = (
    "es_connection",
    "es_auth",
    "es_validation",
    "es_timeout",
    "es_not_found",
    "es_dependency",
    "es_unknown",
)

_ES_REASON_MESSAGES = {
    "es_connection": "Elasticsearch connection unavailable",
    "es_auth": "Elasticsearch authentication or authorization failed",
    "es_validation": "Elasticsearch rejected the query",
    "es_timeout": "Elasticsearch request timed out",
    "es_not_found": "Elasticsearch resource not found",
    "es_dependency": "An Elasticsearch client dependency is unavailable",
    "es_unknown": "Elasticsearch query failed for an unknown reason",
}


class ElasticsearchQueryError(Exception):
    """A sanitized Elasticsearch failure carrying only a static reason."""

    def __init__(self, message: str, *, reason: str = "es_unknown"):
        super().__init__(message)
        self.message = message
        self.reason = reason


def es_error_payload(reason: str) -> Dict[str, str]:
    """Static error envelope -- never the underlying exception text."""
    return {"error": _ES_REASON_MESSAGES[reason], "reason": reason}


def classify_es_failure(exc: BaseException) -> str:
    """Map the installed client's exception hierarchy onto ES_REASONS."""
    from elasticsearch import (
        ApiError,
        AuthenticationException,
        AuthorizationException,
        ConnectionError as EsConnectionError,
        TransportError,
    )

    from elastic_transport import ConnectionTimeout

    if isinstance(exc, (AuthenticationException, AuthorizationException)):
        return "es_auth"
    if isinstance(exc, ConnectionTimeout):
        return "es_timeout"
    if isinstance(exc, ApiError):
        status = getattr(exc, "meta", None)
        status = getattr(status, "status", None)
        if status == 404:
            return "es_not_found"
        if status in (400, 409):
            return "es_validation"
        return "es_unknown"
    if isinstance(exc, EsConnectionError):
        return "es_connection"
    if isinstance(exc, (ImportError, ModuleNotFoundError)):
        return "es_dependency"
    if isinstance(exc, TransportError):
        # The transport wraps lower-level failures: a timeout raised inside
        # a transport error must still classify as es_timeout.
        for wrapped in (exc.__cause__, exc.__context__):
            if wrapped is not None:
                sub = classify_es_failure(wrapped)
                if sub not in ("es_unknown", "es_dependency"):
                    return sub
        return "es_connection"
    return "es_unknown"


# ---------------------------------------------------------------------------
# Canonical transaction schema
# ---------------------------------------------------------------------------

CATEGORY_MAPPING = {
    # Living
    "Food & Drink": ("Expense",),
    "Housing": ("Expense",),
    "Utilities": ("Expense",),
    "Household": ("Expense",),
    "Transport": ("Expense",),
    "Personal Care": ("Expense",),

    # Lifestyle
    "Eating Out / Snacks": ("Expense",),
    "Entertainment": ("Expense",),
    "Shopping": ("Expense",),
    "Subscription": ("Expense",),
    "Other Outcome": ("Expense",),

    # Financial
    "Loan": ("Expense",),
    "Bank Fee": ("Expense",),
    "Investment": ("Expense",),
    "Insurance": ("Expense",),
    "Tax": ("Expense",),
    "Salary": ("Income",),
    "Freelance": ("Income",),
    "Investment Return": ("Income",),
    "Other Income": ("Income",),

    # Internal
    "Bank Transfer": ("Transfer",),
}

PARENT_CATEGORY_MAP = {
    "Living": {
        "Food & Drink",
        "Housing",
        "Utilities",
        "Household",
        "Transport",
        "Personal Care",
    },
    "Lifestyle": {
        "Eating Out / Snacks",
        "Entertainment",
        "Shopping",
        "Subscription",
        "Other Outcome",
    },
    "Financial": {
        "Loan",
        "Bank Fee",
        "Investment",
        "Insurance",
        "Tax",
        "Salary",
        "Freelance",
        "Investment Return",
        "Other Income",
    },
    "Internal": {
        "Bank Transfer",
    },
}

#: Canonical 12-field mapping.  ``dynamic: strict`` means any field outside
#: this schema is rejected at index time, so validation cannot be bypassed by
#: accidentally ingesting a document with extra keys.
INDEX_MAPPING: Dict[str, Any] = {
    "settings": {
        "number_of_shards": 1,
        "number_of_replicas": 0,
    },
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "transaction_id": {"type": "keyword"},
            "transaction_date": {"type": "date"},
            "category": {"type": "keyword"},
            "type": {"type": "keyword"},
            "parent_category": {"type": "keyword"},
            "source_account": {"type": "keyword"},
            "destination_account": {"type": "keyword"},
            "amount": {"type": "long"},
            "signed_amount": {"type": "long"},
            "currency": {"type": "keyword"},
            "description": {"type": "text"},
            "pay_cycle": {"type": "date"},
        },
    },
}

#: ES mapping for datasets that preserve sub-unit (Decimal) monetary
#: precision.  ``scaled_float`` with ``scaling_factor=100`` supports two
#: decimal places — sufficient for IDR, USD, and other currencies whose
#: standard sub-unit is a cent/paise.  ES stores the value internally as
#: a long and scales back on read, so sum/avg aggregations remain exact.
#: If a future dataset requires more precision, increase ``scaling_factor``
#: (e.g. 10000 for 4 dp).  ``dynamic: strict`` is retained.
INDEX_MAPPING_SUBUNIT: Dict[str, Any] = {
    "settings": {
        "number_of_shards": 1,
        "number_of_replicas": 0,
    },
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "transaction_id": {"type": "keyword"},
            "transaction_date": {"type": "date"},
            "category": {"type": "keyword"},
            "type": {"type": "keyword"},
            "parent_category": {"type": "keyword"},
            "source_account": {"type": "keyword"},
            "destination_account": {"type": "keyword"},
            "amount": {
                "type": "scaled_float",
                "scaling_factor": SUBUNIT_SCALING_FACTOR,
            },
            "signed_amount": {
                "type": "scaled_float",
                "scaling_factor": SUBUNIT_SCALING_FACTOR,
            },
            "currency": {"type": "keyword"},
            "description": {"type": "text"},
            "pay_cycle": {"type": "date"},
        },
    },
}

#: 10 fields that must be present in every converted transaction document.
#: ``currency`` and ``description`` are structurally optional in the
#: document schema (``description`` may be None; ``currency`` is a
#: dataset-level configuration, not a per-document guess) and are added
#: back to the full key-set in :data:`CANONICAL_ALL_FIELDS`.
REQUIRED_FIELDS = frozenset({
    "transaction_id",
    "transaction_date",
    "category",
    "type",
    "parent_category",
    "source_account",
    "destination_account",
    "amount",
    "signed_amount",
    "pay_cycle",
})

#: The 12-key canonical document schema every converted transaction must
#: carry after ``validate_flexible_doc`` runs.  ``type`` (not
#: ``transaction_type``) is the field name the converter emits; the
#: source-side mappable field set (which ``capability`` layer tracks)
#: lives in :data:`financial_mcp.schema.mapper.REQUIRED_CANONICAL` and
#: :data:`financial_mcp.schema.mapper.OPTIONAL_CANONICAL`.
#:
#: ``CANONICAL_ALL_FIELDS - REQUIRED_FIELDS == {"currency", "description"}``.
#: No other module may keep a private copy of this doc-field set.
#: Phase 6.2.3.1: ``capability.py`` previously hand-wrote a separate
#: source-side 12-field list; both are now derived from the named
#: constants in their respective layers to prevent silent drift.
CANONICAL_ALL_FIELDS: frozenset = REQUIRED_FIELDS | {"currency", "description"}

# Currency is a dataset-level configuration, not a per-document guess: a
# dataset registered with currency="" has NO known currency, and
# validate_dataset_doc rejects such documents rather than assuming IDR.
ALLOWED_CURRENCIES = {"IDR", "USD", "EUR", "GBP", "MYR", "SGD"}


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def validate_date(value: Any, field_name: str, transaction_id: str = "") -> None:
    """Validate strict ISO date format: YYYY-MM-DD."""

    prefix = f"{transaction_id}: " if transaction_id else ""

    if not isinstance(value, str):
        raise ValueError(f"{prefix}{field_name} must be a string")

    try:
        parsed_date = date.fromisoformat(value)
    except ValueError:
        raise ValueError(
            f"{prefix}{field_name} must use YYYY-MM-DD format"
        ) from None

    if parsed_date.isoformat() != value:
        raise ValueError(
            f"{prefix}{field_name} must use strict YYYY-MM-DD format"
        )


def validate_dataset_doc(
    doc: Dict[str, Any],
    *,
    currency: str,
    allow_open_categories: bool = False,
) -> None:
    """Dataset-aware variant of :func:`validate_transaction` for the
    multi-dataset pipeline.

    Differences from the legacy validator:

    - ``category`` may be an arbitrary non-empty label when
      *allow_open_categories* is true (the open category taxonomy).
      The type/parent cross-check is skipped for open categories; the
      type is still constrained to the canonical three directions.
    - ``currency`` must be a non-empty ISO 4217 code from
      :data:`ALLOWED_CURRENCIES`.  A dataset with no configured
      currency cannot be validated at all — the currency is dataset
      configuration, never inferred from the data.
    - ``source_account`` may be null when the dataset has no account
      column; transfers then require a destination account to remain
      traceable, non-transfer rows must have a source account, and
      income rows may have a null source account.
    """
    if not isinstance(doc, dict):
        raise ValueError("Transaction must be a JSON object")

    transaction_id = doc.get("transaction_id")
    if not isinstance(transaction_id, str) or not transaction_id:
        transaction_id = "<missing transaction_id>"
    tid = f"{transaction_id}: "

    for field in sorted(REQUIRED_FIELDS):
        if field not in doc:
            raise ValueError(f"{tid}Missing required field '{field}'")

    for field in sorted(doc.keys() - CANONICAL_ALL_FIELDS):
        raise ValueError(f"{tid}Extra field '{field}' is not in the schema")

    transaction_id = generate_doc_id(doc)

    validate_date(doc["transaction_date"], "transaction_date", transaction_id)
    if doc["pay_cycle"] is not None:
        validate_date(doc["pay_cycle"], "pay_cycle", transaction_id)

    category = doc["category"]
    transaction_type = doc["type"]

    if not isinstance(category, str) or not category.strip():
        raise ValueError(f"{tid}invalid category")
    if not isinstance(transaction_type, str) or transaction_type not in (
        "Expense", "Income", "Transfer",
    ):
        raise ValueError(f"{tid}type must be Expense, Income, or Transfer")

    # --- accounts (same relaxed rule as validate_transaction) ---
    source_account = doc["source_account"]
    destination_account = doc["destination_account"]
    if source_account is not None and not isinstance(source_account, str):
        raise ValueError(f"{tid}source_account must be a string or null")
    if source_account is None and transaction_type not in ("Income", "Transfer"):
        raise ValueError(
            f"{tid}source_account is required for {transaction_type}"
        )

    # --- amount / signed_amount ---
    # Monetary values may arrive as int, Decimal, or (after JSON round-trip
    # of a string-encoded Decimal) a plain string.  Coerce integer-valued
    # strings to int so the JSON payload transport is transparent.
    from decimal import Decimal as _D

    def _to_money(v: Any, field: str, *, allow_null: bool) -> Any:
        if v is None:
            if not allow_null:
                raise ValueError(f"{tid}{field} must be present")
            return None
        if isinstance(v, bool):
            raise ValueError(f"{tid}{field} must be an integer")
        if isinstance(v, (int, _D)):
            return v
        if isinstance(v, str):
            try:
                dv = _D(v)
            except Exception:
                raise ValueError(f"{tid}{field} must be an integer")
            if dv != dv.to_integral_value():
                raise ValueError(f"{tid}{field} must be an integer")
            return int(dv)
        raise ValueError(f"{tid}{field} must be an integer")

    amount = _to_money(doc["amount"], "amount", allow_null=False)
    signed_amount = _to_money(
        doc["signed_amount"], "signed_amount",
        allow_null=(transaction_type == "Transfer"),
    )
    _validate_long_amount(amount, "amount", tid)
    if signed_amount is not None:
        _validate_long_amount(signed_amount, "signed_amount", tid)
    if amount < 0:
        raise ValueError(f"{tid}amount must be non-negative")
    if signed_amount is not None and abs(signed_amount) != amount:
        raise ValueError(f"{tid}signed_amount magnitude must equal amount")

    description = doc["description"]
    if description is not None and not isinstance(description, str):
        raise ValueError(f"{tid}description must be a string or null")

    # --- currency: dataset configuration, never inferred ---
    currency = doc["currency"]
    if not isinstance(currency, str) or not currency:
        raise ValueError(
            f"{tid}currency is not configured for this dataset; "
            "set the dataset's currency before ingesting"
        )
    if currency not in ALLOWED_CURRENCIES:
        raise ValueError(f"{tid}unsupported currency '{currency}'")
    if currency != currency.upper():
        raise ValueError(f"{tid}currency must be uppercase ISO 4217")

    # --- type-specific rules ---
    if transaction_type != "Transfer" and destination_account is not None:
        raise ValueError(
            f"{tid}non-Transfer transaction must not have destination_account"
        )

    if signed_amount is not None:
        if transaction_type == "Income" and signed_amount < 0:
            raise ValueError(f"{tid}Income requires a non-negative signed_amount")
        elif transaction_type == "Expense" and signed_amount > 0:
            raise ValueError(f"{tid}Expense requires a non-positive signed_amount")
        elif transaction_type == "Transfer" and signed_amount >= 0:
            raise ValueError(f"{tid}Transfer requires a negative signed_amount")
    if transaction_type == "Transfer":
        if amount == 0:
            raise ValueError(f"{tid}Transfer amount must be greater than zero")
        if not isinstance(destination_account, str) or not destination_account.strip():
            raise ValueError(
                f"{tid}Transfer requires a non-empty destination_account"
            )
        if (
            isinstance(source_account, str)
            and source_account
            and source_account == destination_account
        ):
            raise ValueError(
                f"{tid}destination_account must differ from source_account"
            )


# ---------------------------------------------------------------------------
# Flexible (capability-aware) document validation
# ---------------------------------------------------------------------------

_FLEXIBLE_CORE_FIELDS = frozenset({"transaction_date", "type", "amount", "transaction_id"})
_FLEXIBLE_OPTIONAL_FIELDS = frozenset({
    "category", "parent_category", "source_account",
    "destination_account", "signed_amount", "description", "pay_cycle",
})
_FLEXIBLE_ALL_FIELDS = _FLEXIBLE_CORE_FIELDS | _FLEXIBLE_OPTIONAL_FIELDS | frozenset({"currency"})


def validate_flexible_doc(
    doc: Dict[str, Any],
    *,
    currency: str = "",
    allow_subunit: bool = False,
) -> None:
    """Validate a document produced by the dataset-aware converter.

    Tolerates the absence of optional canonical fields (mapped to None)
    when the source dataset lacks them.  The capability profile documents
    which fields are available; this validator enforces only what is
    structurally required for a meaningful transaction record.

    Rules:
    - All 12 canonical keys must be present (keys may be None for optional fields).
    - Core fields (transaction_date, type, amount, transaction_id) must be non-null.
    - type must be Expense / Income / Transfer.
    - amount: non-negative int, or int/Decimal when allow_subunit=True.
    - signed_amount (when not None): |signed_amount| must equal amount;
      Income>=0, Expense<=0, Transfer<0.
    - Transfer: amount > 0, destination_account required and distinct from
      source_account (both enforced regardless of signed_amount).
    - transaction_date: strict YYYY-MM-DD.
    - currency: when *currency* is non-empty, must be in ALLOWED_CURRENCIES.
    - No extra keys beyond the canonical schema.
    """
    if not isinstance(doc, dict):
        raise ValueError("Transaction must be a JSON object")

    transaction_id = doc.get("transaction_id")
    if not isinstance(transaction_id, str) or not transaction_id.strip():
        raise ValueError("Missing or invalid transaction_id")
    if transaction_id != transaction_id.strip():
        raise ValueError(f"transaction_id has whitespace: {transaction_id!r}")
    if len(transaction_id.encode("utf-8")) > 512:
        raise ValueError("transaction_id exceeds 512-byte ES _id limit")

    tid = f"{transaction_id}: "

    missing = _FLEXIBLE_ALL_FIELDS - set(doc.keys())
    if missing:
        raise ValueError(f"{tid}missing required keys: {sorted(missing)}")
    extra = set(doc.keys()) - _FLEXIBLE_ALL_FIELDS
    if extra:
        raise ValueError(f"{tid}unknown keys: {sorted(extra)}")

    for field in sorted(_FLEXIBLE_CORE_FIELDS - {"transaction_id"}):
        if doc[field] is None:
            raise ValueError(f"{tid}core field '{field}' must not be null")

    validate_date(doc["transaction_date"], "transaction_date", transaction_id)
    if doc["pay_cycle"] is not None:
        validate_date(doc["pay_cycle"], "pay_cycle", transaction_id)

    tx_type = doc["type"]
    if not isinstance(tx_type, str) or tx_type not in ("Expense", "Income", "Transfer"):
        raise ValueError(f"{tid}type must be Expense, Income, or Transfer (got {tx_type!r})")

    amount = doc["amount"]
    if allow_subunit:
        from decimal import Decimal as _D
        if isinstance(amount, bool) or not isinstance(amount, (int, _D, float)):
            raise ValueError(f"{tid}amount must be int or Decimal when sub-unit precision enabled")
        _validate_scaled_amount(amount, "amount", tid)
        if amount < 0:
            raise ValueError(f"{tid}amount must be non-negative")
    else:
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ValueError(f"{tid}amount must be a non-negative integer")
        _validate_long_amount(amount, "amount", tid)
        if amount < 0:
            raise ValueError(f"{tid}amount must be non-negative")

    signed = doc["signed_amount"]
    if signed is not None:
        if allow_subunit:
            from decimal import Decimal as _D2
            if isinstance(signed, bool) or not isinstance(signed, (int, _D2, float)):
                raise ValueError(f"{tid}signed_amount must be int or Decimal")
            _validate_scaled_amount(signed, "signed_amount", tid)
        else:
            from decimal import Decimal as _Dint
            if isinstance(signed, bool) or not isinstance(signed, (int, _Dint)):
                raise ValueError(f"{tid}signed_amount must be an integer")
            _validate_long_amount(signed, "signed_amount", tid)
        if abs(signed) != amount:
            raise ValueError(f"{tid}signed_amount magnitude must equal amount")
        if tx_type == "Income" and signed < 0:
            raise ValueError(f"{tid}Income requires signed_amount >= 0")
        if tx_type == "Expense" and signed > 0:
            raise ValueError(f"{tid}Expense requires signed_amount <= 0")
        if tx_type == "Transfer" and signed >= 0:
            raise ValueError(f"{tid}Transfer requires a negative signed_amount")

    dest = doc["destination_account"]
    if dest is not None and not isinstance(dest, str):
        raise ValueError(f"{tid}destination_account must be a string or null")
    src = doc["source_account"]
    if src is not None and not isinstance(src, str):
        raise ValueError(f"{tid}source_account must be a string or null")
    if src is None and tx_type == "Expense":
        raise ValueError(f"{tid}Expense requires a source_account")

    if tx_type == "Transfer":
        if amount == 0:
            raise ValueError(f"{tid}Transfer amount must be > 0")
        # destination_account: when the dataset *has* a destination column
        # the field must be non-empty; when it does not (Daily Household,
        # etc.) destination_account is None by design and is not treated
        # as missing — the capability profile records which datasets have
        # the field, not the validator.
        if isinstance(dest, str) and not dest.strip():
            raise ValueError(f"{tid}Transfer requires a non-empty destination_account")
        if isinstance(dest, str) and isinstance(src, str) and dest == src.strip():
            raise ValueError(f"{tid}destination_account must differ from source_account")

    if currency:
        doc_currency = doc.get("currency", "")
        if not isinstance(doc_currency, str) or not doc_currency:
            raise ValueError(f"{tid}currency must be a non-empty string")
        if doc_currency not in ALLOWED_CURRENCIES:
            raise ValueError(f"{tid}unsupported currency '{doc_currency}'")
        if doc_currency != doc_currency.upper():
            raise ValueError(f"{tid}currency must be uppercase ISO 4217")
    else:
        if not isinstance(doc.get("currency", ""), str):
            raise ValueError(f"{tid}currency must be a string")


def generate_doc_id(doc: Dict[str, Any]) -> str:
    transaction_id = doc.get("transaction_id")

    if not isinstance(transaction_id, str) or not transaction_id:
        raise ValueError("Missing or invalid transaction_id")

    if transaction_id != transaction_id.strip():
        raise ValueError("Missing or invalid transaction_id")

    if len(transaction_id.encode("utf-8")) > 512:
        raise ValueError(
            "transaction_id exceeds Elasticsearch _id limit"
        )

    return transaction_id


def validate_transaction(doc: Dict[str, Any]) -> None:
    """Validate one transaction against the canonical data contract.

    Every error message is prefixed with the ``transaction_id`` so an
    operator ingesting a large file can locate the offending record.
    """

    if not isinstance(doc, dict):
        raise ValueError("Transaction must be a JSON object")

    transaction_id = doc.get("transaction_id")
    if not isinstance(transaction_id, str) or not transaction_id:
        transaction_id = "<missing transaction_id>"
    tid = f"{transaction_id}: "

    # --- structural: required / extra fields ---
    for field in sorted(REQUIRED_FIELDS):
        if field not in doc:
            raise ValueError(f"{tid}Missing required field '{field}'")

    for field in sorted(doc.keys() - CANONICAL_ALL_FIELDS):
        raise ValueError(f"{tid}Extra field '{field}' is not in the schema")

    transaction_id = generate_doc_id(doc)

    # --- dates ---
    validate_date(doc["transaction_date"], "transaction_date", transaction_id)
    if doc["pay_cycle"] is not None:
        validate_date(doc["pay_cycle"], "pay_cycle", transaction_id)

    # --- category / type / parent ---
    category = doc["category"]
    transaction_type = doc["type"]
    parent_category = doc["parent_category"]

    if not isinstance(category, str) or not category.strip():
        raise ValueError(f"{tid}invalid category")

    if not isinstance(transaction_type, str) or not transaction_type.strip():
        raise ValueError(f"{tid}invalid type")

    # Open category taxonomy: any non-empty label is allowed.  The type
    # direction is constrained to the canonical three values.
    if transaction_type not in ("Expense", "Income", "Transfer"):
        raise ValueError(
            f"{tid}type must be Expense, Income, or Transfer "
            f"(got '{transaction_type}')"
        )

    if parent_category is not None:
        if not isinstance(parent_category, str) or not parent_category.strip():
            raise ValueError(f"{tid}invalid parent_category")

    # --- accounts ---
    source_account = doc["source_account"]
    destination_account = doc["destination_account"]

    # source_account may be null for Income (a deposit with no identifiable
    # source account) and for datasets that have no account column; every
    # other type requires a non-empty source account.
    if source_account is not None and not isinstance(source_account, str):
        raise ValueError(f"{tid}source_account must be a string or null")
    if source_account is None and transaction_type not in ("Income", "Transfer"):
        raise ValueError(
            f"{tid}source_account is required for {transaction_type}"
        )
    if transaction_type == "Transfer" and not isinstance(source_account, str):
        raise ValueError(f"{tid}Transfer requires a source_account")
    if source_account is not None:
        if not isinstance(source_account, str) or not source_account.strip():
            raise ValueError(f"{tid}source_account must be a non-empty string")

    # --- amount / signed_amount ---
    amount = doc["amount"]
    signed_amount = doc["signed_amount"]

    if isinstance(amount, bool) or not isinstance(amount, int):
        raise ValueError(f"{tid}amount must be an integer")

    _validate_long_amount(amount, "amount", tid)
    if amount < 0:
        raise ValueError(f"{tid}amount must be non-negative")

    if isinstance(signed_amount, bool) or not isinstance(signed_amount, int):
        raise ValueError(f"{tid}signed_amount must be an integer")

    _validate_long_amount(signed_amount, "signed_amount", tid)
    if abs(signed_amount) != amount:
        raise ValueError(
            f"{tid}signed_amount magnitude must equal amount"
        )

    # description may be a string or None; every other type is rejected.
    description = doc["description"]
    if description is not None and not isinstance(description, str):
        raise ValueError(f"{tid}description must be a string or null")

    # --- currency: dataset-level configuration, never inferred ---
    currency = doc["currency"]
    if not isinstance(currency, str) or not currency:
        raise ValueError(f"{tid}currency is missing")
    if currency not in ALLOWED_CURRENCIES:
        raise ValueError(f"{tid}unsupported currency '{currency}'")

    # --- type-specific rules ---
    if transaction_type != "Transfer" and destination_account is not None:
        raise ValueError(
            f"{tid}non-Transfer transaction must not have destination_account"
        )

    if transaction_type == "Income":
        if signed_amount < 0:
            raise ValueError(
                f"{tid}Income requires a non-negative signed_amount"
            )

    elif transaction_type == "Expense":
        if signed_amount > 0:
            raise ValueError(
                f"{tid}Expense requires a non-positive signed_amount"
            )

    elif transaction_type == "Transfer":
        if amount == 0:
            raise ValueError(
                f"{tid}Transfer amount must be greater than zero"
            )
        if signed_amount >= 0:
            raise ValueError(
                f"{tid}Transfer requires a negative signed_amount"
            )
        if (
            not isinstance(destination_account, str)
            or not destination_account.strip()
        ):
            raise ValueError(
                f"{tid}Transfer requires a non-empty destination_account"
            )
        if source_account == destination_account:
            raise ValueError(
                f"{tid}destination_account must differ from source_account"
            )


# ---------------------------------------------------------------------------
# Synchronous client (ingest / CLI scripts)
# ---------------------------------------------------------------------------

def create_es_client() -> Optional[Elasticsearch]:
    """Create the sync client used by ingestion and operator mutations.

    Automatic timeout retries stay disabled here because bulk and alias
    operations can have ambiguous outcomes; ingestion owns their recovery
    decisions. Read-only async query calls use bounded retries below.
    """
    integration_identity = integration_identity_for_client(
        endpoint=ES_HOST,
        api_key=ES_API_KEY,
        integration_requested=(
            os.getenv("FINANCIAL_MCP_ES_INTEGRATION") == "1"
        ),
    )

    client = None

    try:
        if ES_API_KEY:
            client = Elasticsearch(
                hosts=[ES_HOST],
                api_key=ES_API_KEY,
                request_timeout=10,
                max_retries=0,
                retry_on_timeout=False,
            )
        else:
            client = Elasticsearch(
                hosts=[ES_HOST],
                request_timeout=10,
                max_retries=0,
                retry_on_timeout=False,
            )

        _install_exact_decimal_serializers(client)
        if integration_identity is not None:
            expected_cluster_name, expected_cluster_uuid, expected_version = (
                integration_identity
            )
            verify_cluster_identity(
                client.info(),
                expected_cluster_name=expected_cluster_name,
                expected_cluster_uuid=expected_cluster_uuid,
                expected_version=expected_version,
            )
        elif not client.ping():
            raise ConnectionError("Could not connect to Elasticsearch")

        logger.info("Elasticsearch connection successful")
        return client

    except ElasticsearchIntegrationConfigError:
        if client is not None:
            try:
                client.close()
            except Exception:
                logger.warning("Failed to close Elasticsearch client")
        raise
    except Exception as exc:
        if integration_identity is not None:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    logger.warning("Failed to close Elasticsearch client")
            raise
        logger.error(
            "Elasticsearch connection failed (%s)",
            type(exc).__name__,
        )

        if client is not None:
            try:
                client.close()
            except Exception:
                logger.warning("Failed to close Elasticsearch client")

        return None


# ---------------------------------------------------------------------------
# Asynchronous client (MCP tools)
# ---------------------------------------------------------------------------

@asynccontextmanager
async def get_async_es_client(
    *,
    require_integration: bool = False,
) -> AsyncGenerator[AsyncElasticsearch, None]:
    integration_identity = integration_identity_for_client(
        endpoint=ES_HOST,
        api_key=ES_API_KEY,
        integration_requested=(
            require_integration
            or os.getenv("FINANCIAL_MCP_ES_INTEGRATION") == "1"
        ),
    )
    options: Dict[str, Any] = {
        "hosts": [ES_HOST],
        "request_timeout": 10,
        "max_retries": 2,
        "retry_on_timeout": True,
    }
    if ES_API_KEY:
        options["api_key"] = ES_API_KEY
    client = AsyncElasticsearch(**options)

    try:
        if integration_identity is not None:
            expected_cluster_name, expected_cluster_uuid, expected_version = (
                integration_identity
            )
            verify_cluster_identity(
                await client.info(),
                expected_cluster_name=expected_cluster_name,
                expected_cluster_uuid=expected_cluster_uuid,
                expected_version=expected_version,
            )
        yield client
    except BaseException as operation_error:
        try:
            await client.close()
        except BaseException as close_error:
            logger.exception(
                "Failed to close Elasticsearch client after operation failed",
            )
            raise operation_error from close_error
        raise
    else:
        await client.close()


# ---------------------------------------------------------------------------
# Bulk-action generator
# ---------------------------------------------------------------------------

def load_validated_documents(filepath: str) -> List[Dict[str, Any]]:
    """Read the dataset once and validate every record against the schema.

    Raises ``ValueError`` on a bad root, empty dataset, invalid record,
    or duplicate ``transaction_id``.  No action is built and no
    Elasticsearch state is touched.
    """
    with open(filepath, "r", encoding="utf-8") as file:
        data = json.load(file)

    if not isinstance(data, list):
        raise ValueError("JSON root must be a list of transactions")

    if not data:
        raise ValueError("Transaction dataset is empty")

    seen_ids = set()
    validated_documents: List[Dict[str, Any]] = []

    for row_number, doc in enumerate(data, start=1):
        if not isinstance(doc, dict):
            raise ValueError(
                f"Invalid transaction at row {row_number}: expected object"
            )

        try:
            validate_transaction(doc)
            transaction_id = generate_doc_id(doc)

            if transaction_id in seen_ids:
                raise ValueError(
                    f"Duplicate transaction_id: {transaction_id}"
                )

            seen_ids.add(transaction_id)
            validated_documents.append(doc)

        except ValueError as exc:
            raise ValueError(
                f"Validation failed at row {row_number}: {exc}"
            ) from exc

    return validated_documents


def build_actions(
    validated_documents: List[Dict[str, Any]],
    index_name: str,
) -> Iterator[Dict[str, Any]]:
    """Turn already-validated documents into bulk-index actions.

    Does not read a file and does not re-validate.
    """
    for doc in validated_documents:
        yield {
            "_index": index_name,
            "_id": doc["transaction_id"],
            "_source": doc,
        }


def generate_actions(
    filepath: str,
    index_name: str,
) -> Iterator[Dict[str, Any]]:
    """Read, validate, then yield bulk actions (backward-compatible wrapper)."""
    yield from build_actions(load_validated_documents(filepath), index_name)


# ---------------------------------------------------------------------------
# Async query wrapper (used by MCP tool functions)
# ---------------------------------------------------------------------------

async def query_elasticsearch(
    query: Dict[str, Any],
    *,
    alias: str = ES_INDEX,
) -> Dict[str, Any]:
    """Run a search and return the response body.

    Any failure raises :class:`ElasticsearchQueryError` with a sanitized
    static message -- the underlying exception text (URLs, keys, query
    contents) never reaches the caller.  The original exception is kept as
    ``__cause__`` for in-process debugging only.
    """
    try:
        async with get_async_es_client() as client:
            response = await client.search(
                index=alias,
                body=query,
            )
            return response.body

    except Exception as exc:
        reason = classify_es_failure(exc)
        logger.error(
            "Elasticsearch query failed (reason=%s)",
            reason,
        )
        raise ElasticsearchQueryError(
            es_error_payload(reason)["error"],
            reason=reason,
        ) from exc
