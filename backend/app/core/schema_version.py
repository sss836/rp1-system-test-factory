"""Refuse to run against a database whose Alembic revision differs from this build.

Production never migrates on start (AGENTS.md rule 7). The site deployment runs the one-shot
``migrate`` service by hand after a backup; until then the API answers 503 schema_mismatch
and the worker and connector exit.
"""
from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


@lru_cache
def expected_revision():
    heads = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_heads()
    if len(heads) != 1:
        raise RuntimeError("迁移脚本存在多个 head")
    return heads[0]


def current_revision(conn):
    try:
        with conn.begin_nested():
            return conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    except SQLAlchemyError:
        return None


def mismatch(engine):
    """Return None when the database matches, otherwise a description for logs and readyz."""
    expected = expected_revision()
    with engine.connect() as conn:
        actual = current_revision(conn)
    if actual == expected:
        return None
    return {
        "expected": expected,
        "actual": actual,
        "message": f"数据库迁移版本为 {actual or '未初始化'}，程序要求 {expected}。"
        "请先备份，再按部署说明手动执行 migrate。",
    }


def require_current(engine, logger):
    """Exit with status 3 (after logging why) when the database revision does not match."""
    problem = mismatch(engine)
    if problem:
        logger.error(
            "schema_mismatch expected=%s actual=%s", problem["expected"], problem["actual"]
        )
        engine.dispose()
        raise SystemExit(3)
