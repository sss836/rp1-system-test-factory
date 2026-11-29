import logging
from datetime import UTC, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.core.audit import audit
from app.core.errors import AppError
from app.services.approvals import on_archive, review_details
from app.services.archive_files import publish, verified_file
from app.services.business_db import enqueue, json_value, lock, many, need, one, query
from app.services.result_csv import parse_result_csv

PUBLIC = """id,source_id,robot_id,serial_number,model,source_kind,filename,size_bytes,sha256,
            submitted_by,submitted_at,reason,status,revision,trace_sha256,client_version,formal_statistics_eligible"""


def ensure_upload_version(conn, version):
    """Optional minimum-version policy, connected by the software release migration."""
    return None


def station(conn, source, actor):
    query(
        conn,
        """INSERT INTO mfg_stations(source_id,name,bound_user_id) VALUES(:source,:source,:actor)
        ON CONFLICT(source_id) DO NOTHING""",
        source=source,
        actor=actor,
    )


def instant(raw):
    if not raw:
        return None
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=ZoneInfo("Asia/Shanghai"))


def accept_result(conn, p, raw, user, version):
    parsed = parse_result_csv(raw, p.source_id, p.source_kind)
    sn = parsed["serial_number"]
    lock(conn, "sn:" + sn)
    station(conn, p.source_id, user)
    old = one(
        conn,
        """UPDATE mfg_result_archives SET status='SUPERSEDED',revision=revision+1
        WHERE serial_number=:sn AND status='PENDING' RETURNING id""",
        sn=sn,
    )
    if old:
        enqueue(
            conn,
            "approval.supersede",
            f"supersede:{old['id']}",
            {"sn": sn, "archive_id": old["id"]},
        )
    uid = str(uuid4())
    relative = f"results/{datetime.now(UTC):%Y/%m}/{uid}.csv"
    publish(relative, raw)
    row = one(
        conn,
        """INSERT INTO mfg_result_archives(id,source_id,robot_id,serial_number,model,source_kind,
        filename,size_bytes,sha256,storage_path,submitted_by,reason,client_version)
        VALUES(:id,:source,:robot,:sn,:model,:kind,:name,:size,:hash,:path,:user,:reason,:version)
        RETURNING id,source_id,robot_id,serial_number,source_kind,size_bytes,sha256,status,revision,formal_statistics_eligible""",
        id=uid,
        source=p.source_id,
        robot=p.robot_id,
        sn=sn,
        model=parsed["model"],
        kind=p.source_kind,
        name=p.filename,
        size=len(raw),
        hash=p.sha256,
        path=relative,
        user=user,
        reason=p.reason,
        version=version,
    )
    versions = dict(
        query(
            conn,
            """SELECT r.record_id,max(r.row_version) FROM mfg_result_rows r
        JOIN mfg_result_archives a ON a.id=r.archive_id WHERE a.serial_number=:sn GROUP BY r.record_id""",
            sn=sn,
        ).all()
    )
    entries = []
    for r in parsed["rows"]:
        c = r["values"]
        entries.append(
            dict(
                archive=uid,
                record=c[0],
                key=c[7] + ("/" + c[8] if c[6] == "子项" else ""),
                code=c[7],
                level=c[6],
                original=c[8],
                name=c[9],
                started=instant(c[10]),
                ended=instant(c[11]),
                operator=c[12],
                actual=c[13],
                criterion=c[14],
                verdict=c[15],
                notes=c[16],
                cells=json_value(c),
                version=versions.get(c[0], 0) + 1,
            )
        )
    from sqlalchemy import text

    conn.execute(
        text("""INSERT INTO mfg_result_rows(archive_id,record_id,row_key,case_code,level,source_id_col,
        test_name,started_at,ended_at,operator,actual_result,criterion,verdict,notes,cells,row_version)
        VALUES(:archive,:record,:key,:code,:level,:original,:name,:started,:ended,:operator,:actual,:criterion,
        :verdict,:notes,CAST(:cells AS jsonb),:version)"""),
        entries,
    )
    for kind in ("approval.review.create", "unit.recompute"):
        enqueue(conn, kind, f"{kind}:{uid}", {"archive_id": uid, "sn": sn})
    audit(conn, "archive.upload", uid, actor=user, detail={"source_id": p.source_id, "sn": sn})
    on_archive(conn, dict(row) | {"submitted_by": user})
    return row


def archive(conn, uid, *, for_update=False):
    return need(
        one(
            conn,
            "SELECT * FROM mfg_result_archives WHERE id=:id"
            + (" FOR UPDATE" if for_update else ""),
            id=uid,
        )
    )


def can_attach(a, user):
    if str(a["submitted_by"]) != user["id"] and "MFG_ADMIN" not in user["mfg_roles"]:
        raise AppError("forbidden", "仅提交人和管理员可以补充此归档", 403)


def original(conn, a):
    try:
        with verified_file(a["storage_path"], a["size_bytes"], a["sha256"]) as f:
            return f.read()
    except (ValueError, OSError) as exc:
        logging.getLogger("mfg.archive").error(
            "archive.checksum_error", extra={"archive_id": str(a["id"])}
        )
        enqueue(conn, "alert.archive_integrity", f"integrity:{a['id']}", {"archive_id": a["id"]})
        conn.commit()
        raise AppError("archive_integrity_error", "原件缺失或哈希不符", 500) from exc


def detail(conn, uid):
    item = need(one(conn, f"SELECT {PUBLIC} FROM mfg_result_archives WHERE id=:id", id=uid))
    item["rows"] = many(
        conn, "SELECT * FROM mfg_result_rows WHERE archive_id=:id ORDER BY id", id=uid
    )
    item["evidence"] = many(
        conn,
        "SELECT id,state,bundle_bytes,received_bytes,error FROM mfg_evidence WHERE archive_id=:id ORDER BY created_at",
        id=uid,
    )
    item["review"] = review_details(conn, uid)
    return item
