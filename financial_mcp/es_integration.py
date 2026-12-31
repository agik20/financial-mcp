"""Fail-closed validation helpers for Elasticsearch integration tests."""

from __future__ import annotations

import os
from typing import Any, Optional
from urllib.parse import urlsplit

EXPECTED_ES_VERSION = "8.17.0"


class ElasticsearchIntegrationConfigError(RuntimeError):
    """Raised when an integration environment cannot be proven isolated."""


def require_integration_environment() -> tuple[str, str, str, str]:
    """Read and validate all required Elasticsearch integration variables."""
    if os.getenv("FINANCIAL_MCP_ES_INTEGRATION") != "1":
        raise ElasticsearchIntegrationConfigError(
            "FINANCIAL_MCP_ES_INTEGRATION=1 is required for real Elasticsearch tests",
        )

    endpoint = os.getenv("ES_HOST", "").strip()
    api_key = os.getenv("ES_API_KEY")
    cluster_name = os.getenv("FINANCIAL_MCP_ES_CLUSTER_NAME", "").strip()
    cluster_uuid = os.getenv("FINANCIAL_MCP_ES_CLUSTER_UUID", "").strip()
    if not endpoint:
        raise ElasticsearchIntegrationConfigError("ES_HOST is required")
    if not cluster_name:
        raise ElasticsearchIntegrationConfigError(
            "FINANCIAL_MCP_ES_CLUSTER_NAME is required",
        )
    if not cluster_uuid:
        raise ElasticsearchIntegrationConfigError(
            "FINANCIAL_MCP_ES_CLUSTER_UUID is required",
        )
    if api_key not in (None, ""):
        raise ElasticsearchIntegrationConfigError(
            "ES_API_KEY must be empty for the unauthenticated integration service",
        )

    validate_integration_endpoint(endpoint)
    return endpoint, cluster_name, cluster_uuid, EXPECTED_ES_VERSION


def integration_identity_for_client(
    *,
    endpoint: str,
    api_key: Optional[str],
    integration_requested: bool,
) -> Optional[tuple[str, str, str]]:
    """Return expected identity for an integration client, or None in production."""
    if not integration_requested:
        return None

    validated_endpoint, cluster_name, cluster_uuid, server_version = (
        require_integration_environment()
    )
    if endpoint != validated_endpoint:
        raise ElasticsearchIntegrationConfigError(
            "validated ES_HOST differs from the Elasticsearch client endpoint",
        )
    if api_key not in (None, ""):
        raise ElasticsearchIntegrationConfigError(
            "Elasticsearch integration client must not use an API key",
        )
    return cluster_name, cluster_uuid, server_version


def validate_integration_endpoint(endpoint: str) -> None:
    """Require the dedicated loopback endpoint and reject ambiguous URL parts."""
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError as exc:
        raise ElasticsearchIntegrationConfigError(
            f"invalid ES_HOST URL: {endpoint!r}",
        ) from exc

    if parsed.scheme != "http":
        raise ElasticsearchIntegrationConfigError(
            "ES_HOST must use the http scheme",
        )
    if parsed.hostname != "127.0.0.1":
        raise ElasticsearchIntegrationConfigError(
            "ES_HOST must use 127.0.0.1, not localhost or a remote host",
        )
    if port != 9200:
        raise ElasticsearchIntegrationConfigError(
            "ES_HOST must use port 9200",
        )
    if parsed.username is not None or parsed.password is not None:
        raise ElasticsearchIntegrationConfigError(
            "ES_HOST must not contain URL credentials",
        )
    if parsed.path not in ("", "/"):
        raise ElasticsearchIntegrationConfigError(
            "ES_HOST must not contain a URL path",
        )
    if parsed.query or "?" in endpoint:
        raise ElasticsearchIntegrationConfigError(
            "ES_HOST must not contain a URL query",
        )
    if parsed.fragment or "#" in endpoint:
        raise ElasticsearchIntegrationConfigError(
            "ES_HOST must not contain a URL fragment",
        )


def verify_cluster_identity(
    info: Any,
    *,
    expected_cluster_name: str,
    expected_cluster_uuid: str,
    expected_version: str = EXPECTED_ES_VERSION,
) -> dict[str, Any]:
    """Verify cluster name, UUID, and exact server version from _info."""
    body = getattr(info, "body", info)
    if not isinstance(body, dict):
        raise ElasticsearchIntegrationConfigError(
            "Elasticsearch root info did not return a JSON object",
        )

    cluster_name = body.get("cluster_name")
    cluster_uuid = body.get("cluster_uuid")
    version = body.get("version")
    server_version = version.get("number") if isinstance(version, dict) else None

    if not isinstance(cluster_uuid, str) or not cluster_uuid.strip():
        raise ElasticsearchIntegrationConfigError(
            "Elasticsearch cluster UUID is missing",
        )
    if cluster_name != expected_cluster_name:
        raise ElasticsearchIntegrationConfigError(
            f"cluster name mismatch: expected {expected_cluster_name!r}, "
            f"got {cluster_name!r}",
        )
    if cluster_uuid != expected_cluster_uuid:
        raise ElasticsearchIntegrationConfigError(
            f"cluster UUID mismatch: expected {expected_cluster_uuid!r}, "
            f"got {cluster_uuid!r}",
        )
    if server_version != expected_version:
        raise ElasticsearchIntegrationConfigError(
            f"Elasticsearch version mismatch: expected {expected_version!r}, "
            f"got {server_version!r}",
        )

    return {
        "cluster_name": cluster_name,
        "cluster_uuid": cluster_uuid,
        "server_version": server_version,
    }
