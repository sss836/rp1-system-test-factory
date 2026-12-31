"""Robot test ledger API: any desktop can read and extend the records of any robot.

Desktops send immutable events (idempotent by event id); the backend keeps the union, a
progress projection for the site screen, and the final submissions that drive reports and
Feishu. Route contract: docs/delivery/robot-ledger.md.
"""

import json
from typing import Annotated, Literal
from uuid import UUID

from app.api.routes.access import Admin, Key, Operator, Quality, Reader, bounded_body
from app.api.routes.ledger_backup import router as backup_router
from app.core.errors import AppError, ok
from app.core.record_limits import MOTOR_KEYS
from app.services import hand_policy, robot_ledger, software
from app.services.business_db import idempotent
from app.services.ledger_archive import person
from app.services.upload_origin import UploadOrigin
from fastapi import APIRouter, Header, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

router = APIRouter(prefix="/factory/robot-ledgers")
router.include_router(backup_router)

BASE_BATCH_BYTES = 4 * 1024**2
MAX_BATCH_BYTES = 16 * 1024**2
Hex64 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
OptionalKey = Annotated[str | None, Header(alias="Idempotency-Key", max_length=200)]


class Identity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    robot_id: str = Field(min_length=1, max_length=128)
    hw_fingerprint: str | None = Field(default=None, max_length=128)
    os_instance_id: str | None = Field(default=None, max_length=128)
    archive_id: str | None = Field(default=None, max_length=64)
    expected_archive_id: str | None = Field(default=None, max_length=64)
    expected_identity_digest: Hex64 | None = None
    expected_cycle_id: str | None = Field(default=None, max_length=110)
    controller_check: Literal["fingerprint_changed", "controller_replaced"] | None = None
    reason: str = Field(default="", max_length=500)
    station_id: str | None = Field(default=None, max_length=100)


class SerialCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    identity_change: Literal["os_reimaged", "fingerprint_changed", "controller_replaced"] | None = (
        None
    )
    source_sn: str = Field(min_length=1, max_length=64)
    source_archive: str = Field(min_length=1, max_length=64)
    nameplate: str = Field(min_length=1, max_length=64)
    robot_id: str = Field(min_length=1, max_length=128)
    cycle_id: str = Field(min_length=1, max_length=110)
    model: Literal["24轴", "28轴"]
    hw_fingerprint: str = Field(min_length=1, max_length=128)
    os_instance_id: str = Field(min_length=1, max_length=128)
    identity_digest: Hex64
    basis_digest: Hex64
    proof: Hex64
    reason: str = Field(min_length=2, max_length=400)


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


class LedgerDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    basis_digest: Hex64
    identity_digest: Hex64
    selection_digest: Hex64
    backup_fingerprint: Hex64
    model: Literal["24轴", "28轴"]
    choices: dict[str, Hex64] = Field(max_length=64)
    reason: str = Field(min_length=2, max_length=400)


class UnifiedSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    basis_digest: Hex64
    event_count: int = Field(ge=1, le=100000)
    selection_digest: Hex64 | None = None
    plan_digest: Hex64 | None = None
    catalog_digest: Hex64
    identity_digest: Hex64
    backup_fingerprint: Hex64
    tester_name: str
    report_uploader: str
    station_id: str | None = Field(None, max_length=100)
    acknowledged_rows: list[Annotated[str, Field(pattern=r"^SYS-[0-9]{3}$")]] = Field(max_length=64)
    ack_note: str = Field(default="", max_length=1000)
    hand_digest: Hex64 | None = None
    wireless_records: list[dict] | None = None
    wireless_digest: Hex64 | None = None

    @field_validator("wireless_records", "wireless_digest")
    @classmethod
    def provided(cls, value):
        if value is None:
            raise ValueError("请省略未提供的无线字段")
        return value

    _names = field_validator("tester_name", "report_uploader")(person)

    @field_validator("acknowledged_rows")
    @classmethod
    def unique(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("重复确认项目")
        return value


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


@router.post("/reports/{report_id}/retry-render")
def retry_render(report_id: UUID, body: Resend, request: Request, user: Quality, key: Key):
    with request.app.state.engine.begin() as conn:
        return ok(
            idempotent(
                conn,
                user["id"],
                key,
                ["render-retry", str(report_id), body.reason],
                lambda: robot_ledger.retry_render(conn, report_id, body.reason, user),
            )
        )


class SoftwareEdition(Resend):
    original_sha256: Hex64
    preview_sha256: Hex64
    confirmed: Literal[True]


@router.post("/{sn}/reports/{report_id}/software-edition")
def software_edition(
    sn: str, report_id: UUID, body: SoftwareEdition, request: Request, user: Admin, key: Key
):
    from app.services.feishu import ledger_pdf

    with request.app.state.engine.begin() as conn:
        return ok(
            idempotent(
                conn,
                user["id"],
                key,
                ["software-edition", sn, str(report_id), body.model_dump()],
                lambda: ledger_pdf.queue_edition(conn, sn, report_id, body, user),
            )
        )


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
    summary_ids: Annotated[list[Hex64] | None, Query(min_length=1, max_length=16)] = None,
    inventory_digest: Hex64 | None = None,
    inventory_count: Annotated[int | None, Query(ge=0)] = None,
):
    """``cycle`` is the cycle number n of ``<SN>#n``; ``#`` is not usable inside URLs.

    ``summaries=false`` keeps the response small for desktops: ids, verdicts and hashes are
    enough to merge and to compute the basis; summaries are verified whenever they travel.
    """
    cycle_id = robot_ledger.core.cycle_id_for(sn, cycle) if cycle else None
    with request.app.state.engine.connect() as conn:
        if summary_ids and cycle_id and summaries:
            # Fetch requested content only. A full ledger projection here would re-read all
            # board evidence for every sixteen summaries.
            from app.services.business_db import many

            columns = robot_ledger.EVENT_COLUMNS.replace(
                ",summary,",
                ",coalesce(summary,(SELECT r.summary FROM mfg_ledger_summary_recovery r WHERE r.event_id=e.event_id)) AS summary,",
            )
            selected = many(
                conn,
                f"SELECT {columns} FROM mfg_ledger_events e WHERE cycle_id=:cid AND event_id=ANY(:ids)",
                cid=cycle_id,
                ids=summary_ids,
            )
            return ok(
                dict(
                    cycle_id=cycle_id,
                    events=[robot_ledger.core.normalize(robot_ledger.wire(r)) for r in selected],
                )
            )
        result = robot_ledger.read(conn, sn, cycle_id, after, summaries=summaries)
        if summary_ids:
            return ok(
                {
                    "cycle_id": result["cycle"]["cycle_id"],
                    "events": [e for e in result["events"] if e["event_id"] in summary_ids],
                }
            )
        from app.services import sn_links

        result.update(
            hand_policy=hand_policy.current(conn, sn),
            correction_contract=1,
            correction_identity_contract=1,
            corrected_sources=sn_links.sources(conn, sn, result["cycle"]["cycle_id"])
            if result.get("cycle")
            else [],
            controller_check_contract=1,
            measurement_contract=1,
            backup_contract=1,
            block_batch_contract=1,
            review_contract=1,
            unified_submission_contract=1,
            submission_preflight_contract=1,
            wireless_report_contract=1,
        )
        if not summaries and not after and not cycle:
            from app.services.inspection import snapshots

            result["inspections"] = snapshots(conn, sn)
            # Only the immutable event inventory may be omitted. Identity, selection,
            # recovered summaries, reports and inspections are always re-evaluated.
            core = robot_ledger.core
            current = core.sha256_hex(core.canonical(result["events"]))
            result["inventory_digest"] = current
            if inventory_digest == current:
                result.pop("events")
                result["inventory_unchanged"] = True
            elif inventory_digest and inventory_count and inventory_count < len(result["events"]):
                # A late upload can sort before the retained prefix. Send the full
                # inventory unless the exact encoded prefix still matches.
                prefix = result["events"][:inventory_count]
                if core.sha256_hex(core.canonical(prefix)) == inventory_digest:
                    result["inventory_prefix"] = inventory_count
                    result["events"] = result["events"][inventory_count:]
        return ok(result)


