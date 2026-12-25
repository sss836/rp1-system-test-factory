import csv
import io
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from app.api.routes.access import Operator, Planner, Reader
from app.core.audit import audit
from app.core.errors import AppError, ok
from app.services import production as svc
from app.services.business_db import (
    digest,
    enqueue,
    idempotent,
    json_value,
    lock,
    many,
    need,
    one,
    query,
)
from fastapi import APIRouter, File, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field, field_validator

router = APIRouter()


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkOrder(Strict):
    order_no: str = Field(min_length=1, max_length=100, pattern=r"^\S(?:.*\S)?$")
    model: Literal["24轴", "28轴"]
    planned_qty: int = Field(gt=0, le=10000000)
    planned_date: date | None = None
    note: str = Field(default="", max_length=2000)


class OrderUpdate(Strict):
    note: str | None = Field(default=None, max_length=2000)
    planned_date: date | None = None
    status: Literal["OPEN", "CLOSED"] | None = None


class ExceptionEntry(Strict):
    sn: str
    reason: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    approved_by_name: str = Field(min_length=1, max_length=100, pattern=r"\S")
    source_id: str | None = Field(default=None, max_length=100)

    @field_validator("sn")
    @classmethod
    def valid_sn(cls, value):
        return svc.normalize_sn(value)


@router.get("/work-orders")
def orders(request: Request, user: Reader):
    with request.app.state.engine.connect() as conn:
        return ok(
            {"items": many(conn, "SELECT * FROM mfg_work_orders ORDER BY created_at DESC,id")}
        )


@router.post("/work-orders", status_code=201)
def create_order(p: WorkOrder, request: Request, user: Planner):
    with request.app.state.engine.begin() as conn:

        def add():
            row = one(
                conn,
                """INSERT INTO mfg_work_orders(id,order_no,model,planned_qty,planned_date,note,created_by)
                VALUES(:id,:order_no,:model,:planned_qty,:planned_date,:note,:user) ON CONFLICT(order_no) DO NOTHING RETURNING *""",
                id=uuid4(),
                user=user["id"],
                **p.model_dump(),
            )
            if not row:
                raise AppError("work_order_conflict", "工单号已存在", 409)
            audit(conn, "work_order.create", str(row["id"]), actor=user["id"])
            return row

        return ok(
            idempotent(
                conn,
                user["id"],
                request.headers.get("Idempotency-Key"),
                ["work_order", p.model_dump()],
                add,
            )
        )


@router.get("/work-orders/{uid}")
def order_detail(uid: UUID, request: Request, user: Reader):
    with request.app.state.engine.connect() as conn:
        order = need(one(conn, "SELECT * FROM mfg_work_orders WHERE id=:id", id=uid))
        order["plan_sns"] = many(
            conn,
            "SELECT sn,model,imported_at FROM mfg_plan_sns WHERE work_order_id=:id ORDER BY sn",
            id=uid,
        )
        order["progress"] = one(
            conn,
            """SELECT count(*) AS planned,count(u.sn) AS tested,
            count(*) FILTER(WHERE u.summary_state='ALL_PASS') AS reviewed,
            count(*) FILTER(WHERE u.release_state='RELEASED') AS released
            FROM mfg_plan_sns p LEFT JOIN mfg_units u ON p.sn=u.sn WHERE p.work_order_id=:id""",
            id=uid,
        )
        return ok(order)


@router.patch("/work-orders/{uid}")
def patch_order(uid: UUID, p: OrderUpdate, request: Request, user: Planner):
    values = p.model_dump(exclude_unset=True)
    if any(values[k] is None for k in ("status", "note") if k in values):
        raise AppError("invalid_update", "备注或状态无效", 422)
    with request.app.state.engine.begin() as conn:

        def change():
            old = need(one(conn, "SELECT * FROM mfg_work_orders WHERE id=:id FOR UPDATE", id=uid))
            merged = old | values
            row = one(
                conn,
                """UPDATE mfg_work_orders SET note=:note,planned_date=:planned_date,status=:status,
                closed_at=CASE WHEN :status='CLOSED' THEN coalesce(closed_at,now()) END WHERE id=:id RETURNING *""",
                **merged,
            )
            audit(
                conn,
                "work_order.update",
                str(uid),
                actor=user["id"],
                detail=p.model_dump(mode="json", exclude_unset=True),
            )
            return row

        return ok(
            idempotent(
                conn,
                user["id"],
                request.headers.get("Idempotency-Key"),
                ["order.patch", uid, values],
                change,
            )
        )


