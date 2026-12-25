import mimetypes
import os
import tarfile
from contextlib import ExitStack
from uuid import UUID, uuid4

from app.api.routes.access import Key, Operator, Reader, bounded_body
from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError, error_response, ok
from app.services import results
from app.services.archive_files import path_for, sync_directory, verified_file
from app.services.business_db import enqueue, idempotent, json_value, need, one, query
from app.services.evidence import CHUNK, inspect_bundle
from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

router = APIRouter(prefix="/factory")
ITEM = "/evidence/{eid}"


class Bundle(BaseModel):
    bundle_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    bundle_bytes: int = Field(gt=0)
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def receipt(e):
    return {
        "evidence_id": e["id"],
        "received_bytes": e["received_bytes"],
        "chunk_bytes": CHUNK,
        "state": e["state"],
        "error": e["error"],
    }


def load(conn, eid, *, update=False):
    return need(
        one(
            conn,
            "SELECT * FROM mfg_evidence WHERE id=:id" + (" FOR UPDATE" if update else ""),
            id=eid,
        )
    )


@router.post("/robot-result-archives/{uid}/evidence")
def create(uid: UUID, p: Bundle, request: Request, user: Operator, key: Key):
    if p.bundle_bytes > settings().evidence_max_bytes:
        raise AppError("evidence_too_large", "证据包超过上限", 413)
    with request.app.state.engine.begin() as conn:

        def add():
            a = results.archive(conn, uid, for_update=True)
            results.can_attach(a, user)
            if one(
                conn,
                """SELECT 1 FROM mfg_ledger_submissions
                      WHERE archive_id=:uid AND backup_fingerprint IS NOT NULL""",
                uid=uid,
            ):
                raise AppError(
                    "ledger_evidence_frozen", "该版本原件已冻结，请同步台账并提交新版本", 409
                )
            e = one(
                conn,
                "SELECT * FROM mfg_evidence WHERE archive_id=:uid AND bundle_sha256=:sha",
                uid=uid,
                sha=p.bundle_sha256,
            )
            if e:
                if (e["manifest_sha256"], e["bundle_bytes"]) != (p.manifest_sha256, p.bundle_bytes):
                    raise AppError("evidence_conflict", "相同证据包的元数据冲突", 409)
                return receipt(e)
            eid = uuid4()
            relative = f"evidence/{eid}.part"
            path = path_for(relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb"):
                pass
            sync_directory(path.parent)
            e = one(
                conn,
                """INSERT INTO mfg_evidence(id,archive_id,bundle_sha256,bundle_bytes,manifest_sha256,
                storage_path,created_by) VALUES(:eid,:uid,:bundle_sha256,:bundle_bytes,:manifest_sha256,:path,:user) RETURNING *""",
                eid=eid,
                uid=uid,
                path=relative,
                user=user["id"],
                **p.model_dump(),
            )
            return receipt(e)

        return ok(idempotent(conn, user["id"], key, ["evidence", uid, p.model_dump()], add))


@router.get(ITEM)
def status(eid: UUID, request: Request, user: Reader):
    with request.app.state.engine.connect() as conn:
        return ok(receipt(load(conn, eid)))


@router.put(ITEM + "/content")
async def chunk(eid: UUID, request: Request, user: Operator, offset: int = Query(ge=0)):
    raw = await bounded_body(request, CHUNK)

    def append():
        with request.app.state.engine.begin() as conn:
            e = load(conn, eid, update=True)
            results.can_attach(results.archive(conn, e["archive_id"]), user)
            if e["state"] != "RECEIVING" or offset != e["received_bytes"]:
                response = error_response(request, "offset_conflict", "证据包状态或偏移不符", 409)
                import json

                from fastapi.responses import JSONResponse

                body = json.loads(response.body)
                body["error"]["received_bytes"] = e["received_bytes"]
                return JSONResponse(body, status_code=409)
            if not raw or offset + len(raw) > e["bundle_bytes"]:
                raise AppError("invalid_chunk", "分块长度无效", 422)
            with path_for(e["storage_path"]).open("r+b") as f:
                if os.fstat(f.fileno()).st_size < offset:
                    raise AppError("storage_failure", "已确认的证据数据缺失", 500)
                f.seek(offset)
                f.write(raw)
                f.truncate()
                f.flush()
                os.fsync(f.fileno())
            e = one(
                conn,
                "UPDATE mfg_evidence SET received_bytes=:n WHERE id=:id RETURNING *",
                n=offset + len(raw),
                id=eid,
            )
            return ok(receipt(e))

    return await run_in_threadpool(append)


@router.post(ITEM + "/complete")
def complete(eid: UUID, request: Request, user: Operator):
    with request.app.state.engine.begin() as conn:
        e = load(conn, eid, update=True)
        a = results.archive(conn, e["archive_id"])
        results.can_attach(a, user)
        if e["state"] == "READY":
            return ok(receipt(e))
        if e["state"] != "RECEIVING" or e["bundle_bytes"] != e["received_bytes"]:
            raise AppError("evidence_incomplete", "证据包不可完成", 409)
        path = path_for(e["storage_path"])
        final = path.with_suffix(".tar")
        location = e["storage_path"][:-5] + ".tar"
        # Recover the rename when a process stopped before the database commit.
        existing = e["storage_path"] if path.exists() else location
        try:
            with verified_file(existing, e["bundle_bytes"], e["bundle_sha256"]) as f:
                manifest = inspect_bundle(f, e["bundle_bytes"], e["manifest_sha256"], a)
        except (ValueError, AppError) as exc:
            query(
                conn,
                "UPDATE mfg_evidence SET state='FAILED',error='invalid_evidence' WHERE id=:id",
                id=eid,
            )
            conn.commit()
            raise AppError("invalid_evidence", "证据包校验失败，已保留原件", 422) from exc
        if path.exists():
            os.rename(path, final)
            final.chmod(0o440)
            sync_directory(final.parent)
        e = one(
            conn,
            """UPDATE mfg_evidence SET state='READY',storage_path=:path,manifest=CAST(:manifest AS jsonb),
            completed_at=now() WHERE id=:id RETURNING *""",
            id=eid,
            path=location,
            manifest=json_value(manifest),
        )
        audit(conn, "evidence.complete", str(eid), actor=user["id"])
        return ok(receipt(e))


def ready(conn, eid):
    e = load(conn, eid)
    if e["state"] != "READY":
        raise AppError("evidence_not_ready", "证据尚不可读取", 409)
    return e


@router.get(ITEM + "/manifest")
def manifest(eid: UUID, request: Request, user: Reader):
    with request.app.state.engine.begin() as conn:
        e = ready(conn, eid)
        audit(conn, "evidence.manifest", str(eid), actor=user["id"])
        return ok(e["manifest"])


@router.get(ITEM + "/files/{name:path}")
def member(eid: UUID, name: str, request: Request, user: Reader):
    with request.app.state.engine.begin() as conn:
        e = ready(conn, eid)
        if name not in {f["path"] for f in e["manifest"]["files"]}:
            raise AppError("not_found", "证据文件不存在", 404)
        audit(conn, "evidence.download", str(eid), actor=user["id"], detail={"file": name})
    media = mimetypes.guess_type(name)[0]
    if media not in {"application/pdf", "image/png", "application/json"}:
        media = "application/octet-stream"

    # Validate before sending HTTP headers and stream from that same open file.
    resources = ExitStack()
    try:
        archive = resources.enter_context(
            verified_file(e["storage_path"], e["bundle_bytes"], e["bundle_sha256"])
        )
        tar = resources.enter_context(tarfile.open(fileobj=archive, mode="r:"))
        file = resources.enter_context(tar.extractfile(name))
    except (ValueError, OSError, KeyError, tarfile.TarError) as exc:
        resources.close()
        with request.app.state.engine.begin() as conn:
            enqueue(
                conn,
                "alert.archive_integrity",
                "evidence-integrity:" + str(eid),
                {"archive_id": e["archive_id"], "evidence_id": eid},
            )
        raise AppError("archive_integrity_error", "证据原件缺失或哈希不符", 500) from exc

    def chunks():
        with resources:
            while data := file.read(65536):
                yield data

    return StreamingResponse(
        chunks(),
        background=BackgroundTask(resources.close),
        media_type=media,
        headers={
            "Content-Disposition": "inline"
            if media != "application/octet-stream"
            else "attachment",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )
