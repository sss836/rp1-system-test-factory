from datetime import datetime
from typing import Annotated
from uuid import UUID

from app.core.audit import audit
from app.core.auth import require_roles
from app.core.errors import AppError, ok
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import text

router = APIRouter(prefix="/api/v1/admin")
admin = Depends(require_roles("MFG_ADMIN"))


@router.get("/audit")
def audit_log(
    request: Request,
    user=admin,
    action: str = "",
    actor: UUID | None = None,
    target: str = "",
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    cursor: int | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    clauses = []
    values = {"limit": limit + 1}
    for key, clause, value in (
        ("action", "action=:action", action),
        ("actor", "actor_user_id=:actor", actor),
        ("target", "target=:target", target),
        ("start", "at>=:start", start),
        ("end", "at<=:end", end),
        ("cursor", "id<:cursor", cursor),
    ):
        if value is not None and value != "":
            clauses.append(clause)
            values[key] = value
    where = " AND ".join(clauses) or "true"
    with request.app.state.engine.connect() as db:
        rows = (
            db.execute(
                text(
                    "SELECT id,at,actor_user_id,action,target,detail,request_id FROM mfg_audit WHERE "
                    + where
                    + " ORDER BY id DESC LIMIT :limit"
                ),
                values,
            )
            .mappings()
            .all()
        )
    return ok(
        {"items": rows[:limit], "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None}
    )


@router.post("/outbox/{task_id}/retry")
def retry_failed(task_id: int, request: Request, user=admin):
    with request.app.state.engine.begin() as db:
        entry = (
            db.execute(
                text("SELECT id,kind,failed_at,done_at FROM mfg_outbox WHERE id=:id FOR UPDATE"),
                {"id": task_id},
            )
            .mappings()
            .first()
        )
        if not entry or not entry["failed_at"] or entry["done_at"]:
            raise AppError("not_failed", "此任务未处于失败状态，请刷新", 409)
        if entry["kind"].startswith("approval."):
            raise AppError("approval_recreate_required", "请从对应审批任务重新发起", 409)
        if entry["kind"] != "unit.recompute":
            raise AppError("delivery_unconfirmed", "远端消息送达状态待核对，请先检查飞书群", 409)
        db.execute(
            text(
                "UPDATE mfg_outbox SET attempts=0,failed_at=NULL,next_at=now(),last_error=NULL WHERE id=:id"
            ),
            {"id": task_id},
        )
        audit(
            db, "outbox.retry", str(task_id), actor=user["id"], request_id=request.state.request_id
        )
    return ok({"id": task_id, "state": "pending"})
