"""Robot test ledger API: any desktop can read and extend the records of any robot.

Desktops send immutable events (idempotent by event id); the backend keeps the union, a
progress projection for the site screen, and the final submissions that drive reports and
Feishu. Route contract: docs/delivery/robot-ledger.md.
"""

import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.api.routes.access import Key, Operator, Quality, Reader, bounded_body
from app.api.routes.ledger_backup import router as backup_router
from app.core.errors import AppError, ok
from app.services import robot_ledger, software
from app.services.business_db import idempotent

router = APIRouter(prefix="/factory/robot-ledgers")
router.include_router(backup_router)
MAX_BATCH_BYTES = 4 * 1024**2
Hex64 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
OptionalKey = Annotated[str | None, Header(alias="Idempotency-Key", max_length=200)]


def workstation(request, claimed):
    """The session's workstation wins; a body that names another one is refused (T4)."""
    bound = getattr(request.state, "workstation", None)
    if bound and claimed and claimed != bound:
        raise AppError("workstation_mismatch", "提交的工位编号与登录工位不一致", 409)
    return bound or claimed


class Identity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    robot_id: str = Field(min_length=1, max_length=128)
    hw_fingerprint: str | None = Field(default=None, max_length=128)
    os_instance_id: str | None = Field(default=None, max_length=128)
    archive_id: str | None = Field(default=None, max_length=64)
    expected_archive_id: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="", max_length=500)
    station_id: str | None = Field(default=None, max_length=100)


class NewCycle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=2, max_length=500)
    model: Literal["24轴", "28轴"] | None = None


class FinalSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    basis_digest: Hex64
    event_count: int = Field(ge=0, le=100000)
    acknowledged_rows: list[str] = Field(default_factory=list, max_length=64)
    ack_note: str = Field(default="", max_length=1000)
    station_id: str | None = Field(default=None, max_length=100)
    archive_id: UUID | None = None


class Resend(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=2, max_length=500)


@router.get("/progress")
def progress(
    request: Request,
    user: Reader,
    sn: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
):
    with request.app.state.engine.connect() as conn:
        return ok(robot_ledger.progress(conn, limit, sn))


@router.get("/lookup")
def lookup(
    request: Request,
    user: Reader,
    hw_fingerprint: Annotated[str | None, Query(max_length=128)] = None,
    robot_id: Annotated[str | None, Query(max_length=128)] = None,
):
    with request.app.state.engine.connect() as conn:
        return ok(robot_ledger.lookup(conn, hw_fingerprint, robot_id))


@router.post("/reports/{report_id}/resend")
def resend(report_id: UUID, body: Resend, request: Request, user: Quality):
    with request.app.state.engine.begin() as conn:
        return ok(robot_ledger.resend(conn, report_id, body.reason, user))


@router.get("/{sn}")
def read(
    sn: str,
    request: Request,
    user: Reader,
    cycle: Annotated[int | None, Query(ge=1, le=9999)] = None,
    after: Annotated[list[str] | None, Query(max_length=4096)] = None,
    summaries: bool = True,
    summary_ids: Annotated[list[Hex64] | None, Query(min_length=1,max_length=16)] = None,
):
    """``cycle`` is the cycle number n of ``<SN>#n``; ``#`` is not usable inside URLs.

    ``summaries=false`` keeps the response small for desktops: ids, verdicts and hashes are
    enough to merge and to compute the basis; summaries are verified whenever they travel.
    """
    cycle_id = robot_ledger.core.cycle_id_for(sn, cycle) if cycle else None
    with request.app.state.engine.connect() as conn:
        result = robot_ledger.read(conn, sn, cycle_id, after, summaries=summaries)
        if summary_ids:
            return ok({"cycle_id":result["cycle"]["cycle_id"],
                       "events":[e for e in result["events"] if e["event_id"] in summary_ids]})
        result["backup_contract"] = 1
        if not summaries and not after and not cycle:
            from app.services.inspection import snapshots

            result["inspections"] = snapshots(conn, sn)
        return ok(result)


@router.post("/{sn}/events")
async def events(sn: str, request: Request, user: Operator, key: OptionalKey = None):
    raw = await bounded_body(request, MAX_BATCH_BYTES)
    try:
        body = json.loads(raw)
    except ValueError:
        raise AppError("invalid_request", "请求参数无效", 422) from None
    if not isinstance(body, dict) or set(body) - {"events", "station_id"}:
        raise AppError("invalid_request", "请求参数无效", 422)
    claimed = body.get("station_id")
    if claimed is not None and (not isinstance(claimed, str) or len(claimed) > 100):
        raise AppError("invalid_request", "请求参数无效", 422)
    station = workstation(request, claimed)
    version = request.headers.get("X-RP1-Client-Version")

    def save():
        with request.app.state.engine.begin() as conn:
            software.check_minimum(conn, version)
            return ok(robot_ledger.ingest(conn, sn, body.get("events"), user, station))

    return await run_in_threadpool(save)


@router.post("/{sn}/identity")
def bind_identity(sn: str, body: Identity, request: Request, user: Operator):
    station = workstation(request, body.station_id)
    with request.app.state.engine.begin() as conn:
        return ok(robot_ledger.bind_identity(conn, sn, body.model_dump(), user, station))


@router.post("/{sn}/cycles", status_code=201)
def open_cycle(sn: str, body: NewCycle, request: Request, user: Quality):
    with request.app.state.engine.begin() as conn:
        cycle = robot_ledger.open_cycle(conn, sn, body.reason, user, body.model)
        return ok({k: cycle[k] for k in ("cycle_id", "sn", "n", "state", "opened_at", "opened_reason")})


@router.post("/{sn}/cycles/{n}/final-submissions", status_code=201)
def final_submission(
    sn: str,
    n: Annotated[int, Path(ge=1, le=9999)],
    body: FinalSubmission,
    request: Request,
    user: Operator,
    key: Key,
):
    cycle_id = robot_ledger.core.cycle_id_for(sn, n)
    station = workstation(request, body.station_id)
    version = request.headers.get("X-RP1-Client-Version")
    payload = body.model_dump()
    with request.app.state.engine.begin() as conn:
        software.check_minimum(conn, version)
        return ok(
            idempotent(
                conn,
                user["id"],
                key,
                ["ledger-final", sn, cycle_id, body.model_dump(mode="json"), station],
                lambda: robot_ledger.final_submit(conn, sn, cycle_id, payload, user, station, version),
            )
        )


@router.get("/{sn}/reports")
def reports(sn: str, request: Request, user: Reader):
    with request.app.state.engine.connect() as conn:
        robot_ledger.valid_sn(sn)
        items = robot_ledger.many(
            conn,
            """SELECT r.id AS report_id,r.state,r.sha256,r.rendered_at,s.cycle_id,s.revision,s.overall,
            s.submitted_at,s.executor_name,s.station_id FROM mfg_ledger_reports r
            JOIN mfg_ledger_submissions s ON s.id=r.submission_id WHERE s.sn=:sn
            ORDER BY s.submitted_at DESC""",
            sn=sn,
        )
        for item in items:
            item["notification"] = robot_ledger.notification(conn, item["report_id"])
    return ok({"items": items})


@router.get("/{sn}/reports/{report_id}.pdf")
def report_pdf(sn: str, report_id: UUID, request: Request, user: Reader):
    with request.app.state.engine.begin() as conn:
        data, filename = robot_ledger.report_file(conn, sn, report_id, user)
    return Response(
        data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )
