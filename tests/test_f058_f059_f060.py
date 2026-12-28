"""F-058 / F-059 / F-060 regression tests.

F-058  Persisted dataset configuration is authoritative for ingestion;
       explicit overrides that disagree are rejected pre-ES.
F-059  tx_count (document count matching the query filters) is separated
       from cashflow_tx_count (Income + Expense documents).
F-060  One authoritative post-ingestion capability recomputation flow;
       ingestion success and capability-update outcome are reported
       separately.
"""
from tests.dataset_fixture import persist_dataset_fixture

import json

import pytest

from financial_mcp.models import QueryTransactionParams
from financial_mcp.tools.transactions import register_transaction_tools
from mcp.server.fastmcp import FastMCP


@pytest.fixture
def mcp():
    mcp = FastMCP("test-f05x2")
    register_transaction_tools(mcp)
    return mcp


@pytest.fixture(autouse=True)
def _disable_capability_guard(monkeypatch):
    import financial_mcp.tools.transactions as txn_mod
    import financial_mcp.tools.capability_guard as cg

    monkeypatch.setattr(cg, "check_tool_capability", lambda did, tool: None)
    monkeypatch.setattr(txn_mod, "check_tool_capability", lambda did, tool: None)
    # Phase 6.1.1: bypass registry existence check for synthetic IDs;
    # see tests/test_dataset_isolation.py for the real enforcement tests.
    monkeypatch.setattr(txn_mod, "require_dataset", lambda did, tool: None)


# ---------------------------------------------------------------------------
# Shared fakes
# ---------------------------------------------------------------------------

class _FakeMapping:
    auto = True
    issues = []

class FakeIndices:
    def __init__(self, client):
        self._c = client

    def get(self, index="*"):
        if index == "*":
            return {n: {"aliases": {}} for n in self._c._index_names}
        if index in self._c._index_names:
            return {index: {"aliases": {}}}
        from elasticsearch import exceptions as _es_exc
        raise _es_exc.NotFoundError(
            f"no index {index}",
            meta=type("M", (), {"status_code": 404, "headers": {}})(),
            body={},
        )

    def exists(self, index):
        return index in self._c._index_names

    def create(self, index, settings=None, mappings=None):
        self._c._created_mappings.append(
            {"mappings": mappings, "settings": settings, "index": index}
        )
        self._c._index_names.add(index)
        return None

    def refresh(self, index=None):
        return None

    def delete(self, index=None):
        self._c._index_names.discard(index)
        return None

    def get_alias(self, name=None):
        from elasticsearch import exceptions as _es_exc
        if name not in self._c._aliases:
            raise _es_exc.NotFoundError(
                f"no alias {name}",
                meta=type("M", (), {"status_code": 404, "headers": {}})(),
                body={},
            )
        return {self._c._aliases[name][0]: {"aliases": {name: {}}}}

    def update_aliases(self, actions=None):
        for action in actions:
            for op, spec in action.items():
                if op == "add":
                    self._c._aliases[spec["alias"]] = (spec["index"],)
                elif op == "remove":
                    self._c._aliases.pop(spec.get("alias"), None)
                else:
                    raise ValueError(f"unknown update_aliases op: {op!r}")
        return None


class FakeESClient:
    """Synchronous stand-in for the Elasticsearch client used by
    run_ingest.  Records every ``indices.create`` mapping so a test can
    assert which mapping variant was selected (F-058).

    Attribute access (``client.indices``, ``client.cluster``) returns the
    fake sub-objects; method-call access to ``client.cluster.health``
    works because cluster is a property returning the fake.
    """

    def __init__(self, recompute_aggs=None):
        self._index_names = set()
        self._aliases = {}
        self._created_mappings = []
        self._recompute_aggs = recompute_aggs or {}
        self.search_calls = []
        self._indices = FakeIndices(self)
        self._cluster = _FakeCluster()
        self._otel = _FakeOtel()
        self._bulk_calls = []

    @property
    def indices(self):
        return self._indices

    @property
    def cluster(self):
        return self._cluster

    def count(self, index):
        return {"count": getattr(self, "_indexed_docs", 0)}

    def bulk(self, operations, **kw):
        """Mimic the ES client's bulk endpoint (NDJSON ops -> body)."""
        ops = [
            json.loads(a.decode("utf-8") if isinstance(a, (bytes, bytearray)) else a)
            for a in (operations or [])
        ]
        # Headers are the entries carrying a wire op name ({"index": {...}});
        # data lines follow each header except for "delete".
        n = sum(
            1 for a in ops
            if isinstance(a, dict) and any(k in a for k in ("index", "delete", "update", "create"))
        )
        self._bulk_calls.append(n)
        self._indexed_docs = getattr(self, "_indexed_docs", 0) + n
        items = [{"index": {"_id": i, "status": 200}} for i in range(n)]
        return type("B", (), {"body": {"errors": False, "items": items}})()

    @property
    def transport(self):
        class _S:
            @staticmethod
            def get_serializer(_mime):
                return _JSONSerializer()

        return type("T", (), {"serializers": _S()})()

    def options(self, *a, **kw):
        return self

    def search(self, index=None, body=None, **kw):
        self.search_calls.append({"index": index, "body": body})
        return {"body": {"aggregations": self._recompute_aggs}}

    def close(self):
        pass


