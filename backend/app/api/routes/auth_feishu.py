import base64
import json
import re
import secrets
from hashlib import sha256
from urllib.parse import unquote, urlencode, urlsplit
from uuid import uuid4

from app.config import settings
from app.core.audit import audit
from app.core.auth import current_user, digest, identity
from app.core.errors import AppError, ok
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

router = APIRouter(prefix="/api/v1/auth")
FLOW_COOKIE = "rp1_login"
CALLBACK = "/api/v1/auth/feishu/callback"


def invalid():
    return AppError("invalid_login_request", "登录请求无效或已过期，请重新登录", 400)


def local_path(path):
    if len(path) > 2048:
        raise invalid()
    value = path
    for _ in range(4):
        if (
            not value.startswith("/")
            or value.startswith("//")
            or "\\" in value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
        ):
            raise invalid()
        decoded = unquote(value)
        if decoded == value:
            return path
        value = decoded
    raise invalid()


def loopback(uri):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9]\d{3,4})/cb", uri, re.ASCII)
    if not match or not 1024 <= int(match[1]) <= 65535:
        raise invalid()
    return uri


def audit_failure(request):
    with request.app.state.engine.begin() as db:
        audit(db, "auth.failed", request.url.path, request_id=request.state.request_id)


def callback_url():
    return settings().public_base_url.rstrip("/") + CALLBACK


def start(request, kind, state, next_path=None, redirect=None, challenge=None, station=None):
    browser = secrets.token_urlsafe(32)
    try:
        with request.app.state.engine.begin() as db:
            db.execute(
                text("""INSERT INTO mfg_auth_requests(state_hash,browser_hash,kind,next_path,desktop_redirect,
                code_challenge,workstation,expires_at) VALUES(:state,:browser,:kind,:path,:redirect,:challenge,:station,now()+interval '5 minutes')"""),
                {
                    "state": digest(state),
                    "browser": digest(browser),
                    "kind": kind,
                    "path": next_path,
                    "redirect": redirect,
                    "challenge": challenge,
                    "station": station,
                },
            )
    except IntegrityError:
        raise invalid() from None
    query = urlencode(
        {
            "client_id": settings().feishu_app_id,
            "redirect_uri": callback_url(),
            "state": state,
            "response_type": "code",
        }
    )
    uri = settings().feishu_accounts_url.rstrip("/") + "/open-apis/authen/v1/authorize?" + query
    response = RedirectResponse(uri, status_code=302)
    response.set_cookie(
        FLOW_COOKIE, browser, secure=True, httponly=True, samesite="lax", path=CALLBACK, max_age=300
    )
    return response


def user_id(db, info, req_id):
    # Serialize identity binding with initial role assignment across concurrent first logins.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": info["user_id"] or info["open_id"]},
    )
    uid = db.execute(
        text(
            "SELECT id FROM mfg_users WHERE open_id=:open_id OR feishu_user_id=:user_id ORDER BY (open_id=:open_id) DESC LIMIT 1"
        ),
        info,
    ).scalar_one_or_none()
    if uid is None:
        uid = uuid4()
        db.execute(
            text("""INSERT INTO mfg_users(id,open_id,feishu_user_id,union_id,name,avatar_url)
                        VALUES(:uid,:open_id,:user_id,:union_id,:name,:avatar_url)"""),
            {**info, "uid": uid},
        )
    else:
        db.execute(
            text("""UPDATE mfg_users SET open_id=:open_id,feishu_user_id=COALESCE(:user_id,feishu_user_id),
            name=:name,union_id=COALESCE(:union_id,union_id),avatar_url=:avatar_url,last_login_at=now() WHERE id=:uid"""),
            {**info, "uid": uid},
        )
    if (
        info["user_id"]
        and info["user_id"] in {x.strip() for x in settings().bootstrap_admins.split(",")}
        and not db.scalar(
            text("SELECT EXISTS(SELECT 1 FROM mfg_user_roles WHERE user_id=:uid)"), {"uid": uid}
        )
    ):
        db.execute(
            text(
                "INSERT INTO mfg_user_roles(user_id,role,source) VALUES(:uid,'MFG_ADMIN','bootstrap')"
            ),
            {"uid": uid},
        )
        audit(db, "role.bootstrap", str(uid), actor=uid, request_id=req_id)
    identity(db, uid)
    return uid


def session(db, request, uid, client, workstation=None, destination=None):
    sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    hours = settings().session_hours
    expires = db.execute(
        text("""INSERT INTO mfg_sessions(id_hash,user_id,csrf_hash,expires_at,client,workstation)
        VALUES(:sid,:uid,:csrf,now()+ make_interval(hours => :hours),:client,:station) RETURNING expires_at"""),
        {
            "sid": digest(sid),
            "uid": uid,
            "csrf": digest(csrf),
            "hours": hours,
            "client": client,
            "station": workstation,
        },
    ).scalar_one()
    user = identity(db, uid)
    audit(db, "auth.login", client, actor=uid, request_id=request.state.request_id)
    response = (
        RedirectResponse(destination, status_code=302)
        if destination is not None
        else JSONResponse(ok({"user": user, "expires_at": expires.isoformat()}))
    )
    for name, value, http_only in [("rp1_session", sid, True), ("rp1_csrf", csrf, False)]:
        response.set_cookie(
            name,
            value,
            max_age=3600 * hours,
            secure=True,
            httponly=http_only,
            samesite="lax",
            path="/",
        )
    return response


