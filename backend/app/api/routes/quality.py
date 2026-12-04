from typing import Literal
from uuid import UUID, uuid4

from app.api.routes.access import Admin, Quality, Reader
from app.core.audit import audit
from app.core.errors import AppError, ok
from app.services.approvals import basis, history
from app.services.business_db import enqueue, idempotent, lock, many, need, one, query
from app.services.production import blocked_in_production
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter()


class DefectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sn: str = Field(min_length=1, max_length=96)
    phenomenon: str = Field(min_length=1, max_length=2000)
    archive_id: UUID | None = None
    owner_dept: str | None = Field(default=None, max_length=200)


class Update(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phenomenon: str | None = Field(default=None, min_length=1, max_length=2000)
    cause: str | None = Field(default=None, max_length=2000)
    disposition: Literal["REWORK", "RETEST", "SCRAP", "CONCESSION"] | None = None
    owner_dept: str | None = Field(default=None, max_length=200)
    state: Literal["DRAFT", "OPEN", "CLOSED"] | None = None


@router.get("/defects")
def defects(
    request: Request,
    user: Reader,
    sn: str | None = None,
    state: str | None = None,
    owner_dept: str | None = None,
):
    parts = []
    args = {}
    for field, val in (("sn", sn), ("state", state), ("owner_dept", owner_dept)):
        if val:
            parts.append("d." + field + "=:" + field)
            args[field] = val
    with request.app.state.engine.connect() as conn:
        return ok(
            {
                "items": many(
                    conn,
                    "SELECT d.*,a.source_kind FROM mfg_defects d LEFT JOIN mfg_result_archives a ON a.id=d.archive_id"
                    + (" WHERE " + " AND ".join(parts) if parts else "")
                    + " ORDER BY d.created_at DESC",
                    **args,
                )
            }
        )


@router.get("/defects/{uid}")
def detail(uid: UUID, request: Request, user: Reader):
    with request.app.state.engine.connect() as conn:
        row = need(
            one(
                conn,
                """SELECT d.*,a.source_kind FROM mfg_defects d
                LEFT JOIN mfg_result_archives a ON a.id=d.archive_id WHERE d.id=:id""",
                id=uid,
            )
        )
        row["history"] = many(
            conn,
            "SELECT at,actor,change FROM mfg_defect_history WHERE defect_id=:id ORDER BY id",
            id=uid,
        )
        return ok(row)


@router.post("/defects")
def add(p: DefectInput, request: Request, user: Quality):
    with request.app.state.engine.begin() as conn:

        def create():
            lock(conn, "sn:" + p.sn)
            if p.archive_id and not one(
                conn,
                "SELECT id FROM mfg_result_archives WHERE id=:id AND serial_number=:sn",
                id=p.archive_id,
                sn=p.sn,
            ):
                raise AppError("archive_sn_mismatch", "归档与 SN 不一致", 422)
            uid = uuid4()
            row = one(
                conn,
                """INSERT INTO mfg_defects(id,sn,archive_id,source,phenomenon,owner_dept,created_by)
                VALUES(:id,:sn,:archive_id,'manual',:phenomenon,:owner_dept,:user) RETURNING *""",
                id=uid,
                user=user["id"],
                **p.model_dump(),
            )
            history(conn, uid, user["id"], p.model_dump(mode="json"))
            audit(conn, "defect.create", str(uid), actor=user["id"])
            return row

        return ok(
            idempotent(
                conn,
                user["id"],
                request.headers.get("Idempotency-Key"),
                ["defect", p.model_dump()],
                create,
            )
        )


@router.patch("/defects/{uid}")
def change(uid: UUID, p: Update, request: Request, user: Quality):
    with request.app.state.engine.begin() as conn:

        def save():
            sn = need(one(conn, "SELECT sn FROM mfg_defects WHERE id=:id", id=uid))["sn"]
            lock(conn, "sn:" + sn)
            old = need(one(conn, "SELECT * FROM mfg_defects WHERE id=:id FOR UPDATE", id=uid))
            values = old | p.model_dump(exclude_unset=True)
            if (
                not values["phenomenon"]
                or old["state"] == "CLOSED"
                or values["state"]
                not in {"DRAFT": {"DRAFT", "OPEN"}, "OPEN": {"OPEN", "CLOSED"}}[old["state"]]
                or (values["state"] == "CLOSED" and not values["disposition"])
            ):
                raise AppError("invalid_defect_transition", "此状态流转或处置无效", 409)
            row = one(
                conn,
                """UPDATE mfg_defects SET phenomenon=:phenomenon,cause=:cause,disposition=:disposition,owner_dept=:owner_dept,
                state=:state,closed_by=CASE WHEN :state='CLOSED' THEN CAST(:actor AS uuid) END,closed_at=CASE WHEN :state='CLOSED' THEN now() END
                WHERE id=:id RETURNING *""",
                actor=user["id"],
                **values,
            )
            history(
                conn,
                uid,
                user["id"],
                {
                    "before": {k: old[k] for k in p.model_fields_set},
                    "after": p.model_dump(exclude_unset=True),
                },
            )
            audit(conn, "defect.change", str(uid), actor=user["id"])
            if values["state"] == "CLOSED":
                enqueue(conn, "unit.recompute", "defect-closed:" + str(uid), {"sn": sn})
            return row

        return ok(
            idempotent(
                conn,
                user["id"],
                request.headers.get("Idempotency-Key"),
                ["defect.patch", uid, p.model_dump(exclude_unset=True)],
                save,
            )
        )


@router.post("/admin/approval-tasks/{uid}/recreate")
def recreate(uid: UUID, request: Request, user: Admin):
    with request.app.state.engine.begin() as conn:

        def again():
            t = need(one(conn, "SELECT * FROM mfg_approval_tasks WHERE id=:id", id=uid))
            lock(conn, "sn:" + t["sn"])
            t = need(one(conn, "SELECT * FROM mfg_approval_tasks WHERE id=:id FOR UPDATE", id=uid))
            if t["state"] not in {"CANCELED", "FAILED"} or one(
                conn,
                """SELECT id FROM mfg_approval_tasks WHERE sn=:sn AND kind=:kind AND state IN ('PENDING','PENDING_CREATE')
                AND (kind='release' OR archive_id=:archive_id)""",
                **t,
            ):
                raise AppError("invalid_task_state", "审批任务不能重新发起", 409)
            if t["kind"] == "review":
                a = one(
                    conn,
                    "SELECT status,revision,source_kind FROM mfg_result_archives WHERE id=:id",
                    id=t["archive_id"],
                )
                if blocked_in_production(a["source_kind"]):
                    raise AppError("simulated_in_production", "模拟归档无法发起生产审批", 409)
                if a["status"] != "PENDING" or a["revision"] != t["archive_revision"]:
                    raise AppError("stale_task", "归档已发生变化", 409)
            elif not t["release_basis"] or basis(conn, t["sn"]) != t["release_basis"]:
                raise AppError("stale_task", "放行依据已发生变化", 409)
            new = uuid4()
            query(
                conn,
                """INSERT INTO mfg_approval_tasks(id,kind,sn,archive_id,archive_revision,release_basis,initiator_user_id,state)
                SELECT :new,kind,sn,archive_id,archive_revision,release_basis,initiator_user_id,'PENDING_CREATE' FROM mfg_approval_tasks WHERE id=:id""",
                new=new,
                id=uid,
            )
            if t["kind"] == "release":
                query(
                    conn,
                    "UPDATE mfg_units SET release_state='RELEASE_PENDING' WHERE sn=:sn",
                    sn=t["sn"],
                )
            enqueue(conn, "approval.instance.create", "instance:" + str(new), {"task_id": new})
            audit(
                conn, "approval.recreate", str(new), actor=user["id"], detail={"previous": str(uid)}
            )
            return {"id": new, "state": "PENDING_CREATE"}

        return ok(
            idempotent(
                conn, user["id"], request.headers.get("Idempotency-Key"), ["recreate", uid], again
            )
        )


@router.get("/admin/integration/status")
def integration(request: Request, user: Admin):
    with request.app.state.engine.connect() as conn:
        row = one(
            conn,
            """SELECT (SELECT at FROM mfg_integration_state WHERE name='connector') AS connector_heartbeat,
            (SELECT count(*) FROM mfg_feishu_inbox WHERE processed_at IS NULL) AS inbox_pending,
            count(*) FILTER(WHERE done_at IS NULL AND failed_at IS NULL) AS outbox_pending,
            count(*) FILTER(WHERE failed_at IS NOT NULL) AS outbox_failed FROM mfg_outbox""",
        )
        row["recent_errors"] = many(
            conn,
            "SELECT id,kind,last_error,attempts,failed_at FROM mfg_outbox WHERE last_error IS NOT NULL ORDER BY id DESC LIMIT 10",
        )
        row["definitions"] = many(
            conn,
            "SELECT name,at,detail FROM mfg_integration_state WHERE name IN ('definition.review','definition.release') ORDER BY name",
        )
        row["approval_tasks"] = many(
            conn,
            "SELECT id,kind,sn,archive_id,state,last_error,updated_at FROM mfg_approval_tasks WHERE state IN ('CANCELED','FAILED','PENDING_CREATE') ORDER BY updated_at DESC LIMIT 50",
        )
        return ok(row)
