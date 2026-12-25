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
            assert (
                blocked.status_code == 503 and blocked.json()["error"]["code"] == "schema_mismatch"
            )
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


def test_upgrade_0015_preserves_historical_submissions_and_guards(monkeypatch):
    from uuid import uuid4

    from app.services.business_db import one, query
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import DBAPIError

    base = make_url(os.environ["MFG_TEST_DATABASE_URL"])
    schema = "upgrade_" + uuid4().hex
    admin = create_engine(base)
    url = base.update_query_dict({"options": "-csearch_path=" + schema})
    monkeypatch.setenv("MFG_DATABASE_URL", url.render_as_string(hide_password=False))
    monkeypatch.setenv("MFG_PUBLIC_BASE_URL", "https://localhost")
    settings.cache_clear()
    engine = create_engine(url)
    with admin.begin() as c:
        c.exec_driver_sql("CREATE SCHEMA " + schema)
    try:
        cfg = Config("alembic.ini")
        command.upgrade(cfg, "0015")
        uid, sid, rid = uuid4(), uuid4(), uuid4()
        with engine.begin() as c:
            query(
                c,
                "INSERT INTO mfg_users(id,open_id,name) VALUES(:u,'operator','历史提交人')",
                u=uid,
            )
            query(
                c,
                "INSERT INTO mfg_ledger_cycles(cycle_id,sn,n,opened_reason,state) VALUES('OLD#1','OLD',1,'历史','SUBMITTED')",
            )
            query(
                c,
                """INSERT INTO mfg_ledger_submissions(id,cycle_id,sn,revision,basis_digest,event_count,
              effective_rows,report_rows,overall,acknowledged_rows,ack_note,executor_id,executor_name)
              VALUES(:s,'OLD#1','OLD',1,repeat('a',64),1,'{}','[]','通过','{}','',:u,'历史提交人')""",
                s=sid,
                u=uid,
            )
            query(
                c,
                """INSERT INTO mfg_ledger_reports(id,submission_id,state,storage_path,size_bytes,sha256)
                       VALUES(:r,:s,'RENDERED','previous.pdf',128,repeat('b',64))""",
                r=rid,
                s=sid,
            )
            previous = one(c, "SELECT * FROM mfg_ledger_reports")
        command.upgrade(cfg, "head")
        with engine.connect() as c:
            assert one(c, "SELECT * FROM mfg_ledger_reports") == previous
            assert one(
                c, "SELECT tester_name,backup_fingerprint,executor_name FROM mfg_ledger_submissions"
            ) == {"tester_name": None, "backup_fingerprint": None, "executor_name": "历史提交人"}
            assert not query(c, "SELECT count(*) FROM mfg_outbox").scalar()
        for statement in (
            "UPDATE mfg_ledger_submissions SET executor_name='替代'",
            "DELETE FROM mfg_ledger_reports",
            "TRUNCATE mfg_ledger_backup_confirmations CASCADE",
        ):
            with pytest.raises(DBAPIError), engine.begin() as c:
                query(c, statement)
    finally:
        engine.dispose()
        with admin.begin() as c:
            c.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        admin.dispose()
        settings.cache_clear()
