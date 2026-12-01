"""T6: the site app mounts only business routes and health checks."""

from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

IDENTITY = {"id": str(uuid4()), "name": "现场执行者", "mfg_roles": ["MFG_OPERATOR"],
            "workstation": "PC-S6", "expires_at": "2026-12-01T12:00:00+00:00"}


def test_site_app_has_no_account_or_admin_pages(business_app, monkeypatch):
    _, standalone, _ = business_app
    from app import site_gateway

    # site_gateway builds its own app and leaves app.main.app untouched.
    assert site_gateway.app is not standalone
    assert not standalone.dependency_overrides
    monkeypatch.setattr(site_gateway, "_cache", type(site_gateway._cache)())
    monkeypatch.setattr(site_gateway, "client", httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"data": IDENTITY}))))
    paths = set(site_gateway.app.openapi()["paths"])
    assert not {p for p in paths if p.startswith(("/api/v1/auth", "/api/v1/admin/users",
                                                    "/api/v1/admin/audit", "/api/v1/admin/outbox",
                                                    "/api/v1/admin/roles"))}
    with TestClient(site_gateway.app, base_url="https://localhost") as site:
        site.cookies.set("rp1_session", "site-token")
        site.cookies.set("rp1_csrf", "csrf")
        site.headers["X-CSRF-Token"] = "csrf"
        for method, path in [("POST", "/api/v1/auth/login"), ("GET", "/api/v1/auth/me"),
                             ("GET", "/api/v1/auth/feishu/login"), ("GET", "/api/v1/admin/users"),
                             ("GET", "/api/v1/admin/audit"), ("POST", "/api/v1/admin/outbox/1/retry")]:
            assert site.request(method, path).status_code == 404, path
        assert site.get("/healthz").status_code == 200
        assert site.get("/readyz").status_code == 200
        assert site.get("/api/v1/factory/stations").status_code == 200
        receipt = site.put("/api/v1/whole-machine/presence/" + str(uuid4()),
                           json={"station_name": "现场", "robots": [], "sharing_interval_seconds": 300})
        assert receipt.status_code == 200 and receipt.json()["data"]["source_id"] == "PC-S6"
    # The standalone deployment keeps its account routes.
    assert "/api/v1/auth/login" in standalone.openapi()["paths"]
