"""T5: site identity cache, upstream validation and the platform's internal assertion."""

import base64
import hashlib
import hmac
import json
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from app.config import settings
from app.core.errors import AppError
from starlette.requests import Request

SECRET = b"s" * 40
USER = {"id": str(uuid4()), "name": "测试", "mfg_roles": ["MFG_OPERATOR"], "workstation": "PC-01",
        "expires_at": "2026-12-01T12:00:00+00:00"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    monkeypatch.setenv("MFG_DATABASE_URL", "postgresql+psycopg://unused@localhost/unused")
    monkeypatch.setenv("MFG_PUBLIC_BASE_URL", "https://localhost")
    secret = tmp_path / "identity-secret"
    secret.write_bytes(SECRET)
    monkeypatch.setenv("MFG_INTERNAL_IDENTITY_SECRET_FILE", str(secret))
    settings.cache_clear()
    from app.main import app as main_app

    # Importing site_gateway installs its override on app.main; keep it local to this test.
    monkeypatch.setattr(main_app, "dependency_overrides", dict(main_app.dependency_overrides))
    from app import site_gateway

    clock = Clock()
    monkeypatch.setattr(site_gateway, "time", clock)
    monkeypatch.setattr(site_gateway, "_cache", type(site_gateway._cache)())
    monkeypatch.setattr(site_gateway, "query", lambda *args, **kwargs: None)
    site_gateway.assertion_secret.cache_clear()
    state = SimpleNamespace(calls=[], answer=lambda request: httpx.Response(200, json={"data": USER}))

    def handler(request):
        state.calls.append(request)
        return state.answer(request)

    monkeypatch.setattr(site_gateway, "client", httpx.Client(transport=httpx.MockTransport(handler)))
    yield site_gateway, state, clock
    settings.cache_clear()


@contextmanager
def no_transaction():
    yield None


def request(method="GET", session="token-a", headers=(), request_id=None):
    raw = [(b"cookie", f"rp1_session={session}; rp1_csrf=csrf".encode())] + [
        (k.lower().encode(), v.encode()) for k, v in headers
    ]
    app = SimpleNamespace(state=SimpleNamespace(engine=SimpleNamespace(begin=no_transaction)))
    req = Request({"type": "http", "method": method, "headers": raw, "app": app})
    if request_id:
        req.state.request_id = request_id
    return req


def sign(claims, secret=SECRET):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    mac = hmac.new(secret, f"v1.{body}".encode(), hashlib.sha256).digest()
    return f"v1.{body}." + base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def test_reads_are_cached_for_30_seconds_per_session(gateway):
    site_gateway, state, clock = gateway
    for _ in range(3):
        assert site_gateway.site_user(request())["id"] == USER["id"]
    assert len(state.calls) == 1
    site_gateway.site_user(request(session="token-b"))
    assert len(state.calls) == 2
    clock.now += 29
    site_gateway.site_user(request())
    assert len(state.calls) == 2
    clock.now += 2
    req = request()
    site_gateway.site_user(req)
    assert len(state.calls) == 3
    assert req.state.workstation == "PC-01" and req.state.session_expires.year == 2026
    # The key is sha256(rp1_session), never the raw token.
    assert all(len(key) == 64 and "token" not in key for key in site_gateway._cache)


def test_cache_has_a_size_limit(gateway, monkeypatch):
    site_gateway, state, _ = gateway
    monkeypatch.setattr(site_gateway, "CACHE_LIMIT", 2)
    for name in ("a", "b", "c"):
        site_gateway.site_user(request(session=name))
    assert len(site_gateway._cache) == 2
    site_gateway.site_user(request(session="a"))
    assert len(state.calls) == 4


def test_writes_are_never_cached_and_forward_csrf(gateway):
    site_gateway, state, _ = gateway
    for _ in range(2):
        site_gateway.site_user(request("POST", headers=[("X-CSRF-Token", "csrf")]))
    assert [c.method for c in state.calls] == ["POST", "POST"]
    assert all(c.headers["X-CSRF-Token"] == "csrf" for c in state.calls)
    assert not site_gateway._cache
    site_gateway.site_user(request())
    assert len(state.calls) == 3


def test_request_id_is_forwarded(gateway):
    site_gateway, state, _ = gateway
    site_gateway.site_user(request(request_id="abc123"))
    assert state.calls[0].headers["X-Request-ID"] == "abc123"


@pytest.mark.parametrize(
    "response,status",
    [
        (httpx.Response(401), 401),
        (httpx.Response(403), 403),
        (httpx.Response(500), 503),
        (httpx.Response(200, content=b"<html>"), 503),
        (httpx.Response(200, json=["data"]), 503),
        (httpx.Response(200, json={"data": {"id": 1, "name": "x", "mfg_roles": []}}), 503),
        (httpx.Response(200, json={"data": {"id": "u", "name": "x"}}), 503),
    ],
)
def test_upstream_errors_map_to_401_403_or_503(gateway, response, status):
    site_gateway, state, _ = gateway
    state.answer = lambda request: response
    with pytest.raises(AppError) as raised:
        site_gateway.site_user(request())
    assert raised.value.status == status
    assert not site_gateway._cache


def test_valid_assertion_skips_the_platform(gateway):
    site_gateway, state, clock = gateway
    claims = {"id": USER["id"], "name": "测试", "mfg_roles": ["MFG_ADMIN"], "workstation": None,
              "iat": int(clock.now), "exp": int(clock.now) + 30}
    req = request(headers=[(site_gateway.ASSERTION_HEADER, sign(claims))])
    user = site_gateway.site_user(req)
    assert user["mfg_roles"] == ["MFG_ADMIN"] and user["system"] == "MFG"
    assert req.state.workstation is None and state.calls == []


@pytest.mark.parametrize("case", ["signature", "expired", "too_long", "future", "garbage", "write"])
def test_invalid_assertion_is_401_without_cookie_fallback(gateway, case):
    site_gateway, state, clock = gateway
    now = int(clock.now)
    claims = {"id": USER["id"], "name": "测试", "mfg_roles": ["MFG_ADMIN"], "workstation": None,
              "iat": now, "exp": now + 30}
    token = sign(claims)
    method = "GET"
    if case == "signature":
        token = sign(claims, b"x" * 40)
    elif case == "expired":
        token = sign(claims | {"iat": now - 40, "exp": now - 10})
    elif case == "too_long":
        token = sign(claims | {"exp": now + 3600})
    elif case == "future":
        token = sign(claims | {"iat": now + 60, "exp": now + 90})
    elif case == "garbage":
        token = "v1.not.base64!"
    else:
        method = "POST"
    with pytest.raises(AppError) as raised:
        site_gateway.site_user(request(method, headers=[(site_gateway.ASSERTION_HEADER, token)]))
    assert raised.value.status == 401 and raised.value.code == "internal_identity_invalid"
    assert state.calls == []


def test_assertion_without_configured_secret_is_rejected(gateway, monkeypatch):
    site_gateway, state, clock = gateway
    monkeypatch.delenv("MFG_INTERNAL_IDENTITY_SECRET_FILE")
    settings.cache_clear()
    claims = {"id": USER["id"], "name": "n", "mfg_roles": [], "iat": int(clock.now),
              "exp": int(clock.now) + 30}
    with pytest.raises(AppError) as raised:
        site_gateway.site_user(request(headers=[(site_gateway.ASSERTION_HEADER, sign(claims))]))
    assert raised.value.status == 401 and state.calls == []


def test_concurrent_misses_for_one_session_call_the_platform_once(gateway):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    site_gateway, state, _ = gateway
    release = threading.Event()

    def slow(request):
        release.wait(5)
        return httpx.Response(200, json={"data": USER})

    state.answer = slow
    with ThreadPoolExecutor(10) as pool:
        futures = [pool.submit(site_gateway.site_user, request()) for _ in range(10)]
        release.set()
        assert all(f.result()["id"] == USER["id"] for f in futures)
    assert len(state.calls) == 1
    assert site_gateway._inflight == {}
