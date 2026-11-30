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
            submitted_by,submitted_at,reason,status,revision,trace_sha256,client_version,formal_statistics_eligible,submission_mode"""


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


def accept_result(conn, p, raw, user, version, *, partial=False):
    parsed = parse_result_csv(raw, p.source_id, p.source_kind)
    sn = parsed["serial_number"]
    lock(conn, "sn:" + sn)
    scope = dict(sn=sn, robot=p.robot_id, model=parsed["model"], kind=p.source_kind)
    if one(
        conn,
        """SELECT id FROM mfg_result_archives WHERE serial_number=:sn AND robot_id<>:robot LIMIT 1""",
        **scope,
    ):
        raise AppError(
            "sample_identity_conflict", "样品 SN 已有不同机器人编号的归档，请核对身份", 409
        )
    previous = None
    if partial:
        source = one(
            conn,
            """SELECT id FROM mfg_result_archives WHERE serial_number=:sn AND robot_id=:robot
            AND model=:model AND source_kind=:kind ORDER BY submitted_at DESC,id DESC LIMIT 1""",
            **scope,
        )
        if source:
            previous = source["id"]
        elif one(conn, "SELECT id FROM mfg_result_archives WHERE serial_number=:sn LIMIT 1", sn=sn):
            raise AppError(
                "sample_identity_conflict",
                "该样品已有不同机型或数据来源，请核对后提交完整归档",
                409,
            )
        keys = [
            (r["values"][7], r["values"][8] if r["values"][6] == "子项" else None)
            for r in parsed["rows"]
        ]
        parents = {code for code, child in keys if child is None}
        if any(code not in parents for code, _ in keys):
            raise AppError("missing_project_row", "请随子项提交对应项目的本次结论", 422)
        if len(keys) != len(set(keys)):
            raise AppError("duplicate_project_row", "本次选择的项目或子项有重复记录", 422)
    station(conn, p.source_id, user)
    old = one(
        conn,
        """UPDATE mfg_result_archives SET status='SUPERSEDED',revision=revision+1
        WHERE serial_number=:sn AND robot_id=:robot AND model=:model AND source_kind=:kind
        AND status='PENDING' RETURNING id""",
        **scope,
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
        filename,size_bytes,sha256,storage_path,submitted_by,reason,client_version,submission_mode,submitted_at)
        VALUES(:id,:source,:robot,:sn,:model,:kind,:name,:size,:hash,:path,:user,:reason,:version,:mode,clock_timestamp())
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
        mode="partial" if partial else "full",
    )
    versions = dict(
        query(
            conn,
            """SELECT r.row_key,max(r.row_version) FROM mfg_result_rows r
        JOIN mfg_result_archives a ON a.id=r.archive_id WHERE a.serial_number=:sn AND a.robot_id=:robot
        AND a.model=:model AND a.source_kind=:kind GROUP BY r.row_key""",
            **scope,
        ).all()
    )
    entries = []
    for r in parsed["rows"]:
        c = r["values"]
        key = c[7] + ("/" + c[8] if c[6] == "子项" else "")
        versions[key] = versions.get(key, 0) + 1
        entries.append(
            dict(
                archive=uid,
                record=c[0],
                key=key,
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
                version=versions[key],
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
    if partial:
        # Pin the physical rows, including original authors and record versions. Changing the
        # pending approval later cannot change the facts that its reviewer was shown.
        query(
            conn,
            """INSERT INTO mfg_result_snapshots(archive_id,result_row_ids)
            SELECT :id,array_agg(result_row_id ORDER BY row_key) FROM (
            SELECT DISTINCT ON (row_key) row_key,result_row_id FROM (
              SELECT row_key,id AS result_row_id,0 AS priority,ended_at FROM mfg_effective_result_rows
                WHERE archive_id=:previous
              UNION ALL SELECT row_key,id,1,ended_at FROM mfg_result_rows WHERE archive_id=:id
            ) candidates ORDER BY row_key,priority DESC,ended_at DESC NULLS LAST,result_row_id DESC) latest""",
            id=uid,
            previous=previous,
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
    if item["submission_mode"] == "partial":
        item["effective_rows"] = effective_rows(conn, uid)
    item["evidence"] = many(
        conn,
        "SELECT id,state,bundle_bytes,received_bytes,error FROM mfg_evidence WHERE archive_id=:id ORDER BY created_at",
        id=uid,
    )
    item["review"] = review_details(conn, uid)
    return item


def effective_rows(conn, uid):
    return many(
        conn,
        """SELECT r.*,a.source_id AS station,a.submitted_by,a.submitted_at,
        u.name AS submitter_name FROM mfg_effective_result_rows r
        JOIN mfg_result_archives a ON a.id=r.source_archive_id
        JOIN mfg_users u ON u.id=a.submitted_by
        WHERE r.archive_id=:id ORDER BY r.case_code,(r.level='子项'),r.source_id_col,r.id""",
        id=uid,
    )


def latest_snapshot(conn, uid):
    return need(
        one(
            conn,
            """SELECT a.* FROM mfg_result_archives basis
        JOIN mfg_result_archives a ON (a.robot_id,a.serial_number,a.model,a.source_kind)=
          (basis.robot_id,basis.serial_number,basis.model,basis.source_kind)
        WHERE basis.id=:id ORDER BY a.submitted_at DESC,a.id DESC LIMIT 1""",
            id=uid,
        )
    )
