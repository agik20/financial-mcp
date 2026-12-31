import pytest

from financial_mcp.es_integration import (
    ElasticsearchIntegrationConfigError,
    require_integration_environment,
    validate_integration_endpoint,
    verify_cluster_identity,
)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://127.0.0.1:9200",
        "http://localhost:9200",
        "http://127.0.0.1:9201",
        "http://127.0.0.1:9200/path",
        "http://127.0.0.1:9200/?bad=1",
        "http://127.0.0.1:9200/#bad",
        "http://127.0.0.1:9200?",
        "http://127.0.0.1:9200#",
        "http://user:pass@127.0.0.1:9200",
    ],
)
def test_integration_endpoint_rejects_wrong_urls(endpoint):
    with pytest.raises(ElasticsearchIntegrationConfigError):
        validate_integration_endpoint(endpoint)


def test_integration_endpoint_accepts_dedicated_loopback():
    validate_integration_endpoint("http://127.0.0.1:9200")


def test_integration_environment_requires_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("FINANCIAL_MCP_ES_INTEGRATION", raising=False)
    monkeypatch.setenv("ES_HOST", "http://127.0.0.1:9200")
    monkeypatch.setenv("FINANCIAL_MCP_ES_CLUSTER_NAME", "ci-cluster")
    monkeypatch.setenv("FINANCIAL_MCP_ES_CLUSTER_UUID", "uuid-1")
    monkeypatch.setenv("ES_API_KEY", "")
    with pytest.raises(ElasticsearchIntegrationConfigError, match="required"):
        require_integration_environment()


def test_integration_environment_rejects_api_key(monkeypatch):
    monkeypatch.setenv("FINANCIAL_MCP_ES_INTEGRATION", "1")
    monkeypatch.setenv("ES_HOST", "http://127.0.0.1:9200")
    monkeypatch.setenv("FINANCIAL_MCP_ES_CLUSTER_NAME", "ci-cluster")
    monkeypatch.setenv("FINANCIAL_MCP_ES_CLUSTER_UUID", "uuid-1")
    monkeypatch.setenv("ES_API_KEY", "secret")
    with pytest.raises(ElasticsearchIntegrationConfigError, match="ES_API_KEY"):
        require_integration_environment()


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("ES_HOST", ""),
        ("FINANCIAL_MCP_ES_CLUSTER_NAME", ""),
        ("FINANCIAL_MCP_ES_CLUSTER_UUID", ""),
    ],
)
def test_integration_environment_rejects_missing_configuration(
    monkeypatch,
    variable,
    value,
):
    monkeypatch.setenv("FINANCIAL_MCP_ES_INTEGRATION", "1")
    monkeypatch.setenv("ES_HOST", "http://127.0.0.1:9200")
    monkeypatch.setenv("FINANCIAL_MCP_ES_CLUSTER_NAME", "ci-cluster")
    monkeypatch.setenv("ES_API_KEY", "")
    monkeypatch.setenv(variable, value)
    with pytest.raises(ElasticsearchIntegrationConfigError):
        require_integration_environment()


def test_cluster_identity_requires_exact_name_and_version():
    info = {
        "cluster_name": "ci-cluster",
        "cluster_uuid": "uuid-1",
        "version": {"number": "8.17.0"},
    }
    assert verify_cluster_identity(
        info,
        expected_cluster_name="ci-cluster",
        expected_cluster_uuid="uuid-1",
        expected_version="8.17.0",
    )["cluster_uuid"] == "uuid-1"


@pytest.mark.parametrize(
    ("cluster_name", "version", "match"),
    [
        ("wrong-cluster", "8.17.0", "cluster name mismatch"),
        ("ci-cluster", "8.18.0", "version mismatch"),
        ("ci-cluster", "8.17.0", "cluster UUID mismatch"),
    ],
)
def test_cluster_identity_rejects_wrong_name_or_version(
    cluster_name,
    version,
    match,
):
    cluster_uuid = "wrong-uuid" if match == "cluster UUID mismatch" else "uuid-1"
    info = {
        "cluster_name": cluster_name,
        "cluster_uuid": cluster_uuid,
        "version": {"number": version},
    }
    with pytest.raises(ElasticsearchIntegrationConfigError, match=match):
        verify_cluster_identity(
            info,
            expected_cluster_name="ci-cluster",
            expected_cluster_uuid="uuid-1",
            expected_version="8.17.0",
        )


