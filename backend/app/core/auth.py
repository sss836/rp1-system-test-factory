import secrets
from hashlib import sha256

from app.core.errors import AppError
from fastapi import Depends, Request
from sqlalchemy import text

ROLE_MAP = {
    "MFG_ADMIN": "SYSTEM_ADMIN",
    "MFG_OPERATOR": "TEST_EXECUTOR",
    "MFG_QA": "FACTORY_REVIEWER",
    "MFG_PLANNER": "VIEWER",
    "MFG_VIEWER": "VIEWER",
}


def digest(value: str):
    return sha256(value.encode()).hexdigest()


def identity(connection, uid):
    row = (
        connection.execute(
            text("SELECT id,name,feishu_user_id FROM mfg_users WHERE id=:uid AND active"),
            {"uid": uid},
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise AppError("login_required", "请先登录", 401)
    roles = (
        connection.execute(
            text("SELECT role FROM mfg_user_roles WHERE user_id=:uid ORDER BY role"), {"uid": uid}
        )
        .scalars()
        .all()
    )
    return {
        **row,
        "id": str(row["id"]),
        "kind": "HUMAN",
        "system": "MFG",
        "mfg_roles": roles,
        "must_change_password": False,
        "role": next((v for k, v in ROLE_MAP.items() if k in roles), "VIEWER"),
    }


def current_user(request: Request):
    sid = digest(request.cookies.get("rp1_session", ""))
    with request.app.state.engine.connect() as db:
        row = (
            db.execute(
                text(
                    "SELECT user_id,csrf_hash,expires_at,workstation FROM mfg_sessions WHERE id_hash=:sid AND revoked_at IS NULL AND expires_at>now()"
                ),
                {"sid": sid},
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            raise AppError("login_required", "请先登录", 401)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            csrf = request.headers.get("X-CSRF-Token", "")
            if not secrets.compare_digest(
                digest(csrf), row["csrf_hash"]
            ) or not secrets.compare_digest(
                digest(request.cookies.get("rp1_csrf", "")), row["csrf_hash"]
            ):
                raise AppError("csrf_invalid", "会话校验失败", 403)
        request.state.session_expires = row["expires_at"]
        request.state.workstation = row["workstation"]
        return identity(db, row["user_id"])


def require_roles(*roles):
    def check(user=Depends(current_user)):
        if not set(user["mfg_roles"]).intersection(roles):
            raise AppError("forbidden", "当前账号缺少权限", 403)
        return user

    return check
