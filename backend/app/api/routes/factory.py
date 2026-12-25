from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from app.api.routes.access import Key, Operator, Reader, bounded_body
from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError, ok
from app.core.record_limits import BASE_CSV_BYTES
from app.schemas.factory import FactoryRobotHeartbeat, FactoryRobotUpload
from app.services import results, software
from app.services.archive_files import publish
from app.services.business_db import digest, idempotent, json_value, many, one, query
from app.services.presence_window import (
    MAX_INTERVAL,
    MIN_INTERVAL,
    ONLINE_SQL,
    timeout_for,
)
from app.services.result_csv import MAX_CSV_BYTES
from app.services.trace import MAX_TRACE_BYTES, validate_trace
from app.services.upload_origin import UploadOrigin
from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field, StrictBool, StrictInt
from starlette.concurrency import run_in_threadpool

router = APIRouter()
ARCHIVES = "/factory/robot-result-archives"


def production_source(kind):
    if kind == "simulated" and not settings().accept_simulated:
        raise AppError("simulated_not_accepted", "正式环境拒绝模拟来源", 422)


def session_workstation(request, claimed):
    """Return the workstation to record: the session's when it has one (T4).

    Sessions without a workstation (browsers, clients that log in without one) keep using
    the request body.
    """
    bound = getattr(request.state, "workstation", None)
    if bound and claimed and claimed != bound:
        raise AppError("workstation_mismatch", "提交的工位编号与登录工位不一致", 409)
    return bound or claimed


def bind_installation(conn, source, installation, user):
    """Bind the workstation number to the first installation reporting it."""
    results.station(conn, source, user["id"])
    row = one(
        conn,
        "SELECT installation_id FROM mfg_stations WHERE source_id=:source FOR UPDATE",
        source=source,
    )
    if row["installation_id"] is None:
        query(
            conn,
            "UPDATE mfg_stations SET installation_id=:inst WHERE source_id=:source",
            inst=installation,
            source=source,
        )
        return True
    return row["installation_id"] == installation


@router.post(ARCHIVES + "/partial", status_code=201)
@router.post(ARCHIVES, status_code=201)
async def upload(
    request: Request,
    p: Annotated[FactoryRobotUpload, Query()],
    user: Operator,
    key: Key,
):
    if request.headers.get("content-type", "").partition(";")[0].lower() not in {
        "text/csv",
        "application/octet-stream",
    }:
        raise AppError("invalid_content_type", "需要 CSV 原件", 415)
    production_source(p.source_kind)
    origin = UploadOrigin(request, p.source_id)
    # Keep the client source on the receipt so existing desktops can verify it.
    # Use the authenticated login or installation only when the PC did not send a number.
    if not p.source_id:
        source = origin.session or origin.installation
        if not source:
            raise AppError(
                "computer_source_required",
                "缺少上传电脑来源，请提供登录来源或安装标识",
                422,
            )
        p = p.model_copy(update={"source_id": source})
    partial = request.url.path.endswith("/partial")
    # A small declaration must not enable the larger motor transport budget.
    raw = await bounded_body(request, min(MAX_CSV_BYTES, max(BASE_CSV_BYTES, p.size_bytes)))
    version = request.headers.get("X-RP1-Client-Version")

    def save():
        with request.app.state.engine.begin() as conn:
            software.check_minimum(conn, version)

            def receive():
                if len(raw) != p.size_bytes or digest(raw) != p.sha256:
                    raise AppError("factory_result_checksum_mismatch", "原件长度或哈希不符", 422)
                return results.accept_result(
                    conn, p, raw, user["id"], version, partial=partial, origin=origin
                )

            return ok(
                idempotent(
                    conn,
                    user["id"],
                    key,
                    [
                        "partial" if partial else "upload",
                        p.model_dump(),
                        digest(raw),
                        version,
                    ],
                    receive,
                )
            )

    return await run_in_threadpool(save)


