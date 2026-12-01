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


async def request_id(request: Request, call_next):
    request.state.request_id = uuid4().hex
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    return response


async def application_error(request, exc):
    return error_response(request, exc.code, exc.message, exc.status)


async def invalid_request(request, exc):
    return error_response(request, "invalid_request", "请求参数无效", 422)


async def http_error(request, exc):
    return error_response(request, "http_error", "请求无法完成", exc.status_code)


async def internal_error(request, exc):
    logging.getLogger("mfg.api").exception(
        "api.internal_error", extra={"request_id": request.state.request_id}
    )
    return error_response(request, "internal_error", "服务暂不可用", 500)


def health():
    return ok({"status": "ok"})


def ready(request: Request):
    try:
        with request.app.state.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        raise AppError("database_unavailable", "数据库暂不可用", 503) from exc
    return ok({"status": "ready"})


def build_app(*routers):
    """Shared middleware, error handlers and health checks around the given routers."""
    app = FastAPI(title="RP1 量产测试系统", lifespan=lifespan)
    for router in routers:
        app.include_router(router)
    app.middleware("http")(request_id)
    app.add_exception_handler(AppError, application_error)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(Exception, internal_error)
    app.get("/healthz")(health)
    app.get("/readyz")(ready)
    app.include_router(business_router)
    return app


def create_app():
    """Standalone deployment with its own accounts, Feishu login, roles and audit pages."""
    return build_app(
        auth_feishu.router, personal_accounts.router, admin_roles.router, admin_audit.router
    )


def create_site_app():
    """Site deployment behind 8443: business routes and health checks only.

    Identity, accounts and roles belong to the site platform (see app.site_gateway), so
    personal_accounts, admin_roles, auth_feishu and admin_audit are not mounted.
    """
    return build_app()


app = create_app()
