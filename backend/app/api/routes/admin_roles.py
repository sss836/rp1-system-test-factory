from uuid import UUID

from app.core.audit import audit
from app.core.auth import ROLE_MAP, require_roles
from app.core.errors import AppError, ok
from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import text

admin = Depends(require_roles("MFG_ADMIN"))
router = APIRouter(prefix="/api/v1/admin")


class Change(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class Roles(Change):
    roles: set[str] = Field(max_length=5)


class Active(Change):
    active: bool


@router.get("/users")
def users(request: Request, q: str = Query("", max_length=100), user=admin):
    with request.app.state.engine.connect() as db:
        records = (
            db.execute(
                text("""SELECT u.id,u.name,u.active,u.feishu_user_id,c.username,
            COALESCE(array_agg(r.role ORDER BY r.role) FILTER (WHERE r.role IS NOT NULL),'{}') AS mfg_roles
            FROM mfg_users u LEFT JOIN mfg_user_roles r ON u.id=r.user_id
            LEFT JOIN mfg_password_credentials c ON c.user_id=u.id
            WHERE u.name ILIKE :q OR u.feishu_user_id ILIKE :q OR c.username ILIKE :q GROUP BY u.id,c.username ORDER BY u.name LIMIT 500"""),
                {"q": "%" + q + "%"},
            )
            .mappings()
            .all()
        )
    return ok({"items": records})


def lock_target(db, uid, actor):
    # Serialize administrator changes, then recheck authorization inside the write transaction.
    db.execute(text("LOCK TABLE mfg_user_roles IN SHARE ROW EXCLUSIVE MODE"))
    if not db.execute(
        text(
            "SELECT 1 FROM mfg_users u JOIN mfg_user_roles r ON u.id=r.user_id WHERE u.active AND u.id=:id AND r.role='MFG_ADMIN'"
        ),
        {"id": actor},
    ).scalar():
        raise AppError("forbidden", "授权已变更", 403)
    row = db.execute(
        text("SELECT active FROM mfg_users WHERE id=:id FOR UPDATE"), {"id": uid}
    ).first()
    if not row:
        raise AppError("user_not_found", "找不到用户", 404)
    return row.active


def prevent_last_admin(db, uid, actor):
    if str(uid) == actor:
        raise AppError("admin_required", "不能取消自己的管理员资格", 409)
    if not db.execute(
        text("""SELECT 1 FROM mfg_users u JOIN mfg_user_roles r ON r.user_id=u.id
                     WHERE u.active AND u.id!=:id AND r.role='MFG_ADMIN' LIMIT 1"""),
        {"id": uid},
    ).scalar():
        raise AppError("admin_required", "必须保留一名有效管理员", 409)


@router.put("/users/{uid}/roles")
def roles(uid: UUID, body: Roles, request: Request, user=admin):
    if not body.roles <= set(ROLE_MAP) or not body.reason.strip():
        raise AppError("invalid_roles", "角色或原因无效", 422)
    with request.app.state.engine.begin() as db:
        lock_target(db, uid, user["id"])
        before = set(
            db.execute(
                text("SELECT role FROM mfg_user_roles WHERE user_id=:id"), {"id": uid}
            ).scalars()
        )
        if "MFG_ADMIN" in before - body.roles:
            prevent_last_admin(db, uid, user["id"])
        for role in before - body.roles:
            db.execute(
                text("DELETE FROM mfg_user_roles WHERE user_id=:id AND role=:r"),
                {"id": uid, "r": role},
            )
        for role in body.roles - before:
            db.execute(
                text(
                    "INSERT INTO mfg_user_roles(user_id,role,granted_by,source) VALUES(:id,:r,:actor,'manual')"
                ),
                {"id": uid, "r": role, "actor": user["id"]},
            )
        audit(
            db,
            "roles.replace",
            str(uid),
            actor=user["id"],
            detail={"before": sorted(before), "after": sorted(body.roles), "reason": body.reason},
            request_id=request.state.request_id,
        )
    return ok({"roles": sorted(body.roles)})


@router.put("/users/{uid}/active")
def active(uid: UUID, body: Active, request: Request, user=admin):
    if not body.reason.strip():
        raise AppError("reason_required", "请填写原因", 422)
    with request.app.state.engine.begin() as db:
        before = lock_target(db, uid, user["id"])
        if not body.active:
            prevent_last_admin(db, uid, user["id"])
            db.execute(
                text(
                    "UPDATE mfg_sessions SET revoked_at=now() WHERE user_id=:id AND revoked_at IS NULL"
                ),
                {"id": uid},
            )
        db.execute(
            text("UPDATE mfg_users SET active=:active WHERE id=:id"),
            {"active": body.active, "id": uid},
        )
        audit(
            db,
            "user.active",
            str(uid),
            actor=user["id"],
            detail={"before": before, "after": body.active, "reason": body.reason},
            request_id=request.state.request_id,
        )
    return ok({"active": body.active})
