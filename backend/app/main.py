import logging
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from app.api.routes import admin_audit, admin_roles, auth_feishu, personal_accounts
from app.api.routes.business import router as business_router
from app.config import settings
from app.core.errors import AppError, error_response, ok
from app.core.logging import configure
from app.services.feishu.client import FeishuClient


@asynccontextmanager
async def lifespan(app):
    cfg = settings()
    configure(cfg)
    app.state.engine = create_engine(
        cfg.database_url.get_secret_value(), pool_pre_ping=True, hide_parameters=True
    )
    app.state.feishu = FeishuClient(cfg)
    try:
        yield
    finally:
        app.state.feishu.client.close()
        app.state.engine.dispose()


app = FastAPI(title="RP1 量产测试系统", lifespan=lifespan)


app.include_router(auth_feishu.router)
app.include_router(personal_accounts.router)
app.include_router(admin_roles.router)
app.include_router(admin_audit.router)


@app.middleware("http")
async def request_id(request: Request, call_next):
    request.state.request_id = uuid4().hex
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    return response


@app.exception_handler(AppError)
async def application_error(request, exc):
    return error_response(request, exc.code, exc.message, exc.status)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    return error_response(request, "invalid_request", "请求参数无效", 422)


@app.exception_handler(HTTPException)
async def http_error(request, exc):
    return error_response(request, "http_error", "请求无法完成", exc.status_code)


@app.exception_handler(Exception)
async def internal_error(request, exc):
    logging.getLogger("mfg.api").exception(
        "api.internal_error", extra={"request_id": request.state.request_id}
    )
    return error_response(request, "internal_error", "服务暂不可用", 500)


@app.get("/healthz")
def health():
    return ok({"status": "ok"})


@app.get("/readyz")
def ready(request: Request):
    try:
        with request.app.state.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        raise AppError("database_unavailable", "数据库暂不可用", 503) from exc
    return ok({"status": "ready"})


app.include_router(business_router)