@pytest.mark.parametrize("cluster_uuid", ["", " ", None])
def test_cluster_identity_rejects_empty_or_missing_uuid(cluster_uuid):
    info = {
        "cluster_name": "ci-cluster",
        "cluster_uuid": cluster_uuid,
        "version": {"number": "8.17.0"},
    }
    with pytest.raises(ElasticsearchIntegrationConfigError, match="UUID is missing"):
        verify_cluster_identity(
            info,
            expected_cluster_name="ci-cluster",
            expected_cluster_uuid="uuid-1",
            expected_version="8.17.0",
        )


def _configure_integration_client(monkeypatch, es_client_module):
    monkeypatch.setenv("FINANCIAL_MCP_ES_INTEGRATION", "1")
    monkeypatch.setenv("ES_HOST", "http://127.0.0.1:9200")
    monkeypatch.setenv("ES_API_KEY", "")
    monkeypatch.setenv("FINANCIAL_MCP_ES_CLUSTER_NAME", "ci-cluster")
    monkeypatch.setenv("FINANCIAL_MCP_ES_CLUSTER_UUID", "uuid-1")
    monkeypatch.setattr(es_client_module, "ES_HOST", "http://127.0.0.1:9200")
    monkeypatch.setattr(es_client_module, "ES_API_KEY", None)
    monkeypatch.setattr(
        es_client_module,
        "_install_exact_decimal_serializers",
        lambda _client: None,
    )


def test_mutating_client_is_returned_only_after_identity_verification(monkeypatch):
    import financial_mcp.es_client as es_client_module

    _configure_integration_client(monkeypatch, es_client_module)

    class FakeIndices:
        def __init__(self, events):
            self.events = events

        def create(self, **_kwargs):
            self.events.append("indices.create")

    class FakeClient:
        def __init__(self):
            self.events = []
            self.indices = FakeIndices(self.events)
            self.closed = False

        def info(self):
            self.events.append("info")
            return {
                "cluster_name": "ci-cluster",
                "cluster_uuid": "uuid-1",
                "version": {"number": "8.17.0"},
            }

        def close(self):
            self.closed = True

    client = FakeClient()
    monkeypatch.setattr(
        es_client_module,
        "Elasticsearch",
        lambda **_kwargs: client,
    )

    returned = es_client_module.create_es_client()
    assert returned is client
    assert client.events == ["info"]

    returned.indices.create(index="financial-owned-physical")
    assert client.events == ["info", "indices.create"]


@pytest.mark.parametrize(
    ("cluster_name", "cluster_uuid", "server_version", "match"),
    [
        ("wrong-cluster", "uuid-1", "8.17.0", "cluster name mismatch"),
        ("ci-cluster", "wrong-uuid", "8.17.0", "cluster UUID mismatch"),
        ("ci-cluster", "uuid-1", "8.18.0", "version mismatch"),
    ],
)
def test_mutating_client_is_not_returned_when_identity_verification_fails(
    monkeypatch,
    cluster_name,
    cluster_uuid,
    server_version,
    match,
):
    import financial_mcp.es_client as es_client_module

    _configure_integration_client(monkeypatch, es_client_module)

    class FakeIndices:
        def __init__(self):
            self.mutations = []

        def create(self, **kwargs):
            self.mutations.append(kwargs)

    class FakeClient:
        def __init__(self):
            self.indices = FakeIndices()
            self.closed = False

        def info(self):
            return {
                "cluster_name": cluster_name,
                "cluster_uuid": cluster_uuid,
                "version": {"number": server_version},
            }

        def close(self):
            self.closed = True

    client = FakeClient()
    monkeypatch.setattr(
        es_client_module,
        "Elasticsearch",
        lambda **_kwargs: client,
    )

    with pytest.raises(ElasticsearchIntegrationConfigError, match=match):
        es_client_module.create_es_client()

    assert client.closed
    assert client.indices.mutations == []


