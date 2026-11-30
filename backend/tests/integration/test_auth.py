import base64
import hashlib
import os
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from app.config import settings
from app.core.auth import digest
from app.main import app
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from fake_feishu.main import app as fake


@pytest.fixture
def clients(monkeypatch):
    url = make_url(os.environ["MFG_TEST_DATABASE_URL"])
    root = create_engine(url)
    schema = "auth_" + uuid4().hex
    with root.begin() as db:
        db.execute(text("CREATE SCHEMA " + schema))
    url = url.update_query_dict({"options": "-csearch_path=" + schema})
    for k, v in {
        "MFG_DATABASE_URL": url.render_as_string(hide_password=False),
        "MFG_PUBLIC_BASE_URL": "https://localhost",
        "MFG_BOOTSTRAP_ADMINS": "admin",
        "MFG_FEISHU_APP_ID": "fake-only",
        "MFG_FEISHU_APP_SECRET": "fixture-only",
    }.items():
        monkeypatch.setenv(k, v)
    settings.cache_clear()
    try:
        command.upgrade(Config("alembic.ini"), "head")
        with (
            TestClient(app, base_url="https://localhost", follow_redirects=False) as client,
            TestClient(fake, follow_redirects=False) as external,
        ):
            app.state.feishu.client.close()
            app.state.feishu.client = external
            yield client, external
    finally:
        with root.begin() as db:
            db.execute(text("DROP SCHEMA " + schema + " CASCADE"))
        root.dispose()
        settings.cache_clear()


def authorize(external, url, user):
    target = urlsplit(url)
    params = {k: v[0] for k, v in parse_qs(target.query).items()}
    return external.get(target.path, params={**params, "user": user}).headers["location"]


def login(client, external, user="admin"):
    begin = client.get("/api/v1/auth/feishu/login", params={"next": "/units"})
    link = authorize(external, begin.headers["location"], user)
    assert client.get(link).headers["location"] == "/units"
    assert client.get(link).status_code == 400
    return client.get("/api/v1/auth/me").json()["data"]["user"]


def test_web_roles_revocation_and_audit(clients):
    c, e = clients
    operator = login(c, e, "operator")
    assert operator["mfg_roles"] == []
    assert c.get("/api/v1/admin/users").status_code == 403
    old = c.cookies.get("rp1_session")
    admin = login(c, e)
    assert admin["role"] == "SYSTEM_ADMIN"
    headers = {"X-CSRF-Token": c.cookies["rp1_csrf"]}
    path = "/api/v1/admin/users/" + operator["id"]
    body = {"roles": ["MFG_OPERATOR"], "reason": "测试授权"}
    assert c.put(path + "/roles", json=body).status_code == 403
    assert c.put(path + "/roles", json=body, headers=headers).status_code == 200
    assert (
        c.put(
            "/api/v1/admin/users/" + admin["id"] + "/roles", json=body, headers=headers
        ).status_code
        == 409
    )
    assert (
        c.put(
            path + "/active", json={"active": False, "reason": "停用"}, headers=headers
        ).status_code
        == 200
    )
    with app.state.engine.begin() as db:
        assert db.scalar(
            text("SELECT revoked_at IS NOT NULL FROM mfg_sessions WHERE id_hash=:h"),
            {"h": digest(old)},
        )
    with pytest.raises(DBAPIError), app.state.engine.begin() as db:
        db.execute(text("UPDATE mfg_audit SET action='changed'"))
    assert c.post("/api/v1/auth/logout", headers=headers).status_code == 204
    assert c.get("/api/v1/auth/me").status_code == 401


def test_desktop_exchange(clients):
    c, e = clients
    verifier = "a" * 43
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    params = {
        "redirect": "http://127.0.0.1:2222/cb",
        "state": uuid4().hex,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "workstation": "test-01",
    }
    start = c.get("/api/v1/auth/feishu/desktop/start", params=params)
    loc = c.get(authorize(e, start.headers["location"], "admin")).headers["location"]
    args = parse_qs(urlsplit(loc).query)
    assert args["state"] == [params["state"]]
    body = {"code": args["code"][0], "code_verifier": verifier}
    assert (
        c.post("/api/v1/auth/desktop/token", json={**body, "code_verifier": "b" * 43}).status_code
        == 400
    )
    res = c.post("/api/v1/auth/desktop/token", json=body)
    value = res.json()["data"]
    assert (
        value["user"]["system"] == "MFG"
        and value["expires_at"]
        and value["user"]["kind"] == "HUMAN"
    )
    assert c.cookies["rp1_csrf"] and c.cookies["rp1_session"]
    assert c.post("/api/v1/auth/desktop/token", json=body).status_code == 400
    with app.state.engine.begin() as db:
        db.execute(text("UPDATE mfg_sessions SET expires_at=now()-interval '1 second'"))
    assert c.get("/api/v1/auth/me").status_code == 401


def test_h5(clients):
    c, e = clients
    url = authorize(
        e,
        "https://localhost/open-apis/authen/v1/authorize?redirect_uri=https://localhost/cb&client_id=fake-only&state=test",
        "operator",
    )
    code = parse_qs(urlsplit(url).query)["code"][0]
    assert (
        c.post("/api/v1/auth/feishu/h5", json={"code": code}).json()["data"]["user"][
            "feishu_user_id"
        ]
        == "operator"
    )
    assert c.post("/api/v1/auth/login", json={}).status_code == 422


def test_admin_audit_search(clients):
    client, external = clients
    login(client, external, "operator")
    assert client.get("/api/v1/admin/audit").status_code == 403
    admin = login(client, external)
    params = {"action": "auth.login", "actor": admin["id"], "limit": 1}
    page = client.get("/api/v1/admin/audit", params=params).json()["data"]
    assert len(page["items"]) == 1
    row = page["items"][0]
    assert row["actor_user_id"] == admin["id"] and row["action"] == "auth.login"
    assert (
        client.get("/api/v1/admin/audit", params=params | {"cursor": row["id"]}).json()["data"][
            "items"
        ]
        == []
    )