@router.post("/work-orders/{uid}/sn-import")
def sn_import(uid: UUID, request: Request, user: Planner, file: Annotated[UploadFile, File()]):
    raw = file.file.read(5 * 1024**2 + 1)
    if len(raw) > 5 * 1024**2:
        raise AppError("payload_too_large", "文件上限5MiB", 413)
    rows = svc.parse_plan_file(file.filename or "", raw)
    with request.app.state.engine.begin() as conn:

        def create():
            order = need(one(conn, "SELECT * FROM mfg_work_orders WHERE id=:id", id=uid))
            if order["status"] != "OPEN":
                raise AppError("work_order_closed", "工单已关闭", 409)
            candidates = [r[1].strip() for r in rows if isinstance(r[1], str)]
            existing = set(
                query(
                    conn, "SELECT sn FROM mfg_plan_sns WHERE sn=ANY(:sns)", sns=candidates
                ).scalars()
            )
            preview = svc.preview_rows(rows, order["model"], existing)
            rejected = [r for r in preview if not r["accepted"]]
            return one(
                conn,
                """INSERT INTO mfg_sn_import_batches(id,work_order_id,filename,file_sha256,total,accepted,rejected,preview,created_by)
                VALUES(:id,:wo,:name,:sha,:total,:accepted,CAST(:rejected AS jsonb),CAST(:preview AS jsonb),:user) RETURNING *""",
                id=uuid4(),
                wo=uid,
                name=(file.filename or "")[:200],
                sha=digest(raw),
                total=len(rows),
                accepted=len(rows) - len(rejected),
                rejected=json_value(rejected),
                preview=json_value(preview),
                user=user["id"],
            )

        return ok(
            idempotent(
                conn,
                user["id"],
                request.headers.get("Idempotency-Key"),
                ["import", uid, digest(raw)],
                create,
            )
        )


@router.post("/sn-import-batches/{uid}/{operation}")
def apply_batch(
    uid: UUID, operation: Literal["confirm", "discard"], request: Request, user: Planner
):
    with request.app.state.engine.begin() as conn:

        def apply():
            b = need(
                one(conn, "SELECT * FROM mfg_sn_import_batches WHERE id=:id FOR UPDATE", id=uid)
            )
            if b["state"] != "PREVIEW":
                raise AppError("batch_closed", "此批次已处理", 409)
            if operation == "confirm":
                order = need(
                    one(
                        conn,
                        "SELECT status FROM mfg_work_orders WHERE id=:id FOR SHARE",
                        id=b["work_order_id"],
                    )
                )
                if order["status"] != "OPEN":
                    raise AppError("work_order_closed", "工单已关闭", 409)
                for r in sorted((r for r in b["preview"] if r["accepted"]), key=lambda r: r["sn"]):
                    lock(conn, "sn:" + r["sn"])
                    inserted = one(
                        conn,
                        """INSERT INTO mfg_plan_sns(sn,work_order_id,model,import_batch,imported_by)
                        VALUES(:sn,:wo,:model,:id,:user) ON CONFLICT(sn) DO NOTHING RETURNING sn""",
                        sn=r["sn"],
                        wo=b["work_order_id"],
                        model=r["model"],
                        id=uid,
                        user=user["id"],
                    )
                    if not inserted:
                        raise AppError("import_conflict", "预览后计划已变化，请重新预览", 409)
                    query(
                        conn,
                        "UPDATE mfg_units SET work_order_id=:wo WHERE sn=:sn",
                        wo=b["work_order_id"],
                        sn=r["sn"],
                    )
                    enqueue(conn, "unit.recompute", f"plan:{uid}:{r['sn']}", {"sn": r["sn"]})
            state = "CONFIRMED" if operation == "confirm" else "DISCARDED"
            audit(conn, "sn_import." + operation, str(uid), actor=user["id"])
            return one(
                conn,
                """UPDATE mfg_sn_import_batches SET state=:state,confirmed_at=CASE WHEN :state='CONFIRMED'
                THEN now() END WHERE id=:id RETURNING id,state,accepted,total""",
                state=state,
                id=uid,
            )

        return ok(
            idempotent(
                conn, user["id"], request.headers.get("Idempotency-Key"), [operation, uid], apply
            )
        )


