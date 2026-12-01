"""Same-origin site deployment. Site sessions own identity and authorization on every request.

Identity sources, in order:
1. ``X-RP1-Internal-Identity`` from the platform's server-side reader: an HMAC-signed,
   30-second assertion. A present but invalid assertion is a 401; there is no fallback.
2. The platform's ``/api/v1/factory/site-identity`` for the request's cookies. Read requests
   cache the answer for 30 seconds per sha256(rp1_session); writes always ask again, so
   CSRF is checked on every write.
"""
import base64
import hashlib
import hmac
import json
import logging
import time
from collections import OrderedDict
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from threading import Lock

import httpx
from fastapi import Request

from app.config import settings
from app.core.auth import current_user
from app.core.errors import AppError
from app.main import create_site_app
from app.services.business_db import query

IDENTITY_URL = "http://api:8000/api/v1/factory/site-identity"
ASSERTION_HEADER = "X-RP1-Internal-Identity"
CACHE_SECONDS = 30
CACHE_LIMIT = 2048
# Assertions are valid for 30 s; allow a little clock skew between the two containers.
ASSERTION_SKEW = 5

# One pooled client per process instead of a new connection per request.
client = httpx.Client(trust_env=False, timeout=5)
_cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_cache_lock = Lock()
# One upstream call per session key at a time; concurrent misses wait for it.
_inflight: dict[str, Lock] = {}
log = logging.getLogger("mfg.site_gateway")


def unavailable():
    return AppError("identity_unavailable", "工厂账号服务暂不可用", 503)


def cached(key):
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None:
            return None
        if entry[0] <= now:
            del _cache[key]
            return None
        _cache.move_to_end(key)
        return dict(entry[1])


def remember(key, user):
    with _cache_lock:
        _cache[key] = (time.monotonic() + CACHE_SECONDS, dict(user))
        _cache.move_to_end(key)
        while len(_cache) > CACHE_LIMIT:
            _cache.popitem(last=False)


def cached_read(key, fetch):
    """Return the cached identity, fetching it once even when many reads miss together."""
    user = cached(key)
    if user is not None:
        return user
    with _cache_lock:
        flight = _inflight.setdefault(key, Lock())
    try:
        with flight:
            user = cached(key)
            if user is None:
                user = fetch()
                remember(key, user)
            return user
    finally:
        with _cache_lock:
            if _inflight.get(key) is flight and not flight.locked():
                del _inflight[key]


def valid_identity(user):
    return (
        isinstance(user, dict)
        and isinstance(user.get("id"), str)
        and isinstance(user.get("name"), str)
        and isinstance(user.get("mfg_roles"), list)
        and all(isinstance(role, str) for role in user["mfg_roles"])
        and (user.get("workstation") is None or isinstance(user["workstation"], str))
        and (user.get("expires_at") is None or isinstance(user["expires_at"], str))
    )


def ask_platform(request, cookies, method):
    headers = {
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
        "X-CSRF-Token": request.headers.get("X-CSRF-Token", ""),
    }
    request_id = getattr(request.state, "request_id", None)
    if request_id:
        headers["X-Request-ID"] = request_id
    try:
        response = client.request(method, IDENTITY_URL, headers=headers)
    except httpx.HTTPError as exc:
        raise unavailable() from exc
    if response.status_code in (401, 403):
        raise AppError("factory_access_required", "请使用有效的工厂账号登录", response.status_code)
    if response.status_code != 200:
        raise unavailable()
    try:
        body = response.json()
    except ValueError:
        body = None
    user = body.get("data") if isinstance(body, dict) else None
    if not valid_identity(user):
        log.warning("site_identity.invalid_response")
        raise unavailable()
    return user


@lru_cache
def assertion_secret(path):
    secret = Path(path).read_bytes().strip()
    if len(secret) < 32:
        raise ValueError("internal identity secret too short")
    return secret


def b64decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def asserted_identity(token):
    """Verify a platform assertion: v1.<base64url JSON>.<base64url HMAC-SHA256>."""
    path = settings().internal_identity_secret_file
    try:
        if not path:
            raise ValueError("not configured")
        version, body, signature = token.split(".")
        expected = hmac.new(assertion_secret(str(path)), f"{version}.{body}".encode(), hashlib.sha256).digest()
        if version != "v1" or not hmac.compare_digest(b64decode(signature), expected):
            raise ValueError("bad signature")
        claims = json.loads(b64decode(body))
        now = time.time()
        if not (
            isinstance(claims, dict)
            and isinstance(claims.get("iat"), int)
            and isinstance(claims.get("exp"), int)
            and claims["iat"] <= now + ASSERTION_SKEW
            and claims["exp"] - claims["iat"] <= 30
            and now < claims["exp"]
        ):
            raise ValueError("expired")
        user = {key: claims.get(key) for key in ("id", "name", "mfg_roles", "workstation")}
        if not valid_identity(user):
            raise ValueError("bad claims")
    except (OSError, ValueError, TypeError) as exc:
        log.warning("site_identity.assertion_rejected reason=%s", type(exc).__name__)
        raise AppError("internal_identity_invalid", "内部身份断言无效", 401) from None
    return user | {"kind": "HUMAN", "system": "MFG"}


def site_user(request: Request):
    token = request.headers.get(ASSERTION_HEADER)
    if token is not None:
        # Only the platform's read-only reader sends assertions.
        if request.method not in {"GET", "HEAD"}:
            raise AppError("internal_identity_invalid", "内部身份断言只用于读取", 401)
        user = asserted_identity(token)
        request.state.workstation = user.get("workstation") or None
        request.state.session_expires = None
        return user
    cookies = {key: request.cookies[key] for key in ("rp1_session", "rp1_csrf") if key in request.cookies}
    if not cookies.get("rp1_session"):
        raise AppError("login_required", "请先登录大屏", 401)
    read = request.method in {"GET", "HEAD"}
    key = hashlib.sha256(cookies["rp1_session"].encode()).hexdigest()
    if read:
        user = cached_read(key, lambda: ask_platform(request, cookies, "GET"))
    else:
        user = ask_platform(request, cookies, "POST")
    # The site session decides the workstation; request bodies must agree with it (T4).
    request.state.workstation = user.get("workstation") or None
    try:
        expires = user.get("expires_at")
        request.state.session_expires = datetime.fromisoformat(expires) if expires else None
    except ValueError as exc:
        raise unavailable() from exc
    if not read:
        # Only create an author reference. The site remains the authority for all grants.
        with request.app.state.engine.begin() as conn:
            query(conn, """INSERT INTO mfg_users(id,name) VALUES(:id,:name) ON CONFLICT(id)
                  DO UPDATE SET name=excluded.name WHERE mfg_users.name IS DISTINCT FROM excluded.name""",
                  id=user["id"], name=user["name"])
    return user


# The site app is separate from app.main.app; only it uses site sessions (T6).
app = create_site_app()
app.dependency_overrides[current_user] = site_user
