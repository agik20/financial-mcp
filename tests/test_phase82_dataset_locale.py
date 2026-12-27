"""Phase 8.2 regression tests: dataset locale metadata & ingestion propagation.

Covers:
- Dataset.locale model validation (None, id_ID, en_US, unsupported).
- Create/update semantics (omitted/None = unchanged; explicit = update;
  empty string rejected, never coerced).
- Locale cannot change while ingestion is unresolved.
- Repository-level validation protects direct callers.
- SQLite v5 -> v6 migration, NULL locale for existing rows, partial-state
  recovery (column exists, version still 5), fresh DDL parity, repeated
  init, newer schema rejection.
- Ingestion propagation: persisted Dataset.locale reaches convert_csv;
  None preserves legacy; invalid persisted locale fails before ingestion.
- Direct dry-run paths propagate ds.locale.
- MCP/dashboard API compatibility.

All databases are isolated temporary files; the project database is never
touched.
"""

import asyncio
import json
import sqlite3
from typing import Any, List

import pytest

from financial_mcp.datasets.manager import DatasetManager
from financial_mcp.datasets.models import (
    Dataset,
    SUPPORTED_LOCALES,
    validate_locale,
)
from financial_mcp.datasets.repository import (
    CorruptLocaleError,
    DatasetRepository,
    SCHEMA_VERSION,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def repo(tmp_path):
    r = DatasetRepository(str(tmp_path / "ds.sqlite3"))
    yield r
    r.close()


@pytest.fixture
def mgr(repo):
    return DatasetManager(repo=repo)


def _make_v5_database(path: str) -> None:
    """Create a synthetic v5 database (schema without the locale column)."""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE _meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE datasets (
            dataset_id        TEXT PRIMARY KEY,
            dataset_name      TEXT NOT NULL,
            description       TEXT NOT NULL DEFAULT '',
            status            TEXT NOT NULL DEFAULT 'created',
            source_filename   TEXT,
            file_path         TEXT,
            currency          TEXT NOT NULL DEFAULT '',
            column_mapping    TEXT NOT NULL DEFAULT '{}',
            value_type_hints  TEXT NOT NULL DEFAULT '{}',
            capability_profile TEXT,
            active_index      TEXT,
            active_alias      TEXT,
            document_count    INTEGER NOT NULL DEFAULT 0,
            allow_subunit     INTEGER NOT NULL DEFAULT 0,
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL,
            last_ingested_at  TEXT
        );
        CREATE TABLE ingestion_history (
            ingestion_id  TEXT PRIMARY KEY,
            dataset_id    TEXT NOT NULL,
            started_at    TEXT NOT NULL,
            completed_at  TEXT,
            status        TEXT NOT NULL DEFAULT 'started',
            document_count INTEGER NOT NULL DEFAULT 0,
            error         TEXT,
            staging_index TEXT,
            previous_active TEXT,
            previous_document_count INTEGER NOT NULL DEFAULT 0,
            previous_status TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute(
        "INSERT INTO datasets (dataset_id, dataset_name, description, status, "
        "currency, column_mapping, value_type_hints, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("ds_legacy01", "Legacy", "pre-8.2 row", "created", "IDR",
         "{}", "{}", "2025-01-01T00:00:00Z", "2025-01-01T00:00:00Z"),
    )
    conn.execute(
        "INSERT INTO _meta (key, value) VALUES ('schema_version', '5')"
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Model & validation
# ---------------------------------------------------------------------------

class TestLocaleModel:
    def test_none_accepted(self):
        ds = Dataset(dataset_id="ds_x", dataset_name="X")
        assert ds.locale is None

    def test_id_id_accepted(self):
        ds = Dataset(dataset_id="ds_x", dataset_name="X", locale="id_ID")
        assert ds.locale == "id_ID"

    def test_en_us_accepted(self):
        ds = Dataset(dataset_id="ds_x", dataset_name="X", locale="en_US")
        assert ds.locale == "en_US"

    def test_unsupported_locale_rejected(self):
        with pytest.raises(ValueError):
            Dataset(dataset_id="ds_x", dataset_name="X", locale="fr_FR")

    def test_empty_string_rejected(self):
        with pytest.raises(ValueError):
            Dataset(dataset_id="ds_x", dataset_name="X", locale="")

    def test_validate_locale_helper(self):
        assert validate_locale(None) is None
        assert validate_locale("id_ID") == "id_ID"
        assert validate_locale("en_US") == "en_US"
        with pytest.raises(ValueError):
            validate_locale("de_DE")

    def test_old_constructor_remains_valid(self):
        ds = Dataset(dataset_id="ds_x", dataset_name="X", currency="IDR",
                     allow_subunit=True)
        assert ds.locale is None


class TestLocaleCreateUpdate:
    def test_create_defaults_none(self, mgr):
        ds = mgr.create_dataset("No Locale")
        assert ds.locale is None

    def test_create_with_locale(self, mgr):
        ds = mgr.create_dataset("ID", locale="id_ID")
        assert ds.locale == "id_ID"

    def test_create_unsupported_rejected(self, mgr):
        with pytest.raises(ValueError):
            mgr.create_dataset("Bad", locale="xx_XX")

    def test_create_empty_string_rejected(self, mgr):
        with pytest.raises(ValueError):
            mgr.create_dataset("Empty", locale="")

    def test_update_sets_locale(self, mgr):
        ds = mgr.create_dataset("X")
        updated = mgr.update_dataset(ds.dataset_id, locale="en_US")
        assert updated.locale == "en_US"

    def test_update_omitted_preserves_locale(self, mgr):
        ds = mgr.create_dataset("X", locale="id_ID")
        updated = mgr.update_dataset(ds.dataset_id, description="changed")
        assert updated.locale == "id_ID"

    def test_update_explicit_none_preserves_locale(self, mgr):
        # Repository semantics: locale=None means "unchanged" (matches the
        # MCP update_dataset contract; clearing is out of scope).
        ds = mgr.create_dataset("X", locale="id_ID")
        updated = mgr.update_dataset(ds.dataset_id, locale=None)
        assert updated.locale == "id_ID"

    def test_update_unsupported_rejected(self, mgr):
        ds = mgr.create_dataset("X", locale="id_ID")
        with pytest.raises(ValueError):
            mgr.update_dataset(ds.dataset_id, locale="fr_FR")
        assert mgr.get_dataset(ds.dataset_id).locale == "id_ID"

    def test_update_empty_string_rejected_not_coerced(self, mgr):
        ds = mgr.create_dataset("X", locale="id_ID")
        with pytest.raises(ValueError):
            mgr.update_dataset(ds.dataset_id, locale="")

    def test_repository_direct_create_validates(self, repo):
        with pytest.raises(ValueError):
            repo.create_dataset(dataset_name="X", locale="nope")

    def test_repository_direct_update_validates(self, repo):
        ds = repo.create_dataset(dataset_name="X")
        with pytest.raises(ValueError):
            repo.update_dataset(ds.dataset_id, locale="nope")

    def test_locale_rejected_while_ingesting(self, mgr):
        ds = mgr.create_dataset("X", locale="id_ID")
        with mgr.repo.conn:
            mgr.repo.conn.execute(
                "UPDATE datasets SET status='ingesting' WHERE dataset_id=?",
                (ds.dataset_id,),
            )
        with pytest.raises(ValueError):
            mgr.update_dataset(ds.dataset_id, locale="en_US")
        assert mgr.get_dataset(ds.dataset_id).locale == "id_ID"


# ---------------------------------------------------------------------------
# SQLite migration & schema
# ---------------------------------------------------------------------------

class TestLocaleMigration:
    def test_schema_version_is_6(self):
        assert SCHEMA_VERSION == 6

    def test_fresh_db_has_locale_column(self, repo):
        cols = {r[1] for r in repo.conn.execute(
            "PRAGMA table_info(datasets)").fetchall()}
        assert "locale" in cols

    def test_v5_to_v6_migration_preserves_rows_with_null_locale(self, tmp_path):
        path = str(tmp_path / "v5.sqlite3")
        _make_v5_database(path)
        r = DatasetRepository(path)
        try:
            cols = {row[1] for row in r.conn.execute(
                "PRAGMA table_info(datasets)").fetchall()}
            assert "locale" in cols
            version = r.conn.execute(
                "SELECT value FROM _meta WHERE key='schema_version'"
            ).fetchone()[0]
            assert version == "6"
            ds = r.get_dataset("ds_legacy01")
            assert ds is not None
            assert ds.dataset_name == "Legacy"
            assert ds.locale is None
        finally:
            r.close()

    def test_partial_state_column_exists_version_still_5_recovers(self, tmp_path):
        path = str(tmp_path / "partial.sqlite3")
        _make_v5_database(path)
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE datasets ADD COLUMN locale TEXT")
        conn.commit()
        conn.close()

        r = DatasetRepository(path)
        try:
            version = r.conn.execute(
                "SELECT value FROM _meta WHERE key='schema_version'"
            ).fetchone()[0]
            assert version == "6"
            ds = r.get_dataset("ds_legacy01")
            assert ds is not None and ds.locale is None
        finally:
            r.close()

    def test_repeated_initialization_is_idempotent(self, tmp_path):
        path = str(tmp_path / "repeat.sqlite3")
        for _ in range(3):
            r = DatasetRepository(path)
            cols = {row[1] for row in r.conn.execute(
                "PRAGMA table_info(datasets)").fetchall()}
            assert "locale" in cols
            r.close()

    def test_fresh_ddl_parity(self, tmp_path):
        fresh_path = str(tmp_path / "fresh.sqlite3")
        fresh = DatasetRepository(fresh_path)
        fresh_cols = {row[1] for row in fresh.conn.execute(
            "PRAGMA table_info(datasets)").fetchall()}
        fresh.close()

        migrated_path = str(tmp_path / "migrated.sqlite3")
        _make_v5_database(migrated_path)
        migrated = DatasetRepository(migrated_path)
        migrated_cols = {row[1] for row in migrated.conn.execute(
            "PRAGMA table_info(datasets)").fetchall()}
        migrated.close()

        assert fresh_cols == migrated_cols

    def test_newer_schema_rejected(self, tmp_path):
        path = str(tmp_path / "newer.sqlite3")
        r = DatasetRepository(path)
        r.conn.execute("UPDATE _meta SET value='99' WHERE key='schema_version'")
        r.conn.commit()
        r.close()
        with pytest.raises(RuntimeError):
            DatasetRepository(path)

    def test_migration_failure_recovery_simulation(self, tmp_path):
        path = str(tmp_path / "fail.sqlite3")
        _make_v5_database(path)
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE datasets ADD COLUMN locale TEXT")
        conn.commit()
        conn.close()
        r = DatasetRepository(path)
        try:
            assert r.conn.execute(
                "SELECT value FROM _meta WHERE key='schema_version'"
            ).fetchone()[0] == "6"
        finally:
            r.close()


# ---------------------------------------------------------------------------
# Ingestion propagation
# ---------------------------------------------------------------------------

_EMPTY_STATS = {
    "rows_total": 0, "rows_converted": 0, "rows_skipped": 0,
    "skipped_details": [], "file_hash": "x",
    "currency": "IDR", "id_strategy": "generated", "allow_subunit": False,
}


def _spy_convert(seen: List[Any]):
    def _fake(*a, **kw):
        seen.append(kw.get("locale"))
        stats = dict(_EMPTY_STATS)
        stats["currency"] = kw.get("currency", "IDR")
        stats["allow_subunit"] = kw.get("allow_subunit", False)
        return [], stats
    return _fake


class TestLocaleIngestionPropagation:
    """Propagation is verified through the real ingest_dataset_csv entry
    point with convert_csv spied and the dataset manager redirected at an
    isolated temp DB (the project database is never touched)."""

    @staticmethod
    def _csv(tmp_path):
        p = tmp_path / "x.csv"
        p.write_text("amt\n100\n", encoding="utf-8")
        return str(p)

    def _dataset(self, mgr, name, locale=None, currency="IDR",
                 allow_subunit=False):
        return mgr.create_dataset(
            name, currency=currency, allow_subunit=allow_subunit,
            locale=locale,
            column_mapping={
                "source_to_canonical": {"amt": "amount"},
                "canonical_to_source": {"amount": "amt"},
                "delimiter": ",",
            },
        )

    def _run(self, monkeypatch, mgr, csv_path, dataset_id):
        import financial_mcp.ingest as ingest_mod
        seen: List[Any] = []
        monkeypatch.setattr(ingest_mod, "_dataset_manager", lambda: mgr)
        monkeypatch.setattr("financial_mcp.schema.converter.convert_csv",
                            _spy_convert(seen))
        try:
            ingest_mod.ingest_dataset_csv(csv_path, dataset_id)
        except Exception:
            pass
        return seen

    def test_id_id_reaches_convert_csv(self, monkeypatch, mgr, tmp_path):
        ds = self._dataset(mgr, "ID", locale="id_ID", allow_subunit=True)
        seen = self._run(monkeypatch, mgr, self._csv(tmp_path), ds.dataset_id)
        assert "id_ID" in seen

    def test_en_us_reaches_convert_csv(self, monkeypatch, mgr, tmp_path):
        ds = self._dataset(mgr, "US", locale="en_US", currency="USD",
                           allow_subunit=True)
        seen = self._run(monkeypatch, mgr, self._csv(tmp_path), ds.dataset_id)
        assert "en_US" in seen

    def test_none_preserves_legacy(self, monkeypatch, mgr, tmp_path):
        ds = self._dataset(mgr, "Legacy")
        seen = self._run(monkeypatch, mgr, self._csv(tmp_path), ds.dataset_id)
        assert seen == [None]

    def test_invalid_persisted_locale_fails_before_conversion(
        self, monkeypatch, mgr, tmp_path
    ):
        ds = self._dataset(mgr, "Bad")
        with mgr.repo.conn:
            mgr.repo.conn.execute(
                "UPDATE datasets SET locale='xx_XX' WHERE dataset_id=?",
                (ds.dataset_id,),
            )
        import financial_mcp.ingest as ingest_mod
        from financial_mcp.ingest import ingest_dataset_csv

        seen: List[Any] = []
        monkeypatch.setattr(ingest_mod, "_dataset_manager", lambda: mgr)
        monkeypatch.setattr(
            "financial_mcp.schema.converter.convert_csv", _spy_convert(seen)
        )
        # Repository reconstruction rejects the corrupt locale before
        # convert_csv is ever called (validate_locale in ingest.py is
        # defense-in-depth for non-repository Dataset objects).
        with pytest.raises(CorruptLocaleError):
            ingest_dataset_csv(self._csv(tmp_path), ds.dataset_id)
        assert seen == []

    def test_persisted_locale_is_authoritative(self, mgr):
        ds = mgr.create_dataset("Auth", locale="en_US")
        assert mgr.get_dataset(ds.dataset_id).locale == "en_US"
        mgr.update_dataset(ds.dataset_id, locale="id_ID")
        assert mgr.get_dataset(ds.dataset_id).locale == "id_ID"


# ---------------------------------------------------------------------------
# API surfaces
# ---------------------------------------------------------------------------

class TestLocaleApiSurfaces:
    def test_dashboard_schema_accepts_locale(self):
        from financial_mcp.dashboard.schemas import DatasetCreateRequest
        req = DatasetCreateRequest(name="X", locale="id_ID")
        assert req.locale == "id_ID"
        req2 = DatasetCreateRequest(name="X")
        assert req2.locale is None

    def test_dashboard_schema_rejects_unsupported(self):
        from financial_mcp.dashboard.schemas import DatasetCreateRequest
        with pytest.raises(Exception):
            DatasetCreateRequest(name="X", locale="fr_FR")

    def test_dashboard_response_exposes_locale(self):
        from financial_mcp.dashboard.schemas import DatasetResponse
        fields = DatasetResponse.model_fields
        assert "locale" in fields

    def test_mcp_get_exposes_locale(self, tmp_path, monkeypatch):
        from mcp.server.fastmcp import FastMCP
        from financial_mcp.tools import datasets as ds_tools
        mgr = DatasetManager(db_path=str(tmp_path / "mcp.sqlite3"))
        ds = mgr.create_dataset("MCP", locale="en_US")
        monkeypatch.setattr(ds_tools, "_manager", lambda: mgr)
        mcp = FastMCP("test-phase82")
        ds_tools.register_dataset_tools(mcp)
        info = asyncio.run(
            mcp._tool_manager._tools["get_dataset_info"].fn(ds.dataset_id)
        )
        payload = json.loads(info)
        assert payload["dataset"]["locale"] == "en_US"

    def test_mcp_create_and_update_accept_locale(self, tmp_path, monkeypatch):
        from mcp.server.fastmcp import FastMCP
        from financial_mcp.tools import datasets as ds_tools
        mgr = DatasetManager(db_path=str(tmp_path / "mcp2.sqlite3"))
        monkeypatch.setattr(ds_tools, "_manager", lambda: mgr)
        mcp = FastMCP("test-phase82")
        ds_tools.register_dataset_tools(mcp)
        tools = mcp._tool_manager._tools

        created = json.loads(asyncio.run(
            tools["create_dataset"].fn(name="MCP", locale="id_ID")
        ))
        ds_id = created["dataset"]["dataset_id"]
        assert created["dataset"]["locale"] == "id_ID"

        updated = json.loads(asyncio.run(
            tools["update_dataset"].fn(ds_id, locale="en_US")
        ))
        assert updated["locale"] == "en_US"

        # Unsupported locale rejected by the tool (error JSON, not raised).
        rejected = json.loads(asyncio.run(
            tools["update_dataset"].fn(ds_id, locale="fr_FR")
        ))
        assert "error" in rejected
        assert mgr.get_dataset(ds_id).locale == "en_US"


# ---------------------------------------------------------------------------
# Stage 2.2 corrective tests
# ---------------------------------------------------------------------------

class TestCorruptLocaleIsolation:
    def _corrupt_locale(self, mgr, dataset_id, value="xx_XX"):
        with mgr.repo.conn:
            mgr.repo.conn.execute(
                "UPDATE datasets SET locale=? WHERE dataset_id=?",
                (value, dataset_id),
            )

    def test_get_dataset_raises_typed_corrupt_locale_error(self, mgr):
        ds = mgr.create_dataset("Bad")
        self._corrupt_locale(mgr, ds.dataset_id)
        with pytest.raises(CorruptLocaleError) as exc_info:
            mgr.get_dataset(ds.dataset_id)
        exc = exc_info.value
        assert exc.dataset_id == ds.dataset_id
        assert ds.dataset_id in str(exc)
        assert isinstance(exc.__cause__, Exception)
        assert isinstance(exc, ValueError)

    def test_invalid_locale_not_coerced_to_none(self, mgr):
        ds = mgr.create_dataset("Bad")
        self._corrupt_locale(mgr, ds.dataset_id)
        with pytest.raises(CorruptLocaleError):
            mgr.get_dataset(ds.dataset_id)

    def test_list_datasets_with_errors_keeps_healthy_rows(self, mgr):
        good = mgr.create_dataset("Good", locale="en_US")
        bad = mgr.create_dataset("Bad")
        self._corrupt_locale(mgr, bad.dataset_id)
        datasets, errors = mgr.list_datasets_with_errors()
        assert [d.dataset_id for d in datasets] == [good.dataset_id]
        assert [e.dataset_id for e in errors] == [bad.dataset_id]
        # Corrupt row is never represented as a Dataset object.
        assert all(d.dataset_id != bad.dataset_id for d in datasets)

    def test_unrelated_validation_error_not_masked(self, mgr):
        ds = mgr.create_dataset("Bad")
        with mgr.repo.conn:
            mgr.repo.conn.execute(
                "UPDATE datasets SET document_count='not-an-int' WHERE dataset_id=?",
                (ds.dataset_id,),
            )
        with pytest.raises(Exception) as exc_info:
            mgr.get_dataset(ds.dataset_id)
        assert not isinstance(exc_info.value, CorruptLocaleError)

    def test_dashboard_list_isolates_corrupt_locale(self, tmp_path):
        from fastapi.testclient import TestClient
        from financial_mcp.dashboard.app import create_app

        db_path = str(tmp_path / "dash.sqlite3")
        mgr = DatasetManager(db_path=db_path)
        good = mgr.create_dataset("Good", locale="id_ID")
        bad = mgr.create_dataset("Bad")
        self._corrupt_locale(mgr, bad.dataset_id)
        app = create_app(manager_factory=lambda: DatasetManager(db_path=db_path))
        client = TestClient(
            app,
            base_url="http://127.0.0.1",
            headers={"Origin": "http://127.0.0.1"},
            client=("127.0.0.1", 50000),
        )
        with client:
            response = client.get("/api/datasets")
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["count"] == 1
            assert [d["dataset_id"] for d in body["datasets"]] == [good.dataset_id]
            assert [e["dataset_id"] for e in body["metadata_errors"]] == [
                bad.dataset_id
            ]
            detail = client.get(f"/api/datasets/{bad.dataset_id}")
            assert detail.status_code == 409
            assert detail.json()["detail"]["code"] == "dataset_metadata_error"
        mgr.repo.close()


class TestLocaleSynchronization:
    def test_supported_locales_match_normalizer_separators(self):
        from financial_mcp.schema.normalizer import _LOCALE_SEPARATORS
        assert set(SUPPORTED_LOCALES) == set(_LOCALE_SEPARATORS)


class TestConvertCsvFailFastLocale:
    def _csv(self, tmp_path):
        path = tmp_path / "x.csv"
        path.write_text(
            "Date,Amount,Type\n2026-01-01,100,Expense\n", encoding="utf-8"
        )
        return str(path)

    def _mapping(self):
        from financial_mcp.schema.mapper import ColumnMapping
        return ColumnMapping(
            source_to_canonical={
                "Date": "transaction_date",
                "Amount": "amount",
                "Type": "transaction_type",
            },
            canonical_to_source={
                "transaction_date": "Date",
                "amount": "Amount",
                "transaction_type": "Type",
            },
            auto=True,
        )

    def test_invalid_locale_raises_before_rows(self, tmp_path):
        from financial_mcp.schema.converter import convert_csv
        with pytest.raises(ValueError, match="unsupported dataset locale"):
            convert_csv(self._csv(tmp_path), "ds_x", self._mapping(),
                        locale="bogus")

    def test_valid_locales_and_none_still_work(self, tmp_path):
        from financial_mcp.schema.converter import convert_csv
        for loc in (None, "id_ID", "en_US"):
            docs, stats = convert_csv(
                self._csv(tmp_path), "ds_x", self._mapping(), locale=loc
            )
            assert stats["rows_converted"] == 1
            assert len(docs) == 1


class TestRegisterBcOnlyLocaleReconciliation:
    @staticmethod
    def _load_rb():
        import importlib.util
        from pathlib import Path
        script = (
            Path(__file__).resolve().parent.parent
            / "scripts" / "register_bc_only.py"
        )
        spec = importlib.util.spec_from_file_location("register_bc_only", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _active(self, mgr, locale=None):
        from financial_mcp.datasets.models import DatasetStatus
        ds = mgr.create_dataset(
            "B", source_filename="Data_Finance_6_Bulan.csv",
            currency="IDR", allow_subunit=True, locale=locale,
        )
        mgr.mark_validated(ds.dataset_id)
        ing = mgr.begin_ingestion(
            ds.dataset_id, "Data_Finance_6_Bulan.csv", "h", "stg", None, 0
        )
        mgr.complete_ingestion(
            ds.dataset_id, ing, True,
            active_index=f"financial-{ds.dataset_id}-20261222-000000",
            active_alias=f"financial-{ds.dataset_id}-active",
            doc_count=10,
        )
        return mgr.get_dataset(ds.dataset_id)

    def _spec(self, rb, locale):
        spec = rb._Spec(
            path="data/Data_Finance_6_Bulan.csv",
            name="B",
            description="",
            currency="IDR",
            allow_subunit=True,
            locale=locale,
        )
        return spec

    def test_matching_locale_passes(self, mgr):
        rb = self._load_rb()
        ds = self._active(mgr, locale="id_ID")
        from tests.dataset_fixture import persist_dataset_fixture
        from tests.profile_factory import make_profile
        ds.column_mapping = {"canonical_to_source": {"amount": "Amount"}}
        ds.capability_profile = make_profile(ds.dataset_id)
        persist_dataset_fixture(mgr.repo, ds)
        ds = mgr.get_dataset(ds.dataset_id)
        rb._validate_active(ds, self._spec(rb, "id_ID"))

    def test_mismatched_locale_raises(self, mgr):
        rb = self._load_rb()
        ds = self._active(mgr, locale="id_ID")
        from tests.dataset_fixture import persist_dataset_fixture
        from tests.profile_factory import make_profile
        ds.column_mapping = {"canonical_to_source": {"amount": "Amount"}}
        ds.capability_profile = make_profile(ds.dataset_id)
        persist_dataset_fixture(mgr.repo, ds)
        ds = mgr.get_dataset(ds.dataset_id)
        with pytest.raises(RuntimeError, match="locale"):
            rb._validate_active(ds, self._spec(rb, "en_US"))

    def test_unspecified_spec_locale_preserves_behavior(self, mgr):
        rb = self._load_rb()
        ds = self._active(mgr, locale="en_US")
        from tests.dataset_fixture import persist_dataset_fixture
        from tests.profile_factory import make_profile
        ds.column_mapping = {"canonical_to_source": {"amount": "Amount"}}
        ds.capability_profile = make_profile(ds.dataset_id)
        persist_dataset_fixture(mgr.repo, ds)
        ds = mgr.get_dataset(ds.dataset_id)
        rb._validate_active(ds, self._spec(rb, None))
