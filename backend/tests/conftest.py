import inspect
import os
import secrets
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from app.config import settings
from app.core.auth import digest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


@pytest.fixture
def business_app(monkeypatch, tmp_path):
    from app.main import app

    base = make_url(os.environ["MFG_TEST_DATABASE_URL"])
    engine = create_engine(base)
    schema = "test_business_" + uuid4().hex
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    url = base.update_query_dict({"options": "-csearch_path=" + schema})
    monkeypatch.setenv("MFG_DATABASE_URL", url.render_as_string(hide_password=False))
    monkeypatch.setenv("MFG_PUBLIC_BASE_URL", "https://localhost")
    monkeypatch.setenv("MFG_ARCHIVE_ROOT", str(tmp_path / "archive"))
    monkeypatch.setenv("MFG_ENV", "test")
    monkeypatch.setenv("MFG_ACCEPT_SIMULATED", "true")
    settings.cache_clear()
    try:
        command.upgrade(Config("alembic.ini"), "head")
        with TestClient(app, base_url="https://localhost") as client:

            def login(role):
                uid = str(uuid4())
                csrf = secrets.token_hex()
                token = secrets.token_hex()
                with app.state.engine.begin() as conn:
                    conn.execute(
                        text("""INSERT INTO mfg_users(id,open_id,name,feishu_user_id)
                        VALUES(:id,:open,'测试用户',:open)"""),
                        {"id": uid, "open": "test-" + uid},
                    )
                    conn.execute(
                        text(
                            "INSERT INTO mfg_user_roles(user_id,role,source) VALUES(:id,:role,'manual')"
                        ),
                        {"id": uid, "role": role},
                    )
                    conn.execute(
                        text("""INSERT INTO mfg_sessions(id_hash,user_id,csrf_hash,expires_at,client)
                        VALUES(:hash,:id,:csrf,now()+interval '1 hour','desktop')"""),
                        {"id": uid, "hash": digest(token), "csrf": digest(csrf)},
                    )
                client.cookies.set("rp1_session", token)
                client.cookies.set("rp1_csrf", csrf)
                client.headers["X-CSRF-Token"] = csrf
                return uid

            yield client, app, login
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
        engine.dispose()
        settings.cache_clear()


@pytest.fixture
def sample_export(tmp_path):
    from rp1_monitor.factory_bridge import result_upload
    from rp1_monitor.factory_store import FactoryStore

    with closing(FactoryStore(tmp_path / "station")) as store:
        store.save_board_snapshot("000Syn", "robot-synthetic", "simulated", {})
        store.save_estop_pairing("000Syn", "fail")
        store.save_report_edits("000Syn", [], station_id="PC-01")
        path = Path(store.export_result_summary("000Syn", tmp_path / "export"))
    # The pinned M3 exporter predates this keyword. New exporters require an uploader.
    uploader = (
        {"report_uploader": "隔离验证员"}
        if "report_uploader" in inspect.signature(result_upload).parameters
        else {}
    )
    meta, raw = result_upload(
        path,
        source="PC-01",
        robot_id="robot-synthetic",
        kind="simulated",
        verified=True,
        completed=True,
        submit=True,
        reason="模拟契约测试",
        **uploader,
    )
    return meta, raw, Path(str(path) + ".trace.json").read_bytes()
