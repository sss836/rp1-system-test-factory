import socket
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from app.api.routes.access import Admin
from app.api.routes.admin_roles import lock_target
from app.api.routes.auth_feishu import session
from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError, ok
from app.services.business_db import query
from app.services.personal_accounts import authenticate, create_account, set_credentials
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

router = APIRouter(prefix="/api/v1")


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=128)
    client: Literal["desktop", "web"] = "desktop"
    workstation: str | None = Field(default=None, max_length=100)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=64)
    password: SecretStr = Field(min_length=12, max_length=128)
    reason: str = Field(min_length=1, max_length=500)


class NewAccount(Credentials):
    name: str = Field(min_length=1, max_length=120)
    roles: set[str] = Field(min_length=1, max_length=5)
    feishu_user_id: str | None = Field(default=None, min_length=1, max_length=128)


def secure_peer(request):
    # Nginx speaks HTTP to the API. Trust its TLS/source assertions only from the configured
    # proxy address, never from an arbitrary LAN client supplying forwarded headers.
    peer = request.client.host if request.client else ""
    if request.url.scheme == "https":
        return peer
    proxy = settings().auth_proxy_host
    proxied = proxy and any(
        peer == info[4][0] for info in socket.getaddrinfo(proxy, None, type=socket.SOCK_STREAM)
    )
    if proxied and request.headers.get("x-forwarded-proto") == "https":
        return request.headers.get("x-real-ip") or peer
    raise AppError("https_required", "个人账号凭据仅通过 HTTPS 传输", 403)


@router.post("/auth/login")
def password_login(body: Login, request: Request):
    peer = secure_peer(request)
    origin = request.headers.get("origin")
    if origin:
        target = urlsplit(settings().public_base_url)
        if origin != f"{target.scheme}://{target.netloc}":
            raise AppError("origin_forbidden", "登录来源不匹配", 403)
    with request.app.state.engine.begin() as db:
        # Expired counters contain only short-lived abuse-control state.
        query(
            db,
            """DELETE FROM mfg_password_login_limits WHERE bucket IN
            (SELECT bucket FROM mfg_password_login_limits WHERE expires_at<=now() LIMIT 100 FOR UPDATE SKIP LOCKED)""",
        )
        uid, error = authenticate(
            db, body.username.strip().lower(), body.password.get_secret_value(), peer
        )
        if uid:
            return session(db, request, uid, body.client, body.workstation)
        audit(
            db,
            "auth.failed",
            "password",
            detail={"reason": error},
            request_id=request.state.request_id,
        )
    if error == "login_rate_limited":
        raise AppError(error, "尝试过于频繁，请稍后再试", 429)
    raise AppError(error, "账号或密码错误，或账号无登录权限", 401)


@router.post("/admin/users", status_code=201)
def create(body: NewAccount, request: Request, user: Admin):
    secure_peer(request)
    with request.app.state.engine.begin() as db:
        lock_target(db, user["id"], user["id"])
        return ok(
            create_account(
                db,
                username=body.username,
                password=body.password.get_secret_value(),
                name=body.name,
                roles=body.roles,
                feishu_id=body.feishu_user_id,
                actor=user["id"],
                reason=body.reason,
                request_id=request.state.request_id,
            )
        )


@router.put("/admin/users/{uid}/credentials")
def credentials(uid: UUID, body: Credentials, request: Request, user: Admin):
    secure_peer(request)
    if not body.reason.strip():
        raise AppError("reason_required", "请填写操作原因", 422)
    with request.app.state.engine.begin() as db:
        lock_target(db, uid, user["id"])
        return ok(
            set_credentials(
                db,
                uid,
                body.username,
                body.password.get_secret_value(),
                user["id"],
                body.reason,
                request.state.request_id,
            )
        )
