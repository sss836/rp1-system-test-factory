import base64
from typing import Annotated

from app.api.routes.access import Operator, Reader, bounded_body
from app.core.errors import AppError, ok
from app.services import ledger_backup as b
from app.services import software
from fastapi import APIRouter, Path, Query, Request, Response
from pydantic import Field
from starlette.concurrency import run_in_threadpool

router = APIRouter()
Round = Annotated[int, Path(ge=1, le=9999)]
BASE = "/{sn}/cycles/{n}/backup"


@router.get("/backup/search")
def search(
    request: Request,
    user: Operator,
    term: Annotated[str, Query(min_length=1, max_length=128)],
):
    with request.app.state.engine.connect() as conn:
        return ok({"items": b.search(conn, term)})


@router.get(BASE)
def inventory(sn: str, n: Round, request: Request, user: Operator):
    with request.app.state.engine.connect() as conn:
        return ok({"items": b.inventory(conn, b.scope(sn, n))})


def version(conn, request):
    software.check_minimum(conn, request.headers.get("X-RP1-Client-Version"))


@router.post(BASE + "/missing")
def missing(
    sn: str,
    n: Round,
    request: Request,
    user: Operator,
    parts: Annotated[list[b.Hash], Field(max_length=4096)],
):
    cid = b.scope(sn, n)
    with request.app.state.engine.connect() as conn:
        version(conn, request)
    return ok({"missing": b.missing_blocks(cid, parts)})


@router.post(BASE + "/blocks/{sha}")
async def upload(sn: str, n: Round, sha: b.Hash, request: Request, user: Operator):
    cid = b.scope(sn, n)
    data = await bounded_body(request, b.BLOCK)
    if not data or b.digest(data) != sha:
        raise AppError("backup_digest", "分块校验失败", 422)

    def write():
        with request.app.state.engine.begin() as conn:
            version(conn, request)
            b.store_block(conn, cid, sha, data, user)
        return ok({"sha256": sha})

    return await run_in_threadpool(write)


@router.post(BASE)
async def commit(sn: str, n: Round, request: Request, user: Operator):
    raw = await bounded_body(request, 4 * 1024**2)

    def write():
        try:
            body = b.Manifest.model_validate_json(raw)
        except ValueError:
            raise AppError("backup_invalid", "备份清单不合法", 422) from None
        with request.app.state.engine.begin() as conn:
            version(conn, request)
            return ok(b.save(conn, sn, n, body, user, getattr(request.state, "workstation", None)))

    return await run_in_threadpool(write)


def download(sn, n, sha, index, request, display):
    cid = b.scope(sn, n)
    with request.app.state.engine.connect() as conn:
        f = b.file_for(conn, cid, sha, display)
    if not 0 <= index < len(f["parts"]):
        raise AppError("backup_missing", "原件分块不存在", 404)
    key = f["parts"][index]
    return ok({"sha256": key, "data": base64.b64encode(b.block(cid, key)).decode()})


Part = Annotated[str, Field(pattern=r"^[0-9a-f]{64}:(0|[1-9][0-9]{0,4})$")]


@router.get(BASE + "/batch")
def batch(
    sn: str,
    n: Round,
    request: Request,
    user: Operator,
    part: Annotated[list[Part], Query(min_length=1, max_length=8)],
):
    cid = b.scope(sn, n)
    parts = [(value[:64], int(value[65:])) for value in part]
    with request.app.state.engine.connect() as conn:
        keys = b.batch_keys(conn, cid, parts)
    # Lengths and expected SHA256s come from the client's validated manifest.
    return Response(
        b"".join(b.block(cid, key) for key in keys),
        media_type="application/octet-stream",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get(BASE + "/files/{sha}/{index}")
def original(sn: str, n: Round, sha: b.Hash, index: int, request: Request, user: Operator):
    return download(sn, n, sha, index, request, False)


@router.get(BASE + "/view/{sha}/{index}")
def preview(sn: str, n: Round, sha: b.Hash, index: int, request: Request, user: Reader):
    return download(sn, n, sha, index, request, True)


@router.get(BASE + "/view")
def details(sn: str, n: Round, request: Request, user: Reader):
    with request.app.state.engine.connect() as conn:
        return ok(b.details(conn, sn, n))
