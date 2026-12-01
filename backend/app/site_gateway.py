"""Same-origin site deployment. Site sessions own identity and authorization on every request."""
from datetime import datetime

import httpx
from fastapi import Request

from app.core.auth import current_user
from app.core.errors import AppError
from app.main import app
from app.services.business_db import query


def site_user(request: Request):
    cookies = {key: request.cookies[key] for key in ("rp1_session", "rp1_csrf") if key in request.cookies}
    if not cookies.get("rp1_session"):
        raise AppError("login_required", "请先登录大屏", 401)
    method = "GET" if request.method in {"GET", "HEAD"} else "POST"
    try:
        with httpx.Client(trust_env=False, timeout=5, cookies=cookies) as client:
            response = client.request(method, "http://api:8000/api/v1/factory/site-identity",
                                      headers={"X-CSRF-Token": request.headers.get("X-CSRF-Token", "")})
    except httpx.HTTPError as exc:
        raise AppError("identity_unavailable", "工厂账号服务暂不可用", 503) from exc
    if response.status_code in (401, 403):
        raise AppError("factory_access_required", "请使用有效的工厂账号登录", response.status_code)
    if response.status_code != 200:
        raise AppError("identity_unavailable", "工厂账号服务暂不可用", 503)
    user = response.json()["data"]
    # The site session decides the workstation; request bodies must agree with it (T4).
    request.state.workstation = user.get("workstation") or None
    try:
        expires = user.get("expires_at")
        request.state.session_expires = datetime.fromisoformat(expires) if expires else None
    except (TypeError, ValueError) as exc:
        raise AppError("identity_unavailable", "工厂账号服务暂不可用", 503) from exc
    if method == "POST":
        # Only create an author reference. The site remains the authority for all grants.
        with request.app.state.engine.begin() as conn:
            query(conn, """INSERT INTO mfg_users(id,name) VALUES(:id,:name) ON CONFLICT(id)
                  DO UPDATE SET name=excluded.name WHERE mfg_users.name IS DISTINCT FROM excluded.name""",
                  id=user["id"], name=user["name"])
    return user


app.dependency_overrides[current_user] = site_user