@router.post(ARCHIVES + "/{uid}/trace")
async def trace(uid: UUID, request: Request, user: Operator, key: Key):
    raw = await bounded_body(request, MAX_TRACE_BYTES)
    sha = digest(raw)

    def save():
        with request.app.state.engine.begin() as conn:

            def attach():
                a = results.archive(conn, uid, for_update=True)
                results.can_attach(a, user)
                if a["trace_sha256"] and a["trace_sha256"] != sha:
                    raise AppError("trace_conflict", "已有不同的追溯清单", 409)
                if not a["trace_sha256"]:
                    validate_trace(raw, results.original(conn, a), a)
                    path = a["storage_path"] + ".trace.json"
                    publish(path, raw)
                    query(
                        conn,
                        "UPDATE mfg_result_archives SET trace_path=:path,trace_sha256=:sha WHERE id=:id",
                        id=uid,
                        path=path,
                        sha=sha,
                    )
                    audit(conn, "archive.trace", str(uid), actor=user["id"])
                return {"id": str(uid), "trace_sha256": sha, "formal_statistics_eligible": False}

            return ok(idempotent(conn, user["id"], key, ["trace", uid, sha], attach))

    return await run_in_threadpool(save)


@router.get(ARCHIVES)
def archives(
    request: Request,
    user: Reader,
    serial_number: str | None = None,
    robot_id: str | None = None,
    source_id: str | None = None,
    status: str | None = None,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    cursor: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    clauses = []
    params = {"limit": limit + 1}
    for column, op, value in (
        ("serial_number", "=", serial_number),
        ("robot_id", "=", robot_id),
        ("source_id", "=", source_id),
        ("status", "=", status),
        ("submitted_at", ">=", start),
        ("submitted_at", "<=", end),
    ):
        if value is not None:
            key = f"v{len(clauses)}"
            clauses.append(f"{column}{op}:{key}")
            params[key] = value
    if cursor:
        clauses.append(
            "(submitted_at,id)<(SELECT submitted_at,id FROM mfg_result_archives WHERE id=:cursor)"
        )
        params["cursor"] = cursor
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with request.app.state.engine.connect() as conn:
        items = many(
            conn,
            f"SELECT {results.PUBLIC} FROM mfg_result_archives"
            + where
            + " ORDER BY submitted_at DESC,id DESC LIMIT :limit",
            **params,
        )
        results.link_reports(conn, items[:limit])
    return ok(
        {
            "items": items[:limit],
            "next_cursor": items[limit - 1]["id"] if len(items) > limit else None,
        }
    )


@router.get(ARCHIVES + "/{uid}")
def detail(uid: UUID, request: Request, user: Reader, cells_only: bool = False):
    with request.app.state.engine.connect() as conn:
        data = results.detail(conn, uid)
    if cells_only:
        # Keep raw 17 cells and row identity. Do not serialise multi-MiB strings twice.
        for group in ("rows", "effective_rows"):
            if group in data:
                data[group] = [
                    {
                        k: v
                        for k, v in row.items()
                        if k not in ("actual_result", "criterion", "notes")
                    }
                    for row in data[group]
                ]
    return ok(data)


@router.get(ARCHIVES + "/{uid}/file")
def download(uid: UUID, request: Request, user: Reader):
    with request.app.state.engine.begin() as conn:
        data = results.original(conn, results.archive(conn, uid))
        audit(conn, "archive.download", str(uid), actor=user["id"])
    return Response(
        data,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{uid}.csv"'},
    )


@router.get(ARCHIVES + "/{uid}/latest-report.pdf")
def latest_report(uid: UUID, request: Request, user: Reader):
    from app.services.result_pdf import render_report
    from app.services.result_report_evidence import report_evidence

    with request.app.state.engine.begin() as conn:
        snapshot = results.latest_snapshot(conn, uid)
        from app.services import robot_ledger

        results.link_reports(conn, [snapshot])
        if snapshot.get("report_id"):
            data, name = robot_ledger.report_file(
                conn, snapshot["serial_number"], snapshot["report_id"], user
            )
            return Response(
                data,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f'attachment; filename="{name}"',
                    "Cache-Control": "private, no-store",
                },
            )
        rows = results.effective_rows(conn, snapshot["id"])
        motions, history = report_evidence(conn, snapshot, rows)
        uploader = results.report_uploader(conn, snapshot)
        audit(conn, "archive.report_download", str(snapshot["id"]), actor=user["id"])
    return Response(
        render_report(
            snapshot,
            rows,
            motions,
            history,
            uploader=uploader,
            include_approval=settings().native_approvals,
            running_test_enabled=settings().running_test_enabled,
        ),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="RP1-{snapshot["id"]}.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


@router.post(ARCHIVES + "/{uid}/review")
def review(uid: UUID, user: Reader):
    raise AppError("review_in_feishu_only", "请在飞书审批中审核", 410)


class NativeRobot(BaseModel):
    robot_id: str = Field(min_length=1, max_length=128)
    online: StrictBool
    model: Literal["24轴", "28轴"] | None = None
    asset_id: str | int | None = None
    run: dict | None = None


class NativePresence(BaseModel):
    """Contract: docs/contracts/whole-machine-presence.schema.json (keep both in step)."""

    station_name: str = Field(min_length=1, max_length=128)
    source_id: str | None = Field(default=None, max_length=100)
    sharing_interval_seconds: StrictInt | None = Field(
        default=None, ge=MIN_INTERVAL, le=MAX_INTERVAL
    )
    robots: list[NativeRobot] = Field(max_length=32)
    software_version: str | None = Field(default=None, max_length=128)
    workstation_type: str | None = Field(default=None, max_length=64)


def presence(conn, source, installation, name, payload, user, version, kind):
    results.station(conn, source, user["id"])
    data = json_value(payload)
    interval = payload.get("sharing_interval_seconds")
    query(
        conn,
        """UPDATE mfg_stations SET name=:name,last_seen_at=now(),last_presence=CAST(:data AS jsonb),
        software_version=coalesce(:version,software_version),workstation_type=coalesce(:kind,workstation_type),
        expected_interval_seconds=:interval
        WHERE source_id=:source""",
        name=name,
        data=data,
        version=version,
        kind=kind,
        interval=interval,
        source=source,
    )
    query(
        conn,
        """INSERT INTO mfg_presence VALUES(:id,:source,CAST(:data AS jsonb),now()) ON CONFLICT(installation_id)
        DO UPDATE SET source_id=excluded.source_id,payload=excluded.payload,received_at=now()""",
        id=installation,
        source=source,
        data=data,
    )
    return ok(
        {
            "source_id": source,
            "accepted": len(payload["robots"]),
            "as_of_at": datetime.now(UTC),
            "offline_after_seconds": timeout_for(interval),
        }
    )


@router.put("/whole-machine/presence/{installation_id}")
def native_presence(installation_id: UUID, p: NativePresence, request: Request, user: Operator):
    source = session_workstation(request, p.source_id) or p.station_name
    # Commit any new installation binding before recording the presence.
    with request.app.state.engine.begin() as conn:
        bound = bind_installation(conn, source, str(installation_id), user)
    if not bound:
        raise AppError("workstation_taken", "该工位编号已被另一台上位机使用", 409)
    with request.app.state.engine.begin() as conn:
        return presence(
            conn,
            source,
            str(installation_id),
            p.station_name,
            p.model_dump(mode="json", exclude_none=True),
            user,
            p.software_version,
            p.workstation_type,
        )


@router.post("/factory/robots/presence")
def bridge_presence(p: FactoryRobotHeartbeat, request: Request, user: Operator):
    production_source(p.source_kind)
    with request.app.state.engine.begin() as conn:
        return presence(
            conn,
            p.source_id,
            "bridge:" + p.source_id,
            p.robots[0].station_name if p.robots else p.source_id,
            p.model_dump(mode="json"),
            user,
            p.software_version,
            p.workstation_type,
        )


@router.get("/factory/stations")
def stations(request: Request, user: Reader):
    with request.app.state.engine.connect() as conn:
        rows = many(
            conn,
            f"""SELECT s.*,{ONLINE_SQL} AS online,
            (SELECT count(*) FROM mfg_result_archives a WHERE a.source_id=s.source_id AND
            a.submitted_at>=(date_trunc('day',now() AT TIME ZONE 'Asia/Shanghai') AT TIME ZONE 'Asia/Shanghai')) AS today_submissions,
            (SELECT count(*) FROM mfg_result_archives a WHERE a.source_id=s.source_id AND a.status='PENDING') AS pending_reviews
            FROM mfg_stations s ORDER BY source_id""",
        )
        policy = one(
            conn,
            "SELECT min_supported_version FROM mfg_software_policy WHERE product='rp1-monitor-app'",
        )
        minimum = policy and policy["min_supported_version"]
        for row in rows:
            version = row["software_version"]
            row["below_minimum"] = bool(
                minimum
                and (
                    not software.valid_version(version)
                    or software.debian_version_compare(version, minimum) < 0
                )
            )
        return ok({"items": rows})
