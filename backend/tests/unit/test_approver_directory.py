"""T15 item 7: the worker's signed lookup of approvers on the main platform."""

import json

import httpx
import pytest
from app.config import Settings, settings
from app.core.errors import AppError
from pydantic import ValidationError

KEY = b"k" * 32
URL = "http://api:8000/api/v1/internal/feishu-identities"


def account(feishu, *, enabled=True, review=True, release=True):
    return {
        "feishu_user_id": feishu,
        "user_id": "uid-" + feishu,
        "enabled": enabled,
        "permissions": {"review": review, "release": release},
    }


@pytest.fixture
def directory(monkeypatch, tmp_path):
    from app.core import internal_hmac
    from app.services import approver_directory

    secret = tmp_path / "internal_identity_secret"
    secret.write_bytes(KEY + b"\n")
    monkeypatch.setenv("MFG_DATABASE_URL", "postgresql+psycopg://unused@localhost/unused")
    monkeypatch.setenv("MFG_PUBLIC_BASE_URL", "https://localhost")
    monkeypatch.setenv("MFG_INTERNAL_IDENTITY_SECRET_FILE", str(secret))
    monkeypatch.setenv("MFG_APPROVER_LOOKUP_URL", URL)
    settings.cache_clear()
    internal_hmac.secret.cache_clear()
    state = {
        "requests": [],
        "answer": lambda request: httpx.Response(200, json={"data": {"items": []}}),
    }

    def handler(request):
        state["requests"].append(request)
        return state["answer"](request)

    monkeypatch.setattr(
        approver_directory, "client", httpx.Client(transport=httpx.MockTransport(handler))
    )
    yield approver_directory, state, secret
    settings.cache_clear()
    internal_hmac.secret.cache_clear()


def test_signature_matches_the_platform():
    """Same vector as the platform's backend/tests/test_internal_identity.py."""
    from app.core.internal_hmac import request_signature

    body = b'{"feishu_user_ids":["f7cb567e"]}'
    header = request_signature(KEY, "POST", "/api/v1/internal/feishu-identities", body, 1764547200)
    assert header == "v1.1764547200.2Ssa4gnhFcZFDtxfAukok8U2OUf8yDkK-PEa6p5K09U"


def test_lookup_url_needs_the_secret_and_http(monkeypatch):
    base = {"database_url": "postgresql://test", "public_base_url": "https://localhost"}
    monkeypatch.delenv("MFG_INTERNAL_IDENTITY_SECRET_FILE", raising=False)
    with pytest.raises(ValidationError, match="MFG_INTERNAL_IDENTITY_SECRET_FILE"):
        Settings(**base, approver_lookup_url=URL)
    with pytest.raises(ValidationError, match="http"):
        Settings(**base, approver_lookup_url="api:8000", internal_identity_secret_file="/run/x")
    assert Settings(**base).approver_lookup_url == ""


def test_lookup_is_signed_and_keeps_only_requested_ids(directory):
    from app.core.internal_hmac import REQUEST_HEADER, request_signature

    module, state, _ = directory
    state["answer"] = lambda request: httpx.Response(
        200, json={"data": {"items": [account("b"), account("a"), account("not-asked")]}}
    )
    assert set(module.platform_accounts(["b", "a", "b"])) == {"a", "b"}
    request = state["requests"][0]
    assert request.method == "POST" and str(request.url) == URL
    assert json.loads(request.content) == {"feishu_user_ids": ["a", "b"]}
    header = request.headers[REQUEST_HEADER]
    issued = int(header.split(".")[1])
    assert header == request_signature(KEY, "POST", request.url.path, request.content, issued)


@pytest.mark.parametrize(
    "answer,code",
    [
        (lambda r: httpx.Response(401, json={}), "approver_lookup_rejected"),
        (lambda r: httpx.Response(404, json={}), "approver_lookup_rejected"),
        (lambda r: httpx.Response(503, json={}), "approver_lookup_unavailable"),
        (lambda r: httpx.Response(200, text="not json"), "approver_lookup_unavailable"),
        (
            lambda r: httpx.Response(200, json={"data": {"items": [{"feishu_user_id": "a"}]}}),
            "approver_lookup_unavailable",
        ),
        (
            lambda r: httpx.Response(
                200, json={"data": {"items": [account("a") | {"enabled": "yes"}]}}
            ),
            "approver_lookup_unavailable",
        ),
    ],
)
def test_lookup_failures_raise_without_a_decision(directory, answer, code):
    module, state, _ = directory
    state["answer"] = answer
    with pytest.raises(AppError) as raised:
        module.check(None, ["a"], "review")
    assert raised.value.code == code


def test_unreachable_platform_and_missing_secret(directory):
    module, state, secret = directory

    def refused(request):
        raise httpx.ConnectError("refused", request=request)

    state["answer"] = refused
    with pytest.raises(AppError) as raised:
        module.platform_accounts(["a"])
    assert raised.value.code == "approver_lookup_unavailable"
    from app.core import internal_hmac

    # The secret is read once per process, like mfg-api's; a fresh process finds it missing.
    secret.unlink()
    internal_hmac.secret.cache_clear()
    with pytest.raises(AppError) as raised:
        module.platform_accounts(["a"])
    assert raised.value.code == "approver_lookup_unconfigured"


@pytest.mark.parametrize(
    "accounts,kind,reason",
    [
        ([account("a"), account("b")], "review", None),
        ([account("a")], "review", "approver_unbound"),
        ([account("a"), account("b", enabled=False)], "review", "approver_disabled"),
        ([account("a"), account("b", release=False)], "release", "approver_role_invalid"),
        ([account("a"), account("b", release=False)], "review", None),
    ],
)
def test_every_approver_needs_an_enabled_bound_account_with_the_permission(
    directory, accounts, kind, reason
):
    module, state, _ = directory
    state["answer"] = lambda request: httpx.Response(200, json={"data": {"items": accounts}})
    why, ids = module.check(None, ["a", "b"], kind)
    assert why == reason
    assert ids == sorted(item["user_id"] for item in accounts)


def test_no_approvers_is_refused_without_asking(directory):
    module, state, _ = directory
    assert module.check(None, [], "review") == ("approver_role_invalid", [])
    assert state["requests"] == []