class Code(BaseModel):
    code: str = Field(min_length=1, max_length=2048)


class DesktopCode(Code):
    code_verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")


@router.get("/config")
def auth_config():
    return ok({"app_id": settings().feishu_app_id, "jssdk_url": settings().feishu_jssdk_url})


@router.post("/login")
def password_disabled():
    raise AppError("password_login_disabled", "请使用飞书登录", 410)


@router.get("/feishu/login")
def login(request: Request, next: str = "/"):
    return start(request, "web", secrets.token_urlsafe(32), next_path=local_path(next))


@router.get("/feishu/desktop/start")
def desktop_start(
    request: Request,
    redirect: str,
    state: str,
    code_challenge: str,
    code_challenge_method: str,
    workstation: str,
):
    if (
        code_challenge_method != "S256"
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", code_challenge)
        or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", workstation)
        or not re.fullmatch(r"[A-Za-z0-9._~-]{16,128}", state)
    ):
        raise invalid()
    return start(
        request,
        "desktop",
        state,
        redirect=loopback(redirect),
        challenge=code_challenge,
        station=workstation,
    )


@router.get("/feishu/callback")
def callback(request: Request, code: str, state: str):
    try:
        with request.app.state.engine.begin() as db:
            flow = (
                db.execute(
                    text("""UPDATE mfg_auth_requests SET consumed_at=now() WHERE state_hash=:state
                AND browser_hash=:browser AND expires_at>now() AND consumed_at IS NULL RETURNING *"""),
                    {
                        "state": digest(state),
                        "browser": digest(request.cookies.get(FLOW_COOKIE, "")),
                    },
                )
                .mappings()
                .one_or_none()
            )
        if not flow:
            raise invalid()
        info = request.app.state.feishu.exchange_code(code, callback_url())
        with request.app.state.engine.begin() as db:
            uid = user_id(db, info, request.state.request_id)
            if flow["kind"] == "web":
                response = session(db, request, uid, "web", destination=flow["next_path"])
            else:
                single = secrets.token_urlsafe(32)
                db.execute(
                    text("""INSERT INTO mfg_desktop_codes(code_hash,session_payload,code_challenge,expires_at)
                    VALUES(:id,CAST(:payload AS jsonb),:challenge,now()+interval '60 seconds')"""),
                    {
                        "id": digest(single),
                        "payload": json.dumps(
                            {"uid": str(uid), "workstation": flow["workstation"]}
                        ),
                        "challenge": flow["code_challenge"],
                    },
                )
                response = RedirectResponse(
                    flow["desktop_redirect"] + "?" + urlencode({"code": single, "state": state}),
                    status_code=302,
                )
        response.delete_cookie(
            FLOW_COOKIE, path=CALLBACK, secure=True, httponly=True, samesite="lax"
        )
        return response
    except AppError:
        audit_failure(request)
        raise


@router.post("/desktop/token")
def desktop_token(request: Request, body: DesktopCode):
    challenge = (
        base64.urlsafe_b64encode(sha256(body.code_verifier.encode()).digest()).decode().rstrip("=")
    )
    with request.app.state.engine.begin() as db:
        payload = db.execute(
            text("""UPDATE mfg_desktop_codes SET consumed_at=now() WHERE code_hash=:id AND code_challenge=:challenge
            AND consumed_at IS NULL AND expires_at>now() RETURNING session_payload"""),
            {"id": digest(body.code), "challenge": challenge},
        ).scalar_one_or_none()
        if payload:
            return session(db, request, payload["uid"], "desktop", payload["workstation"])
    audit_failure(request)
    raise invalid()


@router.post("/feishu/h5")
def h5(request: Request, body: Code):
    origin = request.headers.get("origin")
    site = urlsplit(settings().public_base_url)
    if origin and origin != site.scheme + "://" + site.netloc:
        raise invalid()
    try:
        info = request.app.state.feishu.exchange_code(body.code)
        with request.app.state.engine.begin() as db:
            return session(db, request, user_id(db, info, request.state.request_id), "feishu_h5")
    except AppError:
        audit_failure(request)
        raise


@router.get("/me")
def me(request: Request, user=Depends(current_user)):
    return ok({"user": user, "expires_at": request.state.session_expires.isoformat()})


@router.post("/logout")
def logout(request: Request, user=Depends(current_user)):
    with request.app.state.engine.begin() as db:
        db.execute(
            text("UPDATE mfg_sessions SET revoked_at=now() WHERE id_hash=:sid"),
            {"sid": digest(request.cookies["rp1_session"])},
        )
        audit(db, "auth.logout", "session", actor=user["id"], request_id=request.state.request_id)
    response = Response(status_code=204)
    for name in ("rp1_session", "rp1_csrf"):
        response.delete_cookie(name, path="/", secure=True, samesite="lax")
    return response
