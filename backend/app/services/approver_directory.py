"""Who may decide a review or release (T15 item 7).

Site deployment (``MFG_APPROVER_LOOKUP_URL`` set): the main platform is the only source.
Every Feishu user_id that decided an instance must be bound to an enabled platform account
with the permission for the task kind, as the platform reports it when the worker applies
the decision. Local ``mfg_users`` rows and roles are not consulted.

Standalone deployment (no URL): ``mfg_users.feishu_user_id`` with ``MFG_QA`` or
``MFG_ADMIN`` decides, as before.

When the platform cannot answer, ``check`` raises before anything is written, so the
caller's inbox or poll event retries and no decision is recorded.
"""

import json
import logging
import time

import httpx
from app.config import settings
from app.core.errors import AppError
from app.core.internal_hmac import REQUEST_HEADER, request_signature, secret
from app.services.business_db import query

# One pooled client per process; the platform api answers on the site network.
client = httpx.Client(trust_env=False, timeout=5)
log = logging.getLogger("mfg.approver_directory")


def unavailable():
    return AppError("approver_lookup_unavailable", "主平台账号查询暂不可用", 503)


def valid(item):
    permissions = item.get("permissions") if isinstance(item, dict) else None
    return (
        isinstance(permissions, dict)
        and isinstance(item.get("feishu_user_id"), str)
        and isinstance(item.get("user_id"), str)
        and isinstance(item.get("enabled"), bool)
        and all(isinstance(permissions.get(kind), bool) for kind in ("review", "release"))
    )


def platform_accounts(feishu_user_ids):
    """Signed lookup: {feishu_user_id: account}. Unbound ids are absent from the answer."""
    config = settings()
    try:
        key = secret(str(config.internal_identity_secret_file))
    except (OSError, ValueError) as exc:
        log.warning("approver_lookup.secret_unreadable reason=%s", type(exc).__name__)
        raise AppError(
            "approver_lookup_unconfigured", "量产服务的内部签名密钥不可用", 503
        ) from None
    ids = sorted(set(feishu_user_ids))
    body = json.dumps({"feishu_user_ids": ids}, separators=(",", ":")).encode()
    url = httpx.URL(config.approver_lookup_url)
    headers = {
        REQUEST_HEADER: request_signature(key, "POST", url.path, body, int(time.time())),
        "Content-Type": "application/json",
    }
    try:
        response = client.post(url, content=body, headers=headers)
    except httpx.HTTPError as exc:
        log.warning("approver_lookup.request_failed reason=%s", type(exc).__name__)
        raise unavailable() from None
    if response.status_code in (401, 404):
        # 401: the two secrets differ. 404: the platform has no secret configured, or the
        # request went through nginx, which hides /api/v1/internal/.
        log.warning("approver_lookup.rejected status=%s", response.status_code)
        raise AppError("approver_lookup_rejected", "主平台拒绝了量产服务的账号查询", 502)
    if response.status_code != 200:
        log.warning("approver_lookup.failed status=%s", response.status_code)
        raise unavailable()
    try:
        items = response.json()["data"]["items"]
    except (ValueError, KeyError, TypeError):
        items = None
    if not isinstance(items, list) or not all(valid(item) for item in items):
        log.warning("approver_lookup.invalid_response")
        raise unavailable()
    return {item["feishu_user_id"]: item for item in items if item["feishu_user_id"] in ids}


def check(conn, approvers, kind):
    """Return (reason or None, platform account ids or None in standalone mode)."""
    if not settings().approver_lookup_url:
        authorized = (
            query(
                conn,
                """SELECT DISTINCT u.feishu_user_id FROM mfg_users u JOIN mfg_user_roles r ON r.user_id=u.id
            WHERE u.active AND r.role IN ('MFG_QA','MFG_ADMIN') AND u.feishu_user_id=ANY(:users)""",
                users=approvers,
            )
            .scalars()
            .all()
        )
        ok = approvers and set(approvers) == set(authorized)
        return (None if ok else "approver_role_invalid"), None
    if not approvers:
        return "approver_role_invalid", []
    accounts = platform_accounts(approvers)
    found = [accounts.get(user) for user in approvers]
    ids = sorted({account["user_id"] for account in found if account})
    if any(account is None for account in found):
        return "approver_unbound", ids
    if not all(account["enabled"] for account in found):
        return "approver_disabled", ids
    if not all(account["permissions"][kind] for account in found):
        return "approver_role_invalid", ids
    return None, ids
