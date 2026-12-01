import logging
import os

import pytest
from alembic import command
from alembic.config import Config
from app.config import settings
from app.core.schema_version import expected_revision, require_current
from app.main import app
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect


def test_migrations_and_readiness(monkeypatch):
    # The caller supplies an isolated, disposable Postgres database for migration tests.
    url = os.environ["MFG_TEST_DATABASE_URL"]
    monkeypatch.setenv("MFG_DATABASE_URL", url)
    monkeypatch.setenv("MFG_PUBLIC_BASE_URL", "https://localhost")
    settings.cache_clear()
    cfg = Config("alembic.ini")
    engine = create_engine(url)
    try:
        assert set(inspect(engine).get_table_names()) <= {"alembic_version"}, "迁移测试需要空测试库"
        with TestClient(app) as client:
            # An empty database is never migrated on start (AGENTS.md rule 7).
            response = client.get("/readyz")
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "schema_mismatch"
            assert "未初始化" in response.json()["error"]["message"]
        assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
        command.upgrade(cfg, "0001")
        assert "schema_meta" in inspect(engine).get_table_names()
        with TestClient(app) as client:
            # Older revision: readiness names both revisions, business routes refuse to run.
            ready = client.get("/readyz").json()["error"]
            assert ready["code"] == "schema_mismatch"
            assert "0001" in ready["message"] and expected_revision() in ready["message"]
            assert client.get("/healthz").status_code == 200
            blocked = client.get("/api/v1/dashboard")
            assert blocked.status_code == 503 and blocked.json()["error"]["code"] == "schema_mismatch"
        with pytest.raises(SystemExit) as stopped:
            require_current(create_engine(url), logging.getLogger("test"))
        assert stopped.value.code == 3
        command.downgrade(cfg, "base")
        assert "schema_meta" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        settings.cache_clear()


def test_current_revision_is_ready(business_app):
    client, app, _ = business_app
    assert client.get("/readyz").json()["data"] == {"status": "ready"}
    require_current(app.state.engine, logging.getLogger("test"))