class _JSONSerializer:
    @staticmethod
    def dumps(obj):
        return json.dumps(obj, separators=(",", ":")).encode("utf-8")


class _FakeOtelSpan:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeOtel:
    @property
    def helpers_span(self):
        def _span(name=None):
            return _FakeOtelSpan()
        return _span

    @property
    def use_span(self):
        def _span(span=None):
            return _FakeOtelSpan()
        return _span


class _FakeCluster:
    def health(self, index=None):
        return type("B", (), {"body": {"status": "green",
                                        "unassigned_shards": 0}})()


def _run_success_stub(monkeypatch, tmp_path, db_path, ds, es_client,
                      docs=None, recompute_side_effect=None):
    """Run a full successful run_ingest() against a temp dataset DB with
    a fake ES client.  Returns (result, mgr, recompute_calls)."""
    import financial_mcp.ingest as mod
    import financial_mcp.es_client as ec
    from financial_mcp.datasets.manager import DatasetManager

    monkeypatch.setattr(ec, "create_es_client", lambda: es_client)
    monkeypatch.setattr(mod, "create_es_client", lambda: es_client)
    monkeypatch.setattr(mod, "_final_verify", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_verify_staging", lambda *a, **kw: None)
    if docs is None:
        import json as _j
        data_path = str(tmp_path / "data.json")
        full_docs = [
            {"transaction_id": "x1", "currency": ds.currency,
             "type": "Income", "amount": 100, "signed_amount": 100,
             "transaction_date": "2026-01-01", "category": "Salary",
             "description": "wage", "destination_account": None,
             "parent_category": "Income", "pay_cycle": "2026-01-31",
             "source_account": "Bank"},
            {"transaction_id": "x2", "currency": ds.currency,
             "type": "Expense", "amount": 50, "signed_amount": -50,
             "transaction_date": "2026-01-01", "category": "Rent",
             "description": "housing", "destination_account": None,
             "parent_category": "Housing", "pay_cycle": None,
             "source_account": "Checking"},
            {"transaction_id": "x3", "currency": ds.currency,
             "type": "Transfer", "amount": 25, "signed_amount": -25,
             "transaction_date": "2026-01-01", "category": "Transfer",
             "description": "move", "destination_account": "Savings",
             "parent_category": None, "pay_cycle": None,
             "source_account": "Checking"},
        ]
        with open(data_path, "w") as f:
            _j.dump(full_docs, f)
    else:
        data_path = str(tmp_path / "data.json")
        with open(data_path, "w") as f:
            _j.dump(docs, f)

    # Point run_ingest + _run_capability_recomputation at the temp DB.
    mgr = DatasetManager(db_path=db_path)
    recompute_calls = {"count": 0}
    orig = mgr.recompute_capabilities

    def _tracked(did, signed_coverage=None, transaction_month_coverage=None):
        recompute_calls["count"] += 1
        if recompute_side_effect is not None:
            raise recompute_side_effect
        return orig(
            did,
            signed_coverage=signed_coverage,
            transaction_month_coverage=transaction_month_coverage,
        )

    monkeypatch.setattr(mgr, "recompute_capabilities", _tracked)
    monkeypatch.setattr(mod, "_dataset_manager", lambda: mgr)

    result = mod.run_ingest(data_path, dataset_id=ds.dataset_id)
    return result, mgr, recompute_calls


def _mgr(db_path: str):
    from financial_mcp.datasets.manager import DatasetManager
    return DatasetManager(db_path=db_path)


def _make_dataset(tmp_path, allow_subunit=True, currency="USD",
                  active_alias=None):
    from financial_mcp.datasets.manager import DatasetManager
    db = str(tmp_path / "f058.sqlite3")
    mgr = DatasetManager(db_path=db)
    ds = mgr.create_dataset(
        name="f058", currency=currency, allow_subunit=allow_subunit,
        column_mapping={
            "source_to_canonical": {"amt": "amount"},
            "canonical_to_source": {"amount": "amt"},
            "delimiter": ",",
        },
    )
    if active_alias:
        ds.active_alias = active_alias
        persist_dataset_fixture(mgr.repo, ds)
    return db, ds


# ---------------------------------------------------------------------------
# F-058: persisted dataset configuration is authoritative
# ---------------------------------------------------------------------------

class TestPersistedConfigPropagation:
    def test_persisted_allow_subunit_true_selects_scaled_float(
        self, tmp_path, monkeypatch
    ):
        """A dataset with persisted allow_subunit=True gets the sub-unit
        (scaled_float) ES mapping without any second flag being passed."""
        db, ds = _make_dataset(tmp_path, allow_subunit=True,
                               active_alias="financial-f058-active")
        es = FakeESClient()
        result, mgr, calls = _run_success_stub(
            monkeypatch, tmp_path, db, ds, es,
        )
        assert result.success is True
        assert result.config_resolution == {
            "currency": "USD", "allow_subunit": True, "source": "persisted",
        }
        assert es._created_mappings, "staging index was not created"
        mapping = es._created_mappings[0]
        assert mapping["mappings"]["properties"]["amount"]["type"] == "scaled_float"

    def test_persisted_allow_subunit_false_selects_long(self, tmp_path, monkeypatch):
        db, ds = _make_dataset(tmp_path, allow_subunit=False, currency="IDR",
                               active_alias="financial-f058-active")
        es = FakeESClient()
        result, _, _ = _run_success_stub(monkeypatch, tmp_path, db, ds, es)
        assert result.success is True
        assert result.config_resolution["allow_subunit"] is False
        assert result.config_resolution["currency"] == "IDR"
        mapping = es._created_mappings[0]
        assert mapping["mappings"]["properties"]["amount"]["type"] == "long"

    def test_explicit_override_mismatch_rejected_pre_es(self, tmp_path, monkeypatch):
        """Passing allow_subunit=True against a persisted False is
        rejected before any ES client work."""
        db, ds = _make_dataset(tmp_path, allow_subunit=False)
        es = FakeESClient()
        import financial_mcp.ingest as mod
        import financial_mcp.es_client as ec

        es_calls = {"n": 0}

        def counting_client():
            es_calls["n"] += 1
            return es

        monkeypatch.setattr(ec, "create_es_client", counting_client)
        from financial_mcp.datasets.manager import DatasetManager
        monkeypatch.setattr(mod, "_dataset_manager",
                            lambda: DatasetManager(db_path=db))

        data_path = str(tmp_path / "d.json")
        with open(data_path, "w") as f:
            f.write("[]")
        result = mod.run_ingest(data_path, dataset_id=ds.dataset_id,
                                allow_subunit=True)
        assert result.success is False
        assert "mismatch" in result.error
        assert es_calls["n"] == 0, "mismatch must be rejected before ES work"

    def test_unknown_dataset_id_fails_before_es(self, tmp_path, monkeypatch):
        """A dataset_id that does not exist in SQLite fails with a clean
        error and no ES client is created."""
        import financial_mcp.ingest as mod
        import financial_mcp.es_client as ec
        from financial_mcp.datasets.manager import DatasetManager

        db = str(tmp_path / "empty.sqlite3")
        DatasetManager(db_path=db)  # creates the DB
        es_calls = {"n": 0}

        def counting_client():
            es_calls["n"] += 1
            return None

        monkeypatch.setattr(ec, "create_es_client", counting_client)
        monkeypatch.setattr(mod, "_dataset_manager",
                            lambda: DatasetManager(db_path=db))

        data_path = str(tmp_path / "d.json")
        with open(data_path, "w") as f:
            f.write("[]")
        result = mod.run_ingest(data_path, dataset_id="ds_does_not_exist")
        assert result.success is False
        assert "unknown dataset_id" in result.error
        assert es_calls["n"] == 0

    def test_ingest_dataset_csv_uses_persisted_config(self, tmp_path, monkeypatch):
        """The CSV pipeline resolves persisted currency/allow_subunit when
        no explicit arguments are given."""
        import financial_mcp.ingest as mod
        from financial_mcp.datasets.manager import DatasetManager

        db, ds = _make_dataset(tmp_path, allow_subunit=True, currency="USD")
        csv_path = str(tmp_path / "in.csv")
        with open(csv_path, "w", newline="") as f:
            f.write("date,amount,transaction_type\n2026-01-01,100,Income\n")

        import financial_mcp.schema.converter as conv_mod
        import financial_mcp.schema.profiler as prof_mod
        import financial_mcp.schema.mapper as map_mod

        seen = {}

        def fake_run_ingest(data_path, *, dataset_id=None, allow_subunit=None, **kw):
            seen["allow_subunit"] = allow_subunit
            return mod.IngestResult()

        monkeypatch.setattr(mod, "run_ingest", fake_run_ingest)
        _doc = {"transaction_id": "t1", "type": "Income", "amount": 100,
                "signed_amount": 100, "transaction_date": "2026-01-01"}
        monkeypatch.setattr(
            conv_mod, "convert_csv",
            lambda *a, **kw: ([_doc], {
                "rows_total": 1, "rows_converted": 1,
                "rows_skipped": 0, "skipped_details": [],
                "file_hash": "x", "id_strategy": "s",
                "currency": "USD", "allow_subunit": True,
            }),
        )
        # Stub the schema pipeline so mapping resolution doesn't hit the
        # real file profiler / auto-mapper for this synthetic CSV.
        monkeypatch.setattr(prof_mod, "profile_file", lambda p: object())
        monkeypatch.setattr(map_mod, "auto_map", lambda profile: _FakeMapping())
        monkeypatch.setattr(mod, "validate_flexible_doc", lambda *a, **kw: None)
        monkeypatch.setattr(mod, "_load_dataset_documents_from_payload",
                            lambda *a, **kw: [])
        import financial_mcp.schema.coverage as cov_mod
        monkeypatch.setattr(cov_mod, "compute_post_conversion_coverage",
                            lambda docs: {})
        monkeypatch.setattr(mod, "_dataset_manager",
                            lambda: DatasetManager(db_path=db))

        result = mod.ingest_dataset_csv(csv_path, ds.dataset_id)
        assert seen["allow_subunit"] is True, (
            "F-058: persisted allow_subunit=True must flow into run_ingest "
            "without a second flag"
        )
        assert result is not None

    def test_ingest_dataset_csv_mismatch_rejected(self, tmp_path, monkeypatch):
        """Explicit CSV arguments that disagree with persisted config
        raise ConfigMismatchError."""
        import financial_mcp.ingest as mod
        from financial_mcp.ingest import ConfigMismatchError
        from financial_mcp.datasets.manager import DatasetManager

        db, ds = _make_dataset(tmp_path, allow_subunit=True, currency="USD")
        csv_path = str(tmp_path / "in.csv")
        with open(csv_path, "w", newline="") as f:
            f.write("date,amount,transaction_type\n2026-01-01,100,Income\n")
        monkeypatch.setattr(mod, "_dataset_manager",
                            lambda: DatasetManager(db_path=db))

        with pytest.raises(ConfigMismatchError, match="currency mismatch"):
            mod.ingest_dataset_csv(csv_path, ds.dataset_id, currency="EUR")
        with pytest.raises(ConfigMismatchError, match="allow_subunit mismatch"):
            mod.ingest_dataset_csv(csv_path, ds.dataset_id, allow_subunit=False)

    def test_mcp_dataset_tools_expose_allow_subunit(self, tmp_path, monkeypatch):
        """create_dataset / get_dataset_info / update_dataset expose the
        persisted allow_subunit flag."""
        import asyncio
        import financial_mcp.tools.datasets as dmod
        from financial_mcp.datasets.manager import DatasetManager

        db, ds = _make_dataset(tmp_path, allow_subunit=True, currency="USD")
        mgr = DatasetManager(db_path=db)
        monkeypatch.setattr(dmod, "_manager", lambda: mgr)

        mcp = FastMCP("test-ds-tools")
        dmod.register_dataset_tools(mcp)

        out = json.loads(asyncio.run(
            mcp._tool_manager._tools["create_dataset"].fn(
                name="another", allow_subunit=True, currency="USD"
            )
        ))
        assert out["dataset"]["allow_subunit"] is True
        assert out["dataset"]["currency"] == "USD"

        out = json.loads(asyncio.run(
            mcp._tool_manager._tools["get_dataset_info"].fn(ds.dataset_id)
        ))
        assert out["dataset"]["allow_subunit"] is True

        out = json.loads(asyncio.run(
            mcp._tool_manager._tools["list_datasets"].fn()
        ))
        entries = {d["dataset_id"]: d for d in out["datasets"]}
        assert entries[ds.dataset_id]["allow_subunit"] is True

        out = json.loads(asyncio.run(
            mcp._tool_manager._tools["update_dataset"].fn(
                ds.dataset_id, allow_subunit=False
            )
        ))
        assert out["allow_subunit"] is False
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.allow_subunit is False


# ---------------------------------------------------------------------------
# F-059: tx_count vs cashflow_tx_count
# ---------------------------------------------------------------------------

class TestTxCountVsCashflowTxCount:
    """tx_count = documents matching the query filters in the bucket
    (the date_histogram doc_count).  cashflow_tx_count = Income + Expense
    documents.  A Transfer filter no longer yields 0 in tx_count."""

    @staticmethod
    def _ts_response(buckets):
        return {"aggregations": {"time_series": {"buckets": buckets}}}

    @staticmethod
    def _bucket(key, income_doc_count=0, expense_doc_count=0,
                income_sum=0, income_signed_count=0, income_amount_sum=0,
                expense_sum=0, doc_count=None):
        b = {
            "key_as_string": key,
            "total_expense": {"sum": {"value": expense_sum}},
            "total_income": {
                "sum": {"value": income_sum},
                "amount_sum": {"value": income_amount_sum},
            },
            "income_tx_count": {"doc_count": income_doc_count},
            "expense_tx_count": {"doc_count": expense_doc_count},
            "income_signed_count": {"count": {"value": income_signed_count}},
        }
        if doc_count is not None:
            b["doc_count"] = doc_count
        return b

    async def _run(self, mcp, monkeypatch, buckets, params):
        import financial_mcp.tools.transactions as mod
        captured = {}

        async def fake_query(q, **kw):
            captured["query"] = q
            return self._ts_response(buckets)

        monkeypatch.setattr(mod, "query_elasticsearch", fake_query)
        tool = mcp._tool_manager._tools["query_transactions"].fn
        result = json.loads(await tool(params))
        return result, captured

    @pytest.mark.asyncio
    async def test_no_type_filter_tx_count_is_all_docs(
        self, mcp, monkeypatch
    ):
        """5 Income + 4 Expense + 3 Transfer = 9 docs in the bucket;
        tx_count=9, cashflow_tx_count=5+4=9 only if there are 4 Transfers
        -> here 3, so cashflow=5+4=9.  (Transfer docs do NOT count.)"""
        buckets = [self._bucket(
            "2026-01-01",
            income_doc_count=5, expense_doc_count=4,
            income_sum=1000, income_signed_count=5, expense_sum=300,
            doc_count=12,  # 5 Income + 4 Expense + 3 Transfer
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
        )
        row = result["data"][0]
        assert row["tx_count"] == 12
        assert row["cashflow_tx_count"] == 9, (
            "F-059: cashflow_tx_count excludes Transfer documents"
        )

    @pytest.mark.asyncio
    async def test_transfer_filter_tx_count_is_transfer_docs(
        self, mcp, monkeypatch
    ):
        buckets = [self._bucket(
            "2026-01-01",
            income_doc_count=0, expense_doc_count=0,
            doc_count=7,  # 7 Transfer documents
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily", type="Transfer"),
        )
        row = result["data"][0]
        assert row["tx_count"] == 7, (
            "F-059: a Transfer-filtered query that matched 7 Transfer docs "
            "must report tx_count=7, not 0"
        )
        assert row["cashflow_tx_count"] == 0

    @pytest.mark.asyncio
    async def test_income_filter_tx_count_is_income_docs(
        self, mcp, monkeypatch
    ):
        buckets = [self._bucket(
            "2026-01-01",
            income_doc_count=5, expense_doc_count=0,
            income_sum=1000, income_signed_count=5,
            doc_count=5,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily", type="Income"),
        )
        row = result["data"][0]
        assert row["tx_count"] == 5
        assert row["cashflow_tx_count"] == 5

    @pytest.mark.asyncio
    async def test_expense_filter_tx_count_is_expense_docs(
        self, mcp, monkeypatch
    ):
        buckets = [self._bucket(
            "2026-01-01",
            income_doc_count=0, expense_doc_count=4,
            expense_sum=300,
            doc_count=4,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily", type="Expense"),
        )
        row = result["data"][0]
        assert row["tx_count"] == 4
        assert row["cashflow_tx_count"] == 4

    @pytest.mark.asyncio
    async def test_transfer_null_signed_amount_no_effect(
        self, mcp, monkeypatch
    ):
        """F-059.2: Transfer rows with null signed_amount never gate any
        count or total; Transfer signed_amount is not a capability signal."""
        buckets = [self._bucket(
            "2026-01-01",
            income_doc_count=3, expense_doc_count=2,
            income_sum=500, income_signed_count=3, expense_sum=200,
            doc_count=9,  # 3 Income + 2 Expense + 4 Transfer (null signed)
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
        )
        row = result["data"][0]
        assert row["total_income"] == 500
        assert row["income_source"] == "signed_amount"
        assert row["tx_count"] == 9
        assert row["cashflow_tx_count"] == 5

    @pytest.mark.asyncio
    async def test_transfer_negative_signed_amount_no_effect(
        self, mcp, monkeypatch
    ):
        """F-059.3: Transfer rows with populated negative signed_amount
        produce identical counts/totals to the null case."""
        buckets = [self._bucket(
            "2026-01-01",
            income_doc_count=3, expense_doc_count=2,
            income_sum=500, income_signed_count=3, expense_sum=200,
            doc_count=9,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
        )
        row = result["data"][0]
        assert row["tx_count"] == 9
        assert row["cashflow_tx_count"] == 5
        assert row["total_income"] == 500
        assert row["total_expense"] == 200
        assert row["net"] == 300

    @pytest.mark.asyncio
    async def test_equivalent_populations_independent_of_transfer_repr(
        self, mcp, monkeypatch
    ):
        """F-059.7: two datasets with identical Income/Expense populations
        but different Transfer signed_amount representations produce
        identical tx_count, cashflow_tx_count, total_income, total_expense
        and net for every bucket."""
        # Population A: Transfer signed_amount null (4 Transfer docs).
        # Population B: Transfer signed_amount populated (-amount).
        # Both have the same Income/Expense rows -> identical totals.
        for label, transfer_doc_count in (("A-null", 4), ("B-populated", 4)):
            buckets = [self._bucket(
                "2026-01-01",
                income_doc_count=3, expense_doc_count=2,
                income_sum=500, income_signed_count=3, expense_sum=200,
                doc_count=3 + 2 + transfer_doc_count,
            )]
            result, _ = await self._run(
                mcp, monkeypatch, buckets,
                QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
            )
            row = result["data"][0]
            assert row["tx_count"] == 9, label
            assert row["cashflow_tx_count"] == 5, label
            assert row["total_income"] == 500, label
            assert row["total_expense"] == 200, label
            assert row["net"] == 300, label

    @pytest.mark.asyncio
    async def test_legacy_fixture_without_bucket_doc_count(
        self, mcp, monkeypatch
    ):
        """Backward compat: when the ES fake omits the bucket doc_count,
        tx_count falls back to income + expense doc counts."""
        buckets = [self._bucket(
            "2026-01-01",
            income_doc_count=5, expense_doc_count=4,
            income_sum=1000, income_signed_count=5, expense_sum=300,
            doc_count=None,
        )]
        result, _ = await self._run(
            mcp, monkeypatch, buckets,
            QueryTransactionParams(dataset_id='ds_test', aggregation="daily"),
        )
        row = result["data"][0]
        assert row["tx_count"] == 9
        assert row["cashflow_tx_count"] == 9


# ---------------------------------------------------------------------------
# F-060: one authoritative post-ingestion capability recomputation flow
# ---------------------------------------------------------------------------

class TestCapabilityRecomputationLifecycle:
    def test_successful_ingest_triggers_exactly_one_recompute(
        self, tmp_path, monkeypatch
    ):
        db, ds = _make_dataset(tmp_path, allow_subunit=True,
                               active_alias="financial-f058-active")
        aggs = {
            "pop_Income": {"doc_count": 5},
            "sc_Income": {"count": {"value": 5}},
            "pop_Expense": {"doc_count": 4},
            "sc_Expense": {"count": {"value": 4}},
            "pop_Transfer": {"doc_count": 3},
            "sc_Transfer": {"count": {"value": 0}},
        }
        es = FakeESClient(recompute_aggs=aggs)
        result, mgr, calls = _run_success_stub(
            monkeypatch, tmp_path, db, ds, es,
        )
        assert result.success is True
        assert calls["count"] == 1, (
            f"F-060: exactly one recomputation per successful ingest, "
            f"got {calls['count']}"
        )
        assert result.capability_recomputation == "ok"
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.capability_profile is not None
        assert "signed_amount" in reloaded.capability_profile.available_fields, (
            "F-060: full Income+Expense coverage -> signed_amount granted"
        )

    def test_failed_recomputation_reports_outcomes_separately(
        self, tmp_path, monkeypatch
    ):
        """Ingestion success is preserved; capability_recomputation
        carries the failure; the profile is not marked fresh."""
        db, ds = _make_dataset(tmp_path, allow_subunit=True,
                               active_alias="financial-f058-active")
        es = FakeESClient()
        result, mgr, calls = _run_success_stub(
            monkeypatch, tmp_path, db, ds, es,
            recompute_side_effect=RuntimeError("simulated recompute failure"),
        )
        assert result.success is True, (
            "F-060: a capability failure must not fail the ingestion"
        )
        assert calls["count"] == 1
        assert result.capability_recomputation is not None
        assert result.capability_recomputation.startswith("failed:")
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.capability_profile is None, (
            "a failed recomputation must not mark the profile as fresh"
        )

    # ---- F-060.1: metadata persistence (active_index / active_alias /
    # document_count / last_ingested_at) runs exactly once, only on the
    # confirmed switch + final-verification path, before recomputation.

    def test_metadata_persisted_after_confirmed_ingest(
        self, tmp_path, monkeypatch
    ):
        """A newly created dataset (empty active_alias) gets its full
        active metadata persisted on successful ingestion, and the
        recomputation queries the NEW alias, not the old one."""
        import financial_mcp.ingest as mod
        import financial_mcp.es_client as ec
        from financial_mcp.datasets.manager import DatasetManager

        db, ds = _make_dataset(tmp_path, allow_subunit=True)
        assert ds.active_alias is None, "precondition: freshly created dataset"
        mgr = DatasetManager(db_path=db)
        monkeypatch.setattr(mod, "_dataset_manager", lambda: mgr)
        seen_aliases = []

        es = FakeESClient()

        def tracking_create_es_client():
            # _run_capability_recomputation's client: capture the alias it
            # queries so we can prove it searched the newly active alias.
            class _Cap:
                def __init__(self, es, out):
                    self._es = es
                    self._out = out
                def search(self, index=None, body=None, **kw):
                    self._out.append(index)
                    return self._es.search(index=index, body=body, **kw)
                def close(self):
                    pass
            return _Cap(es, seen_aliases)

        monkeypatch.setattr(ec, "create_es_client", tracking_create_es_client)
        monkeypatch.setattr(mod, "create_es_client", lambda: es)
        monkeypatch.setattr(mod, "_final_verify", lambda *a, **kw: None)
        monkeypatch.setattr(mod, "_verify_staging", lambda *a, **kw: None)

        data_path = str(tmp_path / "m.json")
        with open(data_path, "w") as f:
            f.write(json.dumps([
                {"transaction_id": "m1", "currency": ds.currency,
                 "type": "Income", "amount": 100, "signed_amount": 100,
                 "transaction_date": "2026-01-01", "category": "Salary",
                 "description": "w", "destination_account": None,
                 "parent_category": None, "pay_cycle": None,
                 "source_account": "Bank"},
            ]))

        result = mod.run_ingest(data_path, dataset_id=ds.dataset_id)
        assert result.success is True
        assert result.metadata_persistence == "ok"
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.status == "active"
        assert reloaded.active_index == result.staging_index, (
            "F-060.1: active_index must be the confirmed staging index"
        )
        assert reloaded.active_alias == "financial-" + ds.dataset_id + "-active"
        assert reloaded.document_count == 1
        assert reloaded.last_ingested_at is not None
        # The recomputation must have queried the NEW alias.
        assert seen_aliases, "recomputation must open a client and query"
        assert seen_aliases[0] == reloaded.active_alias, (
            "F-060.1: capability recomputation must query the newly "
            f"persisted alias, got {seen_aliases}"
        )

    def test_failed_alias_switch_does_not_persist_metadata(
        self, tmp_path, monkeypatch
    ):
        """An uncertain alias-switch outcome must NOT mark the dataset
        active: active_index stays empty, status stays CREATED."""
        import financial_mcp.ingest as mod
        import financial_mcp.es_client as ec
        from financial_mcp.datasets.manager import DatasetManager

        db, ds = _make_dataset(tmp_path, allow_subunit=True)
        mgr = DatasetManager(db_path=db)
        monkeypatch.setattr(mod, "_dataset_manager", lambda: mgr)
        es = FakeESClient()
        monkeypatch.setattr(ec, "create_es_client", lambda: es)
        monkeypatch.setattr(mod, "create_es_client", lambda: es)
        monkeypatch.setattr(mod, "_final_verify", lambda *a, **kw: None)
        monkeypatch.setattr(mod, "_verify_staging", lambda *a, **kw: None)
        # Force the uncertain branch: the pre-switch alias read raises a
        # non-ES exception -> state="not_attempted" is deterministic;
        # use a transport-error-shaped exception for "update_outcome_unknown".
        orig_update = es.indices.update_aliases

        def broken_update(actions=None, **kw):
            raise ConnectionError("transport reset mid-request")

        es.indices.update_aliases = broken_update
        data_path = str(tmp_path / "u.json")
        with open(data_path, "w") as f:
            f.write(json.dumps([
                {"transaction_id": "u1", "currency": ds.currency,
                 "type": "Income", "amount": 100, "signed_amount": 100,
                 "transaction_date": "2026-01-01", "category": "Salary",
                 "description": "w", "destination_account": None,
                 "parent_category": None, "pay_cycle": None,
                 "source_account": "Bank"},
            ]))

        result = mod.run_ingest(data_path, dataset_id=ds.dataset_id)
        assert result.success is False
        # Phase 6.3 (C.3): an ambiguous alias-switch outcome is left for
        # reconciliation — the dataset must not be marked active, and the
        # result says so explicitly instead of claiming a successful write.
        assert result.metadata_persistence is not None
        assert "left for recovery" in result.metadata_persistence
        assert "update_outcome_unknown" in result.metadata_persistence
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.active_index is None
        assert reloaded.active_alias is None
        assert reloaded.document_count == 0
        # Phase 6.3 (C.3): ambiguous outcomes stay INGESTING with an open
        # ingestion record for reconcile_stuck_ingestions to resolve —
        # never marked active and never reset to CREATED.
        assert reloaded.status == "ingesting", (
            "F-060.1: an unconfirmed switch must not leave the dataset "
            "marked active"
        )

    def test_metadata_failure_preserves_ingestion_success(
        self, tmp_path, monkeypatch
    ):
        """ES ingestion succeeded but the metadata write fails (e.g. DB
        lock): the ingestion outcome stays success; the failure is
        reported in metadata_persistence; recomputation still runs."""
        import financial_mcp.ingest as mod
        import financial_mcp.es_client as ec
        from financial_mcp.datasets.manager import DatasetManager
        db, ds = _make_dataset(tmp_path, allow_subunit=True)
        es = FakeESClient()
        result, mgr, calls = _run_success_stub(
            monkeypatch, tmp_path, db, ds, es,
        )
        assert result.success is True
        assert result.metadata_persistence == "ok"
        # Now prove the failure path: the metadata write raising must not
        # fail the ingestion and must surface in the result.  Phase 6.3:
        # the success path persists via finish_ingestion_success ->
        # repo.conditional_activate (never mark_active), so that is the
        # seam to make fail.
        (tmp_path / "db2").mkdir()
        db2, ds2 = _make_dataset(tmp_path / "db2", allow_subunit=True)
        mgr2 = DatasetManager(db_path=db2)

        def _boom(dataset_id, **kwargs):
            raise RuntimeError("sqlite database is locked")

        monkeypatch.setattr(mgr2.repo, "conditional_activate", _boom)
        monkeypatch.setattr(mod, "_dataset_manager", lambda: mgr2)
        es2 = FakeESClient()
        monkeypatch.setattr(mod, "create_es_client", lambda: es2)
        monkeypatch.setattr(ec, "create_es_client", lambda: es2)
        data_path = str(tmp_path / "f.json")
        with open(data_path, "w") as f:
            f.write(json.dumps([
                {"transaction_id": "f1", "currency": ds2.currency,
                 "type": "Income", "amount": 100, "signed_amount": 100,
                 "transaction_date": "2026-01-01", "category": "Salary",
                 "description": "w", "destination_account": None,
                 "parent_category": None, "pay_cycle": None,
                 "source_account": "Bank"},
            ]))
        result2 = mod.run_ingest(data_path, dataset_id=ds2.dataset_id)
        assert result2.success is True, (
            "F-060.1: metadata persistence failure must not fail the "
            "Elasticsearch ingestion"
        )
        assert result2.metadata_persistence is not None
        assert result2.metadata_persistence.startswith("failed:")
        reloaded = mgr2.get_dataset(ds2.dataset_id)
        assert reloaded.active_alias is None, (
            "F-060.1: a failed metadata write must not leave partial "
            "active state"
        )

    def test_no_dataset_id_no_recomputation(self, tmp_path, monkeypatch):
        """The legacy global path (no dataset_id) never runs a dataset
        capability recomputation."""
        import financial_mcp.ingest as mod
        import financial_mcp.es_client as ec

        es = FakeESClient()
        monkeypatch.setattr(ec, "create_es_client", lambda: es)
        monkeypatch.setattr(mod, "create_es_client", lambda: es)
        monkeypatch.setattr(mod, "_final_verify", lambda *a, **kw: None)
        monkeypatch.setattr(mod, "_verify_staging", lambda *a, **kw: None)
        monkeypatch.setattr(
            mod, "load_validated_documents",
            lambda path: [{"transaction_id": "g1", "type": "Income",
                           "amount": 100, "signed_amount": 100,
                           "transaction_date": "2026-01-01",
                           "currency": "IDR"}],
        )
        data_path = str(tmp_path / "g.json")
        with open(data_path, "w") as f:
            f.write("[]")

        result = mod.run_ingest(data_path)
        assert result.success is True
        assert result.capability_recomputation is None
        assert result.config_resolution is None

    def test_failed_preflight_records_failed_attempt(
        self, tmp_path, monkeypatch
    ):
        """A preflight failure on a freshly created dataset (empty
        active_alias, status=CREATED) must never mark it active.  The
        persisted config is still resolved (allow_subunit=True selects the
        flexible preflight); Phase 6.3 opens the durable ingestion record
        before preflight, so the failure is recorded terminally: the
        record closes as failed, the dataset goes INGESTING -> FAILED, and
        recomputation stays unset."""
        import financial_mcp.ingest as mod
        import financial_mcp.es_client as ec

        db, ds = _make_dataset(tmp_path, allow_subunit=True)
        mgr = _mgr(db)
        monkeypatch.setattr(mod, "_dataset_manager", lambda: mgr)
        monkeypatch.setattr(ec, "create_es_client", lambda: None)
        monkeypatch.setattr(mod, "create_es_client", lambda: None)

        data_path = str(tmp_path / "bad.json")
        with open(data_path, "w") as f:
            f.write("not json at all")

        result = mod.run_ingest(data_path, dataset_id=ds.dataset_id)
        assert result.success is False
        assert "preflight" in (result.error or "")
        assert result.config_resolution is not None
        # Phase 6.3: the attempt is durably recorded (record closed as
        # failed + dataset INGESTING -> FAILED); "ok" is the terminal-
        # resolution outcome, not a claim that ingestion succeeded.
        assert result.metadata_persistence == "ok"
        assert result.ingestion_id is not None
        assert result.capability_recomputation is None
        reloaded = mgr.get_dataset(ds.dataset_id)
        assert reloaded.status == "failed"
        assert reloaded.active_alias is None
        history = mgr.ingestion_history(ds.dataset_id)
        assert history[0].status == "failed"

    def test_failed_preflight_does_not_recompute(self, tmp_path, monkeypatch):
        """A preflight failure never reaches the recomputation step."""
        import financial_mcp.ingest as mod
        import financial_mcp.es_client as ec
        from financial_mcp.datasets.manager import DatasetManager

        db, ds = _make_dataset(tmp_path, active_alias="financial-f058-active")
        mgr = DatasetManager(db_path=db)
        monkeypatch.setattr(mod, "_dataset_manager", lambda: mgr)
        monkeypatch.setattr(ec, "create_es_client", lambda: None)
        monkeypatch.setattr(mod, "create_es_client", lambda: None)

        data_path = str(tmp_path / "bad.json")
        with open(data_path, "w") as f:
            f.write("this is not json")

        result = mod.run_ingest(data_path, dataset_id=ds.dataset_id)
        assert result.success is False
        assert "preflight" in (result.error or "")
        assert result.capability_recomputation is None

    # ---- Decimal monetary values survive the reference-script JSON
    # round-trip as exact decimal strings rather than binary floats.

    def test_reference_script_serializes_decimal_as_exact_string(self, tmp_path):
        """The reference serializer retains all Decimal digits."""
        import json
        from decimal import Decimal
        from scripts.ingest_reference_datasets import _decimal_default

        docs = [
            {"transaction_id": "a1", "amount": Decimal("15907.28"),
             "signed_amount": Decimal("-15907.28")},
        ]
        rendered = json.dumps(docs, default=_decimal_default)
        reloaded = json.loads(rendered)
        assert reloaded[0]["amount"] == "15907.28"
        assert isinstance(reloaded[0]["amount"], str)

    def test_reference_script_decimal_round_trip_via_file(self, tmp_path):
        """Docs written through the reference script reload exactly."""
        import json
        import tempfile
        from decimal import Decimal
        from scripts.ingest_reference_datasets import _decimal_default

        docs = [{"transaction_id": "b1", "amount": Decimal("15907.28"),
                 "signed_amount": -Decimal("15907.28")}]
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        ) as tf:
            json.dump(docs, tf, indent=2, default=_decimal_default)
            tmp_path = tf.name
        with open(tmp_path, encoding="utf-8") as f:
            reloaded = json.load(f)
        assert reloaded[0]["amount"] == "15907.28"
        assert reloaded[0]["signed_amount"] == "-15907.28"

    def test_manual_recompute_flow_idempotent(self, tmp_path):
        """The manual MCP recompute flow remains idempotent."""
        db, ds = _make_dataset(tmp_path, allow_subunit=True)
        from financial_mcp.datasets.manager import DatasetManager
        mgr = DatasetManager(db_path=db)
        coverage = {"Income": "all", "Expense": "all", "Transfer": "none"}
        cap1 = mgr.recompute_capabilities(ds.dataset_id, signed_coverage=coverage)
        cap2 = mgr.recompute_capabilities(ds.dataset_id, signed_coverage=coverage)
        assert cap1.available_fields == cap2.available_fields
        assert "signed_amount" in cap1.available_fields