@router.post("/{sn}/events")
async def events(sn: str, request: Request, user: Operator, key: OptionalKey = None):
    raw = await bounded_body(request, MAX_BATCH_BYTES)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise AppError("invalid_request", "请求参数无效", 422) from None
    if (
        not isinstance(body, dict)
        or set(body) - {"events", "station_id", "identity_digest"}
        or (
            "identity_digest" in body
            and (
                not isinstance(body["identity_digest"], str)
                or not robot_ledger.core.HEX64.fullmatch(body["identity_digest"])
            )
        )
    ):
        raise AppError("invalid_request", "请求参数无效", 422)
    if len(raw) > BASE_BATCH_BYTES:
        # Keep the previous budget for all other events and envelope fields.
        items = body.get("events")
        if not isinstance(items, list) or len(items) > robot_ledger.MAX_EVENTS:
            raise AppError("payload_too_large", "请按事件分批上传", 413)
        ordinary = [
            {k: v for k, v in e.items() if k != "summary"}
            if isinstance(e, dict)
            and isinstance(e.get("row_key"), str)
            and e["row_key"] in MOTOR_KEYS
            else e
            for e in items
        ]
        try:
            remaining = len(robot_ledger.core.canonical({**body, "events": ordinary}))
        except (ValueError, TypeError, RecursionError):
            raise AppError("invalid_request", "请求必须是有效的 UTF-8 JSON", 422) from None
        if ordinary == items or remaining > BASE_BATCH_BYTES:
            raise AppError("payload_too_large", "普通记录超过4 MiB，请按事件分批上传", 413)
    claimed = body.get("station_id")
    if claimed is not None and (not isinstance(claimed, str) or len(claimed) > 100):
        raise AppError("invalid_request", "请求参数无效", 422)
    origin = UploadOrigin(request, claimed)
    version = request.headers.get("X-RP1-Client-Version")

    def save():
        with request.app.state.engine.begin() as conn:
            software.check_minimum(conn, version)
            result = robot_ledger.ingest(
                conn, sn, body.get("events"), user, origin.station, body.get("identity_digest")
            )
            if (
                result["accepted"]
                or origin.claimed
                and origin.session
                and origin.claimed != origin.session
            ):
                result = origin.record(
                    conn,
                    user["id"],
                    "events",
                    result["cycle_id"],
                    result,
                    references={
                        "sn": sn,
                        "accepted": result["accepted"],
                        "event_ids": [event["event_id"] for event in body["events"]],
                    },
                )
            return ok(result)

    return await run_in_threadpool(save)


@router.post("/{sn}/sn-correction")
def correct_sn(sn: str, body: SerialCorrection, request: Request, user: Operator):
    from app.services import sn_links

    with request.app.state.engine.begin() as conn:
        software.check_minimum(conn, request.headers.get("X-RP1-Client-Version"))
        return ok(sn_links.confirm(conn, sn, body, user, UploadOrigin(request, None).station))


@router.get("/{sn}/hands")
def hands(sn: str, request: Request, user: Reader):
    robot_ledger.valid_sn(sn)
    with request.app.state.engine.connect() as conn:
        return ok(hand_policy.current(conn, sn))


@router.post("/{sn}/hands/rules")
def hand_rule(sn: str, body: hand_policy.Rule, request: Request, user: Admin):
    with request.app.state.engine.begin() as conn:
        return ok(hand_policy.register(conn, sn, body, user))


@router.post("/{sn}/hands/installations")
def hand_installation(sn: str, body: hand_policy.Installation, request: Request, user: Quality):
    with request.app.state.engine.begin() as conn:
        return ok(hand_policy.register(conn, sn, body, user))


@router.post("/{sn}/identity")
def bind_identity(sn: str, body: Identity, request: Request, user: Operator):
    origin = UploadOrigin(request, body.station_id)
    with request.app.state.engine.begin() as conn:
        if body.controller_check:
            software.check_minimum(conn, request.headers.get("X-RP1-Client-Version"))
        result = robot_ledger.bind_identity(conn, sn, body.model_dump(), user, origin.station)
        if origin.claimed and origin.session and origin.claimed != origin.session:
            result = origin.record(conn, user["id"], "identity", sn, result)
        return ok(result)


@router.post("/{sn}/cycles", status_code=201)
def open_cycle(sn: str, body: NewCycle, request: Request, user: Quality):
    with request.app.state.engine.begin() as conn:
        cycle = robot_ledger.open_cycle(conn, sn, body.reason, user, body.model)
        return ok(
            {k: cycle[k] for k in ("cycle_id", "sn", "n", "state", "opened_at", "opened_reason")}
        )