def test_sync_client_propagates_info_failure_after_closing(monkeypatch):
    import financial_mcp.es_client as es_client_module

    _configure_integration_client(monkeypatch, es_client_module)

    class InfoFailure(RuntimeError):
        pass

    class FakeClient:
        closed = False

        def info(self):
            raise InfoFailure("info failed")

        def close(self):
            self.closed = True

    client = FakeClient()
    monkeypatch.setattr(
        es_client_module,
        "Elasticsearch",
        lambda **_kwargs: client,
    )

    with pytest.raises(InfoFailure, match="info failed"):
        es_client_module.create_es_client()
    assert client.closed


def _configure_async_integration_client(monkeypatch, es_client_module):
    _configure_integration_client(monkeypatch, es_client_module)
    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: None,
    )


@pytest.mark.asyncio
async def test_async_client_requires_opt_in_when_integration_is_requested(
    monkeypatch,
):
    import financial_mcp.es_client as es_client_module

    _configure_async_integration_client(monkeypatch, es_client_module)
    monkeypatch.delenv("FINANCIAL_MCP_ES_INTEGRATION", raising=False)
    constructed = []
    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: constructed.append(True),
    )

    with pytest.raises(ElasticsearchIntegrationConfigError, match="required"):
        async with es_client_module.get_async_es_client(
            require_integration=True,
        ):
            pytest.fail("unverified client was yielded")
    assert constructed == []


@pytest.mark.asyncio
async def test_async_client_rejects_invalid_endpoint_before_construction(
    monkeypatch,
):
    import financial_mcp.es_client as es_client_module

    _configure_async_integration_client(monkeypatch, es_client_module)
    monkeypatch.setenv("ES_HOST", "http://localhost:9200")
    monkeypatch.setattr(es_client_module, "ES_HOST", "http://localhost:9200")
    constructed = []
    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: constructed.append(True),
    )

    with pytest.raises(ElasticsearchIntegrationConfigError, match="127.0.0.1"):
        async with es_client_module.get_async_es_client():
            pytest.fail("unverified client was yielded")
    assert constructed == []


@pytest.mark.asyncio
async def test_async_client_rejects_api_key_before_construction(monkeypatch):
    import financial_mcp.es_client as es_client_module

    _configure_async_integration_client(monkeypatch, es_client_module)
    monkeypatch.setenv("ES_API_KEY", "unexpected-key")
    monkeypatch.setattr(es_client_module, "ES_API_KEY", "unexpected-key")
    constructed = []
    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: constructed.append(True),
    )

    with pytest.raises(ElasticsearchIntegrationConfigError, match="ES_API_KEY"):
        async with es_client_module.get_async_es_client():
            pytest.fail("unverified client was yielded")
    assert constructed == []


@pytest.mark.parametrize(
    ("cluster_name", "cluster_uuid", "server_version", "match"),
    [
        ("wrong-cluster", "uuid-1", "8.17.0", "cluster name mismatch"),
        ("ci-cluster", "wrong-uuid", "8.17.0", "cluster UUID mismatch"),
        ("ci-cluster", "uuid-1", "8.18.0", "version mismatch"),
    ],
)
@pytest.mark.asyncio
async def test_async_client_rejects_identity_mismatch_and_closes(
    monkeypatch,
    cluster_name,
    cluster_uuid,
    server_version,
    match,
):
    import financial_mcp.es_client as es_client_module

    _configure_async_integration_client(monkeypatch, es_client_module)

    class FakeAsyncClient:
        def __init__(self):
            self.events = []
            self.closed = False

        async def info(self):
            self.events.append("info")
            return {
                "cluster_name": cluster_name,
                "cluster_uuid": cluster_uuid,
                "version": {"number": server_version},
            }

        async def close(self):
            self.closed = True
            self.events.append("close")

    client = FakeAsyncClient()
    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: client,
    )
    yielded = False

    with pytest.raises(ElasticsearchIntegrationConfigError, match=match):
        async with es_client_module.get_async_es_client():
            yielded = True

    assert not yielded
    assert client.closed
    assert client.events == ["info", "close"]


@pytest.mark.asyncio
async def test_async_client_is_yielded_only_after_identity_verification(
    monkeypatch,
):
    import financial_mcp.es_client as es_client_module

    _configure_async_integration_client(monkeypatch, es_client_module)

    class FakeAsyncClient:
        def __init__(self):
            self.events = []
            self.closed = False

        async def info(self):
            self.events.append("info")
            return {
                "cluster_name": "ci-cluster",
                "cluster_uuid": "uuid-1",
                "version": {"number": "8.17.0"},
            }

        async def close(self):
            self.events.append("close")
            self.closed = True

    client = FakeAsyncClient()
    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: client,
    )

    async with es_client_module.get_async_es_client() as returned:
        assert returned is client
        assert client.events == ["info"]
    assert client.closed
    assert client.events == ["info", "close"]


