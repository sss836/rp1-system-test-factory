from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from fake_feishu.main import app


def test_exchange(monkeypatch):
    monkeypatch.setenv("MFG_FEISHU_APP_SECRET", "fixture-only")
    monkeypatch.setenv("MFG_FEISHU_APP_ID", "local-test")
    client = TestClient(app, follow_redirects=False)
    callback = "https://localhost/callback"
    response = client.post(
        "/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": "local-test", "app_secret": "fixture-only"},
    )
    assert response.json()["code"] == 0
    path = "/open-apis/authen/v1/authorize"
    query = {"client_id": "local-test", "state": "test-state", "redirect_uri": callback}
    assert "张三" in client.get(path, params=query).text
    query["user"] = "operator"
    loc = client.get(path, params=query).headers["location"]
    params = parse_qs(urlsplit(loc).query)
    assert params["state"] == ["test-state"]
    path = "/open-apis/authen/v2/oauth/token"
    payload = {
        "client_id": "local-test",
        "client_secret": "fixture-only",
        "code": params["code"][0],
    }
    token = client.post(path, json=payload).json()["access_token"]
    assert client.post(path, json=payload).status_code == 400
    assert (
        client.get(
            "/open-apis/authen/v1/user_info", headers={"Authorization": "Bearer " + token}
        ).json()["data"]["user_id"]
        == "operator"
    )
