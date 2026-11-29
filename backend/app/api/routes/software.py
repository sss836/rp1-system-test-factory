import hashlib
from functools import cmp_to_key
from typing import Annotated

from app.api.routes.access import Admin, Reader
from app.core.audit import audit
from app.core.auth import require_roles
from app.core.errors import AppError, ok
from app.services import software as svc
from app.services.business_db import idempotent, lock, many, need, one, query
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

router = APIRouter(prefix="/hmi/updates")
ReleaseId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
Product = Annotated[str, Path(pattern=svc.PRODUCT)]
Download = Annotated[dict, Depends(require_roles("MFG_ADMIN", "MFG_OPERATOR", "MFG_QA"))]


@router.post("/releases", status_code=201)
async def publish(request: Request, user: Admin):
    if request.headers.get("content-type", "").partition(";")[0] != "multipart/form-data":
        raise AppError("invalid_content_type", "发布接口需要 multipart 表单", 415)

    async def body():
        size = 0
        async for b in request.stream():
            size += len(b)
            if size > svc.MAX_PACKAGE + 1024**2:
                raise AppError("hmi_package_too_large", "发布包超过512 MiB", 413)
            yield b

    try:
        form = await MultiPartParser(
            request.headers, body(), max_files=1, max_fields=2, max_part_size=65536
        ).parse()
    except MultiPartException as exc:
        raise AppError("invalid_release_form", "发布表单无效", 422) from exc
    try:
        if len(form.multi_items()) != 3 or set(form) != {"manifest", "signature", "package"}:
            raise AppError("invalid_release_form", "需要签名清单、签名和 DEB", 422)
        raw, sig, file = form["manifest"], form["signature"], form["package"]
        if not isinstance(raw, str) or not isinstance(sig, str) or not isinstance(file, UploadFile):
            raise AppError("invalid_release_form", "发布字段类型无效", 422)
        if not file.size or file.size > svc.MAX_PACKAGE:
            raise AppError("hmi_package_too_large", "包长度无效", 413)

        def save():
            key = request.headers.get("Idempotency-Key")
            m = svc.parse_manifest(raw, sig)
            with request.app.state.engine.begin() as conn:
                if key:
                    digest = hashlib.file_digest(file.file, "sha256").hexdigest()
                    file.file.seek(0)
                    return ok(
                        idempotent(
                            conn,
                            user["id"],
                            key,
                            ["software.publish", m.model_dump(), sig, digest],
                            lambda: svc.publish(conn, file.file, m, sig, user["id"]),
                        )
                    )
                return ok(svc.publish(conn, file.file, m, sig, user["id"]))

        return await run_in_threadpool(save)
    finally:
        await form.close()


@router.get("/latest")
def latest(
    request: Request,
    user: Reader,
    os_id: str,
    os_version: str,
    architecture: str,
    current_version: str,
    product: Annotated[str, Query(pattern=svc.PRODUCT)] = "rp1-test-hmi",
):
    if not svc.valid_version(current_version):
        raise AppError("invalid_hmi_version", "当前版本格式无效", 422)
    with request.app.state.engine.connect() as conn:
        releases = many(
            conn,
            f"""SELECT {svc.PUBLIC} FROM mfg_software_releases WHERE product=:product AND os_id=:os
            AND os_version=:ver AND architecture=:arch AND revoked_at IS NULL""",
            product=product,
            os=os_id,
            ver=os_version,
            arch=architecture,
        )
        policy = one(
            conn,
            "SELECT min_supported_version FROM mfg_software_policy WHERE product=:p",
            p=product,
        )
    minimum = policy and policy["min_supported_version"]
    version_key = cmp_to_key(svc.debian_version_compare)
    newest = max(releases, key=lambda r: version_key(r["version"]), default=None)
    if newest and svc.debian_version_compare(newest["version"], current_version) <= 0:
        newest = None
    return ok(
        {
            "available": bool(newest),
            "release": newest,
            "min_supported_version": minimum,
            "upload_allowed": not minimum
            or svc.debian_version_compare(current_version, minimum) >= 0,
        }
    )