@pytest.mark.asyncio
async def test_async_client_propagates_info_failure_after_closing(monkeypatch):
    import financial_mcp.es_client as es_client_module

    _configure_async_integration_client(monkeypatch, es_client_module)

    class InfoFailure(RuntimeError):
        pass

    class FakeAsyncClient:
        closed = False

        async def info(self):
            raise InfoFailure("info failed")

        async def close(self):
            self.closed = True

    client = FakeAsyncClient()
    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: client,
    )

    with pytest.raises(InfoFailure, match="info failed"):
        async with es_client_module.get_async_es_client():
            pytest.fail("unverified client was yielded")
    assert client.closed


@pytest.mark.asyncio
async def test_async_client_preserves_production_behavior_without_opt_in(
    monkeypatch,
):
    import financial_mcp.es_client as es_client_module

    monkeypatch.setenv("FINANCIAL_MCP_ES_INTEGRATION", "0")

    class FakeAsyncClient:
        def __init__(self):
            self.info_called = False
            self.closed = False

        async def info(self):
            self.info_called = True
            raise AssertionError("production client should not verify integration identity")

        async def close(self):
            self.closed = True

    client = FakeAsyncClient()
    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: client,
    )

    async with es_client_module.get_async_es_client() as returned:
        assert returned is client
    assert not client.info_called
    assert client.closed


@pytest.mark.asyncio
async def test_async_client_preserves_operation_failure_if_close_fails(
    monkeypatch,
    caplog,
):
    import financial_mcp.es_client as es_client_module

    _configure_async_integration_client(monkeypatch, es_client_module)

    class OperationFailure(RuntimeError):
        pass

    class CloseFailure(RuntimeError):
        pass

    class FakeAsyncClient:
        async def info(self):
            return {
                "cluster_name": "ci-cluster",
                "cluster_uuid": "uuid-1",
                "version": {"number": "8.17.0"},
            }

        async def close(self):
            raise CloseFailure("close failed")

    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: FakeAsyncClient(),
    )

    with pytest.raises(OperationFailure, match="operation failed") as raised:
        async with es_client_module.get_async_es_client():
            raise OperationFailure("operation failed")

    assert isinstance(raised.value.__cause__, CloseFailure)
    assert "Failed to close Elasticsearch client after operation failed" in caplog.text


@pytest.mark.asyncio
async def test_async_client_propagates_close_failure_after_successful_body(
    monkeypatch,
):
    import financial_mcp.es_client as es_client_module

    _configure_async_integration_client(monkeypatch, es_client_module)

    class CloseFailure(RuntimeError):
        pass

    class FakeAsyncClient:
        closed = False

        async def info(self):
            return {
                "cluster_name": "ci-cluster",
                "cluster_uuid": "uuid-1",
                "version": {"number": "8.17.0"},
            }

        async def close(self):
            self.closed = True
            raise CloseFailure("close failed")

    client = FakeAsyncClient()
    monkeypatch.setattr(
        es_client_module,
        "AsyncElasticsearch",
        lambda **_kwargs: client,
    )

    with pytest.raises(CloseFailure, match="close failed"):
        async with es_client_module.get_async_es_client() as returned:
            assert returned is client

    assert client.closed


def test_non_integration_client_keeps_existing_ping_behavior(monkeypatch):
    import financial_mcp.es_client as es_client_module

    monkeypatch.setenv("FINANCIAL_MCP_ES_INTEGRATION", "0")

    class FakeClient:
        def __init__(self):
            self.pinged = False

        def ping(self):
            self.pinged = True
            return True

    client = FakeClient()
    monkeypatch.setattr(
        es_client_module,
        "Elasticsearch",
        lambda **_kwargs: client,
    )
    monkeypatch.setattr(
        es_client_module,
        "_install_exact_decimal_serializers",
        lambda _client: None,
    )

    assert es_client_module.create_es_client() is client
    assert client.pinged