@router.get("/factory/sn-plan")
def plan(sn: str, request: Request, user: Reader):
    try:
        sn = svc.normalize_sn(sn)
    except ValueError as exc:
        raise AppError("invalid_sn", "SN 无效", 422) from exc
    with request.app.state.engine.connect() as conn:
        row = one(
            conn,
            """SELECT s.model,o.id,o.order_no,u.release_state FROM mfg_plan_sns s JOIN mfg_work_orders o ON o.id=s.work_order_id
            LEFT JOIN mfg_units u ON u.sn=s.sn WHERE s.sn=:sn""",
            sn=sn,
        )
    value = {"sn": sn, "in_plan": bool(row)}
    if row:
        labels = {
            "RELEASE_PENDING": "待放行",
            "RELEASED": "已放行",
            "NEEDS_RERELEASE": "需重新放行",
        }
        value.update(
            model=row["model"],
            work_order={"id": row["id"], "order_no": row["order_no"]},
            release_state=labels.get(row["release_state"], "未放行"),
        )
    return ok(value)


@router.post("/factory/sn-plan/exceptions")
def exception_entry(p: ExceptionEntry, request: Request, user: Operator):
    with request.app.state.engine.begin() as conn:

        def record():
            row = one(
                conn,
                """INSERT INTO mfg_sn_exceptions(sn,reason,approved_by_name,reported_by,source_id)
                VALUES(:sn,:reason,:approved_by_name,:user,:source_id) RETURNING id,sn,created_at""",
                user=user["id"],
                **p.model_dump(),
            )
            audit(conn, "sn.exception", p.sn, actor=user["id"], detail={"exception_id": row["id"]})
            return row

        return ok(
            idempotent(
                conn,
                user["id"],
                request.headers.get("Idempotency-Key"),
                ["exception", p.model_dump()],
                record,
            )
        )


