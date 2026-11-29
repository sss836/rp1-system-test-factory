"""开发用飞书替身，仅在开发 Compose 中启用。"""

import os
from html import escape
from secrets import compare_digest, token_urlsafe
from time import monotonic
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from fake_feishu.approval import router as approval_router

app = FastAPI(title="本地模拟飞书")
app.include_router(approval_router)
users = {
    "operator": "张三",
    "planner": "李四",
    "qa": "质量王五",
    "admin": "管理员",
    "guest": "未授权用户",
}
codes = {}
tokens = {}


def allowed_redirect(uri):
    target = urlsplit(uri)
    return (
        target.scheme in {"http", "https"}
        and target.hostname in {"localhost", "127.0.0.1"}
        and not target.username
        and not target.fragment
    ) or uri == os.getenv("FAKE_REDIRECT_URI")


class Client(BaseModel):
    app_id: str
    app_secret: str


@app.post("/open-apis/auth/v3/tenant_access_token/internal")
def tenant(client: Client):
    if (
        not compare_digest(client.app_secret, os.environ["MFG_FEISHU_APP_SECRET"])
        or client.app_id != os.environ["MFG_FEISHU_APP_ID"]
    ):
        raise HTTPException(401)
    return {"code": 0, "tenant_access_token": token_urlsafe(32), "expire": 7200}


@app.get("/open-apis/authen/v1/authorize")
def authorize(redirect_uri: str, state: str, client_id: str = "", app_id: str = "", user: str = ""):
    if (
        not allowed_redirect(redirect_uri)
        or (client_id or app_id) != os.environ["MFG_FEISHU_APP_ID"]
    ):
        raise HTTPException(400)
    if not user:
        links = []
        for key, name in users.items():
            query = urlencode(
                {
                    "redirect_uri": redirect_uri,
                    "state": state,
                    "client_id": client_id or app_id,
                    "user": key,
                }
            )
            links.append(f'<p><a href="?{escape(query)}">{name}</a></p>')
        return HTMLResponse("<h1>模拟飞书登录</h1>" + "".join(links))
    if user not in users:
        raise HTTPException(400)
    code = token_urlsafe(32)
    codes[code] = (user, redirect_uri, monotonic() + 120)
    separator = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(
        redirect_uri + separator + urlencode({"code": code, "state": state}), status_code=302
    )


class Exchange(BaseModel):
    client_id: str
    client_secret: str
    code: str
    redirect_uri: str = ""


@app.post("/open-apis/authen/v2/oauth/token")
def exchange(body: Exchange):
    if (
        not compare_digest(body.client_secret, os.environ["MFG_FEISHU_APP_SECRET"])
        or body.client_id != os.environ["MFG_FEISHU_APP_ID"]
    ):
        raise HTTPException(401)
    item = codes.pop(body.code, None)
    if not item or monotonic() >= item[2] or (body.redirect_uri and body.redirect_uri != item[1]):
        raise HTTPException(400)
    token = token_urlsafe(32)
    tokens[token] = (item[0], monotonic() + 3600)
    return {"code": 0, "access_token": token, "token_type": "Bearer", "expires_in": 3600}


@app.get("/open-apis/authen/v1/user_info")
def user_info(authorization: str = Header("")):
    item = tokens.get(authorization.removeprefix("Bearer "))
    if not authorization.startswith("Bearer ") or not item or item[1] < monotonic():
        raise HTTPException(401)
    return {
        "code": 0,
        "data": {
            "open_id": "fake_" + item[0],
            "user_id": None if item[0] == "guest" else item[0],
            "name": users[item[0]],
            "tenant_key": "fake",
        },
    }