@router.post("/{sn}/cycles/{n}/decisions")
def decide_ledger(
    sn: str,
    n: Annotated[int, Path(ge=1, le=9999)],
    body: LedgerDecision,
    request: Request,
    user: Operator,
    key: Key,
):
    from app.services import ledger_decisions

    robot_ledger.valid_sn(sn)
    cid = robot_ledger.core.cycle_id_for(sn, n)
    origin = UploadOrigin(request, None)
    station = origin.station or origin.installation or "MFG-" + user["id"][:12]
    with request.app.state.engine.begin() as conn:
        software.check_minimum(conn, request.headers.get("X-RP1-Client-Version"))
        return ok(
            idempotent(
                conn,
                user["id"],
                key,
                ["ledger.decide", cid, station, body.model_dump()],
                lambda: ledger_decisions.decide(conn, sn, cid, body, user, station),
            )
        )


def submission_payload(body):
    optional = {"wireless_records", "wireless_digest", "hand_digest", "plan_digest"}
    return body.model_dump(exclude=optional - body.model_fields_set)


@router.post("/{sn}/cycles/{n}/submission-preflight")
def submission_preflight(
    sn: str,
    n: Annotated[int, Path(ge=1, le=9999)],
    body: UnifiedSubmission,
    request: Request,
    user: Operator,
):
    robot_ledger.valid_sn(sn)
    cid = robot_ledger.core.cycle_id_for(sn, n)
    origin = UploadOrigin(request, body.station_id)
    station = origin.station or origin.installation or "MFG-" + user["id"][:12]
    version = request.headers.get("X-RP1-Client-Version")
    with request.app.state.engine.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        software.check_minimum(conn, version)
        return ok(
            robot_ledger.preflight(conn, sn, cid, submission_payload(body), user, station, version)
        )


@router.post("/{sn}/cycles/{n}/unified-submissions", status_code=201)
def unified_submission(
    sn: str,
    n: Annotated[int, Path(ge=1, le=9999)],
    body: UnifiedSubmission,
    request: Request,
    user: Operator,
    key: Key,
):
    robot_ledger.valid_sn(sn)
    cid = robot_ledger.core.cycle_id_for(sn, n)
    origin = UploadOrigin(request, body.station_id)
    station = origin.station or origin.installation or "MFG-" + user["id"][:12]
    version = request.headers.get("X-RP1-Client-Version")
    payload = submission_payload(body)
    with request.app.state.engine.begin() as conn:
        from app.services.archive_files import publish_generated

        software.check_minimum(conn, version)
        generated = {}

        def submit():
            result = robot_ledger.final_submit(
                conn, sn, cid, payload, user, station, version, origin=origin, generated=generated
            )
            return origin.record(
                conn,
                user["id"],
                "submission",
                result["report_id"],
                result,
                references={
                    "sn": sn,
                    "cycle_id": cid,
                    "archive_id": str(result["archive_id"]),
                    "report_id": result["report_id"],
                    "submission_id": result["submission_id"],
                },
            )

        result = ok(idempotent(conn, user["id"], key, ["unified", cid, station, payload], submit))
        try:
            publish_generated(generated)
        except OSError as exc:
            raise AppError(
                "ledger_storage_failed", "归档写入失败，本次提交已取消，请恢复存储后重试", 503
            ) from exc
        return result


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
    origin = UploadOrigin(request, body.station_id)
    version = request.headers.get("X-RP1-Client-Version")
    payload = body.model_dump()
    with request.app.state.engine.begin() as conn:
        software.check_minimum(conn, version)

        def submit():
            result = robot_ledger.final_submit(
                conn, sn, cycle_id, payload, user, origin.station, version
            )
            return origin.record(
                conn,
                user["id"],
                "submission",
                result["report_id"],
                result,
                references={
                    "sn": sn,
                    "cycle_id": cycle_id,
                    "submission_id": result["submission_id"],
                    "report_id": result["report_id"],
                    "archive_id": result["frozen_archive_id"],
                    "report_reused": result["report_reused"],
                },
            )

        result = idempotent(
            conn,
            user["id"],
            key,
            [
                "ledger-final",
                sn,
                cycle_id,
                body.model_dump(mode="json"),
                origin.claimed or origin.session,
            ],
            submit,
        )
        # Native clients verify the exact frozen link. Never echo a different, later archive.
        return ok({**result, "archive_id": result.get("frozen_archive_id")})


