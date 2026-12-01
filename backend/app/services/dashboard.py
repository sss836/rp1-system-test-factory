from app.services.business_db import many, one, query
from app.services.presence_window import ONLINE_SQL
from app.services.production import CATALOG_ROWS


def statistics(conn, start, end, work_order):
    query(conn, "SET LOCAL statement_timeout='3s'")
    where = []
    p = {}
    if work_order:
        where.append("(o.order_no=:wo OR CAST(o.id AS text)=:wo)")
        p["wo"] = work_order
    units = "SELECT u.* FROM mfg_units u LEFT JOIN mfg_work_orders o ON o.id=u.work_order_id"
    if where:
        units += " WHERE " + " AND ".join(where)

    def period(field):
        clauses = []
        if start:
            p["start"] = start
            clauses.append(field + ">=:start")
        if end:
            p["end"] = end
            clauses.append(field + "<=:end")
        return " AND ".join(clauses) or "true"

    scope = (
        "WITH units AS ("
        + units
        + "), archives AS (SELECT a.* FROM mfg_result_archives a JOIN units u ON u.sn=a.serial_number) "
    )
    metrics = one(
        conn,
        scope
        + "SELECT count(*) FILTER (WHERE "
        + period("first_tested_at")
        + ") AS throughput, count(*) FILTER (WHERE release_state='RELEASE_PENDING') AS pending_release FROM units",
        **p,
    )
    # Count a completion when the last applicable project acquired its first definitive verdict.
    project_data = (
        scope
        + """, project AS (
        SELECT a.serial_number AS sn,a.id,a.submitted_at,a.model,r.case_code,r.verdict,
            dense_rank() OVER(PARTITION BY a.serial_number ORDER BY a.submitted_at,a.id) AS attempt
        FROM archives a JOIN mfg_result_rows r ON a.id=r.archive_id WHERE r.level='项目'
        AND NOT ((a.model='28轴' AND r.case_code='SYS-011') OR (a.model='24轴' AND r.case_code='SYS-013'))),
        first_test AS (SELECT sn,case_code,min(submitted_at) AS first_test FROM project WHERE verdict IN ('通过','不通过') GROUP BY sn,case_code),
        complete AS (SELECT sn,max(first_test) AS completed_at FROM first_test GROUP BY sn HAVING count(*)=:required),
        first_pass AS (SELECT sn FROM project WHERE attempt=1 GROUP BY sn HAVING count(DISTINCT case_code)=:required AND bool_and(verdict='通过'))
        SELECT count(*) AS completed,count(*) FILTER(WHERE f.sn IS NOT NULL AND NOT EXISTS(
        SELECT FROM archives a WHERE a.serial_number=c.sn AND a.status='REJECTED')) AS first_pass FROM complete c
        LEFT JOIN first_pass f ON f.sn=c.sn WHERE """
    )
    fpy = one(conn, project_data + period("completed_at"), required=len(CATALOG_ROWS) - 1, **p)
    metrics["fpy"] = {
        **fpy,
        "rate": fpy["first_pass"] / fpy["completed"] if fpy["completed"] else None,
    }
    metrics["pending_review"] = one(
        conn, scope + "SELECT count(*) AS n FROM archives WHERE status='PENDING'", **p
    )["n"]
    metrics["online_stations"] = one(
        conn,
        f"SELECT count(*) AS n FROM mfg_stations WHERE {ONLINE_SQL}",
    )["n"]
    metrics["project_pass_rates"] = many(
        conn,
        scope
        + """SELECT code AS case_code,count(*) AS total,count(*) FILTER(WHERE v->>'verdict'='通过') AS passed
        FROM units CROSS JOIN LATERAL jsonb_each(latest) entry(code,v) WHERE v->>'verdict'<>'不适用' AND """
        + period("last_tested_at")
        + " GROUP BY code ORDER BY code",
        **p,
    )
    metrics["top_defects"] = many(
        conn,
        scope
        + """SELECT r.case_code,r.source_id_col AS original_id,count(*) AS count FROM archives a JOIN mfg_result_rows r
        ON r.archive_id=a.id WHERE r.verdict='不通过' AND """
        + period("a.submitted_at")
        + " GROUP BY r.case_code,r.source_id_col ORDER BY count DESC,r.case_code,r.source_id_col LIMIT 10",
        **p,
    )
    metrics["station_submissions"] = many(
        conn,
        scope
        + "SELECT source_id,count(*) AS submissions FROM archives WHERE "
        + period("submitted_at")
        + " GROUP BY source_id ORDER BY source_id",
        **p,
    )
    metrics["daily_throughput"] = many(
        conn,
        scope
        + "SELECT (first_tested_at AT TIME ZONE 'Asia/Shanghai')::date AS day,count(*) AS count FROM units WHERE "
        + period("first_tested_at")
        + " GROUP BY day ORDER BY day",
        **p,
    )
    metrics["includes_simulated"] = one(
        conn,
        scope
        + "SELECT EXISTS(SELECT FROM archives WHERE source_kind='simulated' AND "
        + period("submitted_at")
        + ") AS value",
        **p,
    )["value"]
    return metrics