def matching(conn, filters, cursor=None, limit=None):
    where = []
    args = {}
    for name, expr in {
        "work_order": "(o.order_no=:work_order OR CAST(o.id AS text)=:work_order)",
        "model": "u.model=:model",
        "robot_id": "EXISTS(SELECT FROM mfg_result_archives a WHERE a.serial_number=u.sn AND a.robot_id=:robot_id)",
        "summary_state": "u.summary_state=:summary_state",
        "release_state": "u.release_state=:release_state",
        "q": "(u.sn ILIKE '%'||:q||'%' OR u.robot_id ILIKE '%'||:q||'%')",
        "source_id": "EXISTS(SELECT FROM mfg_result_archives a WHERE a.serial_number=u.sn AND a.source_id=:source_id)",
        "from": "u.last_tested_at>=CAST(:from AS timestamptz)",
        "to": "u.last_tested_at<=CAST(:to AS timestamptz)",
    }.items():
        if filters.get(name):
            where.append(expr)
            args[name] = filters[name]
    if cursor:
        where.append("u.sn>:cursor")
        args["cursor"] = cursor
    sql = "SELECT u.*,o.order_no,EXISTS(SELECT FROM mfg_result_archives a WHERE a.serial_number=u.sn AND a.source_kind='simulated') AS simulated FROM mfg_units u LEFT JOIN mfg_work_orders o ON o.id=u.work_order_id"
    sql += (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY u.sn"
    if limit:
        sql += " LIMIT :limit"
        args["limit"] = limit
    return many(conn, sql, **args)


@router.get("/units")
def units(
    request: Request,
    user: Reader,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    with request.app.state.engine.connect() as conn:
        items = matching(conn, request.query_params, cursor, limit + 1)
        return ok(
            {
                "items": items[:limit],
                "next_cursor": items[limit - 1]["sn"] if len(items) > limit else None,
            }
        )


@router.get("/units/export.csv")
def export(request: Request, user: Reader):
    with request.app.state.engine.begin() as conn:
        items = matching(conn, request.query_params)
        audit(conn, "units.export", "units", actor=user["id"], detail={"rows": len(items)})
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["样品编号", "机型", "工单", "测试状态", "放行状态"])
    for row in items:
        cells = [
            str(row[k] or "") for k in ("sn", "model", "order_no", "summary_state", "release_state")
        ]
        writer.writerow(
            [
                "'" + v
                if v.lstrip().startswith(("=", "+", "-", "@")) or v.startswith(("\t", "\n", "\r"))
                else v
                for v in cells
            ]
        )
    return Response(
        out.getvalue().encode("utf-8-sig"),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=units.csv"},
    )


@router.get("/units/{sn}")
def unit(sn: str, request: Request, user: Reader):
    with request.app.state.engine.connect() as conn:
        row = need(
            one(
                conn,
                "SELECT u.*,o.order_no,EXISTS(SELECT FROM mfg_result_archives a WHERE a.serial_number=u.sn AND a.source_kind='simulated') AS simulated FROM mfg_units u LEFT JOIN mfg_work_orders o ON o.id=u.work_order_id WHERE sn=:sn",
                sn=sn,
            )
        )
        row["projects"] = [
            {"case_code": item["case_code"]} | row["latest"][item["case_code"]]
            for item in svc.CATALOG_ROWS
        ]
        row["archives"] = many(
            conn,
            """WITH reviews AS (
                SELECT DISTINCT ON (t.archive_id) t.archive_id,t.id,t.state,t.created_at,
                    d.status,d.approvers,d.comments,d.decided_at,d.applied,d.apply_note,
                    NULL::text AS approval_url
                FROM mfg_approval_tasks t LEFT JOIN mfg_approval_decisions d ON d.task_id=t.id
                WHERE t.sn=:sn AND t.kind='review'
                ORDER BY t.archive_id,t.created_at DESC,t.id DESC,d.id DESC
            )
            SELECT a.id,a.status,a.source_id,a.robot_id,a.source_kind,a.model,a.revision,a.submission_mode,
                a.submitted_at,a.submitted_by,u.name AS submitter_name,a.trace_sha256,
                CASE WHEN r.id IS NOT NULL THEN to_jsonb(r)-'archive_id' END AS review
            FROM mfg_result_archives a JOIN mfg_users u ON u.id=a.submitted_by
            LEFT JOIN reviews r ON r.archive_id=a.id
            WHERE a.serial_number=:sn ORDER BY a.submitted_at DESC,a.id DESC""",
            sn=sn,
        )
        from app.services.results import link_reports
        link_reports(conn,row["archives"])
        row["evidence"] = many(
            conn,
            """SELECT e.id,e.state,e.archive_id FROM mfg_evidence e JOIN mfg_result_archives a ON a.id=e.archive_id
            WHERE a.serial_number=:sn ORDER BY e.created_at DESC""",
            sn=sn,
        )
        row["defects"] = many(
            conn,
            """SELECT d.*,a.source_kind FROM mfg_defects d
            LEFT JOIN mfg_result_archives a ON a.id=d.archive_id
            WHERE d.sn=:sn ORDER BY d.created_at DESC""",
            sn=sn,
        )
        row["releases"] = many(
            conn, "SELECT * FROM mfg_releases WHERE sn=:sn ORDER BY decided_at DESC", sn=sn
        )
        from app.services.inspection import snapshots

        row["inspections"] = snapshots(conn, sn)
        row["review"] = row["archives"][0]["review"] if row["archives"] else None
        return ok(row)


@router.get("/dashboard")
def dashboard(
    request: Request,
    user: Reader,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    work_order: str | None = None,
):
    from app.services.dashboard import statistics

    with request.app.state.engine.connect() as conn:
        return ok(statistics(conn, start, end, work_order))