@router.get("/releases/{release_id}/package")
def download(release_id: ReleaseId, request: Request, user: Download):
    with request.app.state.engine.begin() as conn:
        row = need(
            one(conn, "SELECT * FROM mfg_software_releases WHERE release_id=:id", id=release_id)
        )
        if row["revoked_at"] and "MFG_ADMIN" not in user["mfg_roles"]:
            raise AppError("release_revoked", "软件发布已撤销", 410)
        f = svc.open_package(row)
        try:
            audit(
                conn,
                "software.download",
                release_id,
                actor=user["id"],
                detail={
                    "version": row["version"],
                    "workstation": getattr(request.state, "workstation", None),
                },
            )
        except BaseException:
            f.close()
            raise

    def chunks():
        try:
            while data := f.read(1024**2):
                yield data
        finally:
            f.close()

    return StreamingResponse(
        chunks(),
        media_type="application/vnd.debian.binary-package",
        headers={
            "Content-Length": str(row["size_bytes"]),
            "Content-Disposition": f'attachment; filename="{row["manifest"]["filename"]}"',
            "Cache-Control": "no-store",
        },
        background=BackgroundTask(f.close),
    )


@router.get("/releases")
def releases(
    request: Request,
    user: Admin,
    product: Annotated[str, Query(pattern=svc.PRODUCT)] = "rp1-monitor-app",
):
    with request.app.state.engine.connect() as conn:
        items = many(
            conn,
            f"""SELECT {svc.PUBLIC},published_by,revoked_at,revoked_by,revoke_reason FROM mfg_software_releases
            WHERE product=:p ORDER BY registered_at DESC""",
            p=product,
        )
        policy = one(
            conn,
            "SELECT min_supported_version FROM mfg_software_policy WHERE product=:p",
            p=product,
        )
        history = many(
            conn,
            "SELECT * FROM mfg_software_policy_history WHERE product=:p ORDER BY id DESC",
            p=product,
        )
        return ok(
            {
                "items": items,
                "min_supported_version": policy and policy["min_supported_version"],
                "policy_history": history,
            }
        )


class Revoke(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=1000, pattern=r"\S")


@router.post("/releases/{release_id}/revoke")
def revoke(release_id: ReleaseId, p: Revoke, request: Request, user: Admin):
    with request.app.state.engine.begin() as conn:

        def change():
            r = need(
                one(
                    conn,
                    "SELECT revoked_at,revoke_reason FROM mfg_software_releases WHERE release_id=:id FOR UPDATE",
                    id=release_id,
                )
            )
            if r["revoked_at"]:
                if r["revoke_reason"] != p.reason:
                    raise AppError("release_revoked", "已记录此发布的撤销原因", 409)
                return r
            result = one(
                conn,
                """UPDATE mfg_software_releases SET revoked_at=now(),revoked_by=:user,revoke_reason=:reason
                WHERE release_id=:id RETURNING revoked_at,revoke_reason""",
                id=release_id,
                user=user["id"],
                reason=p.reason,
            )
            audit(
                conn, "software.revoke", release_id, actor=user["id"], detail={"reason": p.reason}
            )
            return result

        return ok(
            idempotent(
                conn,
                user["id"],
                request.headers.get("Idempotency-Key"),
                ["revoke", release_id, p.reason],
                change,
            )
        )


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_supported_version: str | None = Field(max_length=200)


@router.put("/policy/{product}")
def policy(product: Product, p: Policy, request: Request, user: Admin):
    ver = p.min_supported_version
    if ver is not None and not svc.valid_version(ver):
        raise AppError("invalid_hmi_version", "最低版本格式无效", 422)
    with request.app.state.engine.begin() as conn:

        def save():
            lock(conn, "software-policy:" + product)
            prior = one(
                conn,
                "SELECT min_supported_version FROM mfg_software_policy WHERE product=:p",
                p=product,
            )
            result = one(
                conn,
                """INSERT INTO mfg_software_policy(product,min_supported_version,updated_by) VALUES(:p,:v,:u)
                ON CONFLICT(product) DO UPDATE SET min_supported_version=excluded.min_supported_version,updated_by=excluded.updated_by,
                updated_at=now() RETURNING *""",
                p=product,
                v=ver,
                u=user["id"],
            )
            query(
                conn,
                "INSERT INTO mfg_software_policy_history(product,previous_version,min_supported_version,updated_by) VALUES(:p,:old,:v,:u)",
                p=product,
                old=prior and prior["min_supported_version"],
                v=ver,
                u=user["id"],
            )
            audit(
                conn,
                "software.policy",
                product,
                actor=user["id"],
                detail={"min_supported_version": ver},
            )
            return result

        return ok(
            idempotent(
                conn,
                user["id"],
                request.headers.get("Idempotency-Key"),
                ["software.policy", product, ver],
                save,
            )
        )


@router.post("/releases/{release_id}/promote-from-rd")
def promote(release_id: ReleaseId, user: Admin):
    raise AppError("promote_not_implemented", "请手工上传同一份签名清单和安装包", 501)
