import os

from alembic import command
from alembic.config import Config
from app.config import settings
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
        command.upgrade(cfg, "0001")
        assert "schema_meta" in inspect(engine).get_table_names()
        with TestClient(app) as client:
            assert client.get("/readyz").status_code == 200
        command.downgrade(cfg, "base")
        assert "schema_meta" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        settings.cache_clear()