@router.get("/{sn}/reports")
def reports(sn: str, request: Request, user: Reader):
    with request.app.state.engine.connect() as conn:
        robot_ledger.valid_sn(sn)
        items = robot_ledger.many(
            conn,
            """SELECT r.id AS report_id,r.state,r.sha256,r.rendered_at,s.cycle_id,s.revision,s.overall,
            s.submitted_at,s.executor_name,s.station_id,s.archive_id,s.tester_name,s.report_uploader,
            a.status AS archive_status,u.release_state FROM mfg_ledger_reports r
            JOIN mfg_ledger_submissions s ON s.id=r.submission_id
            LEFT JOIN mfg_result_archives a ON a.id=s.archive_id LEFT JOIN mfg_units u ON u.sn=s.sn
            WHERE s.sn=:sn
            ORDER BY s.submitted_at DESC""",
            sn=sn,
        )
        robot_ledger.attach_notifications(conn, items)
    return ok({"items": items})


@router.get("/{sn}/reports/{report_id}.pdf")
def report_pdf(
    sn: str,
    report_id: UUID,
    request: Request,
    user: Reader,
    view: Literal["auto", "original", "illustrated", "software"] = "auto",
):
    # The platform reader has already authenticated its short-lived signed assertion.
    # Native downloads retain the exact bytes identified by the reports API.
    illustrated = view == "illustrated" or (
        view == "auto" and bool(request.headers.get("X-RP1-Internal-Identity"))
    )
    with request.app.state.engine.begin() as conn:
        data, filename = robot_ledger.report_file(
            conn, sn, report_id, user, illustrated=illustrated, software=view == "software"
        )
    return Response(
        data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{sn}/reports/{report_id}/trace.zip")
def report_evidence(sn: str, report_id: UUID, request: Request, user: Operator):
    """Operator scope, identical to raw backup retrieval. Never expose raw events to Reader."""
    from tempfile import TemporaryFile

    from app.core.audit import audit
    from app.services import ledger_backup, report_trace
    from fastapi.responses import StreamingResponse
    from starlette.background import BackgroundTask

    output = TemporaryFile()
    try:
        with request.app.state.engine.begin() as conn:
            original, _ = robot_ledger.report_file(conn, sn, report_id, user)
            ctx = robot_ledger.report_context(conn, report_id)
            cid = ctx["cycle_id"]
            snaps = ledger_backup.inventory(conn, cid, report_id)
            events = robot_ledger.report_events(conn, ctx)
            report_trace.check_capacity(snaps, len(original))
            audit(conn, "ledger.trace_request", str(report_id), actor=user["id"])
        # All file and block checks finish before any response byte is sent.
        # Workers never hold a DB connection open while the browser is downloading.
        report_trace.write_bundle(output, ctx, snaps, events, original)
        size = output.tell()
        output.seek(0)

        def chunks():
            try:
                while block := output.read(512 * 1024):
                    yield block
            finally:
                output.close()

        return StreamingResponse(
            chunks(),
            media_type="application/zip",
            background=BackgroundTask(output.close),
            headers={
                "Content-Disposition": f'attachment; filename="RP1-{report_id}-trace.zip"',
                "Content-Length": str(size),
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    except BaseException:
        output.close()
        raise


class ReportCorrection(Resend):
    confirmed: bool = Field(strict=True)
    preview_digest: Hex64


@router.get("/reports/{report_id}/revision-preview")
def revision_preview(report_id: UUID, request: Request, user: Quality):
    from app.services.report_revision import inspect

    with request.app.state.engine.connect() as conn:
        return ok(inspect(conn, report_id)[0])


@router.post("/reports/{report_id}/revisions", status_code=201)
def revision_create(
    report_id: UUID, body: ReportCorrection, request: Request, user: Quality, key: Key
):
    from app.services.report_revision import revise

    with request.app.state.engine.begin() as conn:
        return ok(
            idempotent(
                conn,
                user["id"],
                key,
                ["ledger-revise", str(report_id), body.model_dump()],
                lambda: revise(conn, report_id, body, user),
            )
        )
