import secrets
from uuid import uuid4

import pytest
from app.bootstrap_admin import bootstrap
from app.core.errors import AppError
from app.services.business_db import many, one, query
from fastapi.testclient import TestClient

ADMIN = "/api/v1/admin/users"
AUTH = "/api/v1/auth"


def secret():
    return secrets.token_urlsafe(24)


def test_personal_accounts_bind_legacy_and_attribute_upload(
    business_app, sample_export, monkeypatch
):
    admin, app, login = business_app
    actor = login("MFG_ADMIN")
    password = secret()
    other = TestClient(app, base_url="https://localhost")
    new = {
        "username": "PERSON.01",
        "password": password,
        "name": "生产一员",
        "roles": ["MFG_OPERATOR"],
        "reason": "分配测试人员",
    }
    create = admin.post(ADMIN, json=new)
    assert create.status_code == 201, create.text
    uid = create.json()["data"]["id"]
    assert uid != actor
    with app.state.engine.connect() as db:
        credential = one(
            db,
            "SELECT c.*,u.open_id,u.feishu_user_id FROM mfg_password_credentials c JOIN mfg_users u ON u.id=c.user_id WHERE user_id=:id",
            id=uid,
        )
        assert (
            credential["username"] == "person.01"
            and credential["open_id"] is None
            and credential["feishu_user_id"] is None
        )
        assert (
            credential["password_hash"].startswith("scrypt-")
            and password not in credential["password_hash"]
        )
    assert admin.post(ADMIN, json=new).status_code == 409
    assert admin.get(ADMIN, params={"q": "PERSON.01"}).json()["data"]["items"][0]["id"] == uid

    def no_external(*args, **kwargs):
        pytest.fail("password flow contacted Feishu")

    monkeypatch.setattr(app.state.feishu, "request", no_external)
    # The session workstation must match the uploaded source (T4); the export is from PC-01.
    login_body = {"username": "PERSON.01", "password": password, "workstation": "PC-01"}
    assert (
        other.post(
            AUTH + "/login", json=login_body, headers={"Origin": "https://different.invalid"}
        ).status_code
        == 403
    )
    response = other.post(AUTH + "/login", json=login_body)
    assert response.status_code == 200 and response.json()["data"]["user"]["id"] == uid
    assert response.json()["data"]["user"]["role"] == "TEST_EXECUTOR"
    assert other.get(AUTH + "/me").json()["data"] == response.json()["data"]
    assert "Secure" in str(response.headers.get_list("set-cookie")) and "HttpOnly" in str(
        response.headers.get_list("set-cookie")
    )
    assert other.post(ADMIN, json=new).status_code == 403
    assert other.post(AUTH + "/logout").status_code == 403
    other.headers["X-CSRF-Token"] = other.cookies["rp1_csrf"]
    meta, raw, _ = sample_export
    result = other.post(
        "/api/v1/factory/robot-result-archives",
        params=meta,
        content=raw,
        headers={"Idempotency-Key": "personal", "Content-Type": "text/csv"},
    )
    assert result.status_code == 201, result.text
    assert (
        other.get("/api/v1/factory/robot-result-archives/" + result.json()["data"]["id"]).json()[
            "data"
        ]["submitted_by"]
        == uid
    )
    replacement = secret()
    change = admin.put(
        ADMIN + "/" + uid + "/credentials",
        json={"username": "person.01", "password": replacement, "reason": "重置"},
    )
    assert change.status_code == 200
    assert other.get(AUTH + "/me").status_code == 401
    assert other.post(AUTH + "/login", json=login_body).status_code == 401
    login_body.update(password=replacement, client="web")
    assert other.post(AUTH + "/login", json=login_body).status_code == 200
    other.headers["X-CSRF-Token"] = other.cookies["rp1_csrf"]
    assert other.post(AUTH + "/logout").status_code == 204
    assert other.get(AUTH + "/me").status_code == 401
    assert other.post(AUTH + "/login", json=login_body).status_code == 200
    assert (
        admin.put(
            ADMIN + "/" + uid + "/active", json={"active": False, "reason": "停用操作员"}
        ).status_code
        == 200
    )
    assert other.get(AUTH + "/me").status_code == 401
    assert other.post(AUTH + "/login", json=login_body).status_code == 401

    legacy_password = secret()
    assert (
        admin.put(
            f"{ADMIN}/{actor}/credentials",
            json={"username": "admin.local", "password": legacy_password, "reason": "身份过渡"},
        ).status_code
        == 200
    )
    assert admin.get(AUTH + "/me").status_code == 401
    account = admin.post(
        AUTH + "/login", json={"username": "ADMIN.LOCAL", "password": legacy_password}
    ).json()["data"]["user"]
    assert (
        account["id"] == actor
        and account["feishu_user_id"]
        and account["mfg_roles"] == ["MFG_ADMIN"]
    )
    with app.state.engine.connect() as db:
        history = str(many(db, "SELECT * FROM mfg_audit"))
        assert all(
            s not in history
            for s in (password, replacement, legacy_password, credential["password_hash"])
        )


def test_password_logins_throttled_unknown_and_no_role_and_require_tls(business_app):
    admin, app, login = business_app
    login("MFG_ADMIN")
    password = secret()
    body = {"username": "blocked.login", "password": password}
    created = admin.post(
        ADMIN, json={**body, "name": "人员", "roles": ["MFG_OPERATOR"], "reason": "测试"}
    ).json()["data"]
    assert (
        admin.put(
            f"{ADMIN}/{created['id']}/roles", json={"roles": [], "reason": "收回"}
        ).status_code
        == 200
    )
    other = TestClient(app, base_url="https://localhost")
    rejected = other.post(AUTH + "/login", json=body)
    fake = other.post(AUTH + "/login", json={**body, "username": "never.existed"})
    assert rejected.status_code == fake.status_code == 401
    assert rejected.json()["error"]["message"] == fake.json()["error"]["message"]
    insecure = TestClient(app, base_url="http://localhost")
    assert (
        insecure.post(
            AUTH + "/login", json=body, headers={"X-Forwarded-Proto": "https"}
        ).status_code
        == 403
    )
    for _ in range(7):
        assert other.post(AUTH + "/login", json=body).status_code == 401
    assert other.post(AUTH + "/login", json=body).status_code == 429


def test_console_bootstrap_only_once_and_uses_existing_admin(business_app):
    _, app, login = business_app
    existing = login("MFG_ADMIN")
    with app.state.engine.begin() as db:
        first = bootstrap(db, "initial-admin", secret(), existing_user=existing)
        assert first["id"] == existing
    with pytest.raises(AppError, match="bootstrap_finished"), app.state.engine.begin() as db:
        bootstrap(db, "again-local", secret(), name="重复")
    with app.state.engine.begin() as db:
        query(db, "UPDATE mfg_users SET active=false WHERE id=:id", id=existing)
        with pytest.raises(AppError, match="bootstrap_finished"):
            bootstrap(db, "new-admin", secret(), name="停用后重复")


def test_console_can_bootstrap_first_personal_administrator(business_app):
    _, app, _ = business_app
    with app.state.engine.begin() as db:
        with pytest.raises(AppError, match="admin_required"):
            bootstrap(db, "bad-admin", secret(), existing_user=uuid4())
        result = bootstrap(db, "new-admin", secret(), name="初始管理员")
        row = one(
            db,
            "SELECT u.open_id,r.role FROM mfg_users u JOIN mfg_user_roles r ON u.id=r.user_id WHERE u.id=:id",
            id=result["id"],
        )
        assert row["open_id"] is None and row["role"] == "MFG_ADMIN"
