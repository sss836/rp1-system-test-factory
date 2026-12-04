import json
import os
import shutil
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import settings
from app.services.business_db import enqueue, many, one, query
from app.services.presence_window import TIMEOUT_SQL
from app.services.software import debian_version_compare, valid_version


def record(conn, kind, target, summary, now):
    query(
        conn,
        """INSERT INTO mfg_alert_groups(kind,target,first_at,last_at,pending_count,summary)
        VALUES(:kind,:target,:now,:now,1,:summary) ON CONFLICT(kind,target) DO UPDATE SET
        first_at=CASE WHEN mfg_alert_groups.pending_count=0 THEN excluded.first_at ELSE mfg_alert_groups.first_at END,
        last_at=excluded.last_at,pending_count=mfg_alert_groups.pending_count+1,summary=excluded.summary""",
        kind=kind,
        target=str(target)[:200],
        now=now,
        summary=str(summary)[:500],
    )


def flush(conn, now):
    for row in many(
        conn,
        """SELECT * FROM mfg_alert_groups WHERE pending_count>0 AND
            (last_sent IS NULL OR last_sent<=:now-interval '1 hour') FOR UPDATE SKIP LOCKED""",
        now=now,
    ):
        payload = {
            "type": row["kind"],
            "target": row["target"],
            "details": row["summary"],
            "first_at": row["first_at"],
            "last_at": row["last_at"],
            "count": row["pending_count"],
        }
        enqueue(
            conn,
            "message.alert",
            f"alert-send:{row['kind']}:{row['target']}:{now.isoformat()}",
            payload,
        )
        query(
            conn,
            "UPDATE mfg_alert_groups SET last_sent=:now,pending_count=0 WHERE kind=:kind AND target=:target",
            now=now,
            kind=row["kind"],
            target=row["target"],
        )


def during_shift(now):
    window = os.getenv("MFG_STATION_ALERT_HOURS", "")
    if not window:
        return True
    start, end = (time.fromisoformat(t) for t in window.split("-", 1))
    local = now.astimezone(ZoneInfo("Asia/Shanghai")).time()
    return start <= local < end if start < end else local >= start or local < end


def version_too_old(current, minimum):
    if not minimum:
        return False
    return not valid_version(current) or debian_version_compare(current, minimum) < 0


def detect(conn, now=None, *, min_version=None, free_bytes=None, backup_at=None):
    now = now or datetime.now(UTC)
    gate = one(
        conn,
        """INSERT INTO mfg_integration_state(name,at) VALUES('detection',:now) ON CONFLICT(name)
        DO UPDATE SET at=excluded.at WHERE mfg_integration_state.at<=excluded.at-interval '1 minute' RETURNING at""",
        now=now,
    )
    if not gate:
        return
    cutoff = timedelta(minutes=int(os.getenv("MFG_STATION_OFFLINE_ALERT_MINUTES", "10")))
    if min_version is None:
        policy = one(
            conn,
            "SELECT min_supported_version FROM mfg_software_policy WHERE product='rp1-monitor-app'",
        )
        min_version = policy and policy["min_supported_version"]
    if settings().station_alerts_enabled and during_shift(now):
        for station in many(
            conn,
            f"""SELECT s.source_id,s.software_version,s.last_seen_at,{TIMEOUT_SQL} AS timeout_seconds,s.last_presence->>'source_kind' AS source_kind,a.offline_since FROM mfg_stations s
                LEFT JOIN mfg_station_alert_state a USING(source_id) WHERE s.active AND s.last_seen_at IS NOT NULL""",
        ):
            source = station["source_id"]
            last = station["last_seen_at"]
            since = station["offline_since"]
            offline = now - last > max(cutoff, timedelta(seconds=station["timeout_seconds"]))
            if offline != bool(since):
                event = "card.station_offline" if offline else "card.station_online"
                first = last if offline else since
                enqueue(
                    conn,
                    event,
                    f"{event}:{source}:{first.isoformat()}",
                    {
                        "station": source,
                        "source_kind": station["source_kind"],
                        "minutes": int((now - first).total_seconds() // 60),
                    },
                )
                query(
                    conn,
                    """INSERT INTO mfg_station_alert_state VALUES(:s,:first) ON CONFLICT(source_id)
                    DO UPDATE SET offline_since=excluded.offline_since""",
                    s=source,
                    first=first if offline else None,
                )
            if version_too_old(station["software_version"], min_version):
                day = now.astimezone(ZoneInfo("Asia/Shanghai")).date()
                enqueue(
                    conn,
                    "card.version_too_old",
                    f"version:{source}:{day}",
                    {
                        "station": source,
                        "source_kind": station["source_kind"],
                        "version": station["software_version"],
                        "minimum": min_version,
                    },
                )
    native = settings().native_approvals
    # The connector only receives approval events; without native approvals it is not started.
    connector = one(conn, "SELECT at FROM mfg_integration_state WHERE name='connector'")
    if native and (not connector or now - connector["at"] > timedelta(minutes=3)):
        record(conn, "alert.connector_down", "飞书长连接", "超过三分钟无可用连接心跳", now)
    # approval.* events wait untouched while approvals are off; they are not a delivery backlog.
    backlog = one(
        conn,
        """SELECT count(*) FILTER(WHERE done_at IS NULL AND failed_at IS NULL) AS pending,
        count(*) FILTER(WHERE failed_at IS NOT NULL) AS failed FROM mfg_outbox
        WHERE :native OR kind NOT LIKE 'approval.%'""",
        native=native,
    )
    if backlog["pending"] > 50 or backlog["failed"]:
        record(
            conn,
            "alert.outbox_backlog",
            "发件箱",
            f"积压 {backlog['pending']}，失败 {backlog['failed']}",
            now,
        )
    root = settings().archive_root
    if free_bytes is None:
        free_bytes = shutil.disk_usage(root).free if root.exists() else 0
    if free_bytes < int(os.getenv("MFG_DISK_MIN_FREE_BYTES", str(50 * 1024**3))):
        record(conn, "alert.disk_low", "证据卷", f"剩余 {free_bytes // 1024**2} MiB", now)
    if backup_at is None:
        path = Path(os.getenv("MFG_BACKUP_STATUS_FILE", "/var/lib/rp1-mfg/backup/status.json"))
        try:
            with path.open("rb") as f:
                raw = f.read(65537)
            if len(raw) <= 65536:
                status = json.loads(raw)
                value = (
                    status.get("completed_at")
                    if status.get("ok") is True
                    else status.get("last_success_at")
                )
                backup_at = datetime.fromisoformat(value)
        except (OSError, ValueError, KeyError, TypeError):
            backup_at = None
    if (
        not backup_at
        or not backup_at.tzinfo
        or not timedelta(0) <= now - backup_at <= timedelta(hours=26)
    ):
        record(conn, "alert.backup_stale", "备份", "超过26小时无有效成功记录", now)
    flush(conn, now)
