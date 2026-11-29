import threading
import time

import httpx
from app.core.errors import AppError


class FeishuError(AppError):
    def __init__(self, response_status=None):
        self.response_status = response_status
        super().__init__("feishu_unavailable", "飞书请求未完成，请重试", 502)


class FeishuClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.client = httpx.Client(base_url=cfg.feishu_base_url, timeout=6, follow_redirects=False)
        self._token = None
        self._expires = 0
        self._lock = threading.Lock()

    def request(self, method, path, *, retry_attempts=3, **kwargs):
        for attempt in range(retry_attempts):
            try:
                res = self.client.request(method, path, **kwargs)
            except httpx.RequestError:
                if attempt + 1 == retry_attempts:
                    raise FeishuError() from None
            else:
                if res.is_success:
                    try:
                        data = res.json()
                    except ValueError:
                        raise FeishuError() from None
                    if (
                        isinstance(data, dict)
                        and data.get("code", 0) == 0
                        and not data.get("error")
                    ):
                        return data
                    raise FeishuError()
                if res.status_code < 500 and res.status_code != 429:
                    raise FeishuError(res.status_code)
            if attempt + 1 < retry_attempts:
                time.sleep(0.1 * 2**attempt)
        raise FeishuError()

    def tenant_token(self):
        with self._lock:
            if self._token and time.monotonic() < self._expires:
                return self._token
            obj = self.request(
                "POST",
                "/open-apis/auth/v3/tenant_access_token/internal",
                json={
                    "app_id": self.cfg.feishu_app_id,
                    "app_secret": self.cfg.feishu_app_secret.get_secret_value(),
                },
            )
            if not obj.get("tenant_access_token"):
                raise FeishuError()
            self._token = obj["tenant_access_token"]
            self._expires = time.monotonic() + max(0, int(obj.get("expire", 0)) - 300)
            return self._token

    def exchange_code(self, code, redirect_uri=None):
        data = {
            "grant_type": "authorization_code",
            "client_id": self.cfg.feishu_app_id,
            "client_secret": self.cfg.feishu_app_secret.get_secret_value(),
            "code": code,
        }
        if redirect_uri:
            data["redirect_uri"] = redirect_uri
        token = self.request("POST", "/open-apis/authen/v2/oauth/token", json=data).get(
            "access_token"
        )
        if not token:
            raise FeishuError()
        obj = self.request(
            "GET", "/open-apis/authen/v1/user_info", headers={"Authorization": "Bearer " + token}
        ).get("data", {})
        if not obj.get("open_id") or not obj.get("name"):
            raise FeishuError()
        return {
            key: obj.get(key) or None
            for key in ("open_id", "user_id", "union_id", "name", "avatar_url")
        }
