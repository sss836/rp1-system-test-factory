"""Create the first password-enabled MFG administrator from the backend console."""

import argparse
import getpass
import sys
from uuid import UUID

from sqlalchemy import create_engine

from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError
from app.services.business_db import one, query
from app.services.personal_accounts import create_account, set_credentials


def bootstrap(db, username, password, *, name=None, existing_user=None):
    query(db, "LOCK TABLE mfg_user_roles IN SHARE ROW EXCLUSIVE MODE")
    if one(db, "SELECT id FROM mfg_audit WHERE action='credentials.bootstrap' LIMIT 1") or one(
        db,
        """SELECT u.id FROM mfg_users u JOIN mfg_user_roles r ON r.user_id=u.id
               JOIN mfg_password_credentials c ON c.user_id=u.id WHERE u.active AND r.role='MFG_ADMIN' LIMIT 1""",
    ):
        raise AppError("bootstrap_finished", "管理员引导已完成，请通过现有管理员管理账号", 409)
    if existing_user:
        if not one(
            db,
            """SELECT u.id FROM mfg_users u JOIN mfg_user_roles r ON r.user_id=u.id
                       WHERE u.id=:id AND u.active AND r.role='MFG_ADMIN' FOR UPDATE OF u""",
            id=existing_user,
        ):
            raise AppError("admin_required", "指定用户必须是现有的启用管理员", 409)
        result = set_credentials(
            db, existing_user, username, password, None, "后端控制台首次登记管理员"
        )
    else:
        result = create_account(
            db,
            username=username,
            password=password,
            name=name,
            roles={"MFG_ADMIN"},
            feishu_id=None,
            actor=None,
            reason="后端控制台首次登记管理员",
        )
    audit(db, "credentials.bootstrap", result["id"], detail={"username": result["username"]})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", required=True)
    who = parser.add_mutually_exclusive_group(required=True)
    who.add_argument("--name", help="新管理员的个人姓名")
    who.add_argument("--existing-user", type=UUID, help="已有启用管理员的用户 UUID")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.exit(2, "请在后端控制台交互输入密码。\n")
    password = getpass.getpass("个人密码（至少12字符）: ")
    if getpass.getpass("再次输入: ") != password:
        parser.exit(2, "两次输入不一致。\n")
    engine = create_engine(settings().database_url.get_secret_value(), hide_parameters=True)
    try:
        with engine.begin() as db:
            result = bootstrap(
                db, args.username, password, name=args.name, existing_user=args.existing_user
            )
    except AppError as err:
        parser.exit(1, err.message + "\n")
    finally:
        engine.dispose()
    print(f"已登记个人管理员 {result['username']}（{result['id']}）")


if __name__ == "__main__":
    main()
