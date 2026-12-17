"""Deployment identity frozen with a test submission, independent of test verdicts."""
import re

ROW = "SYS-001/deploy-version"
SOURCES = {
    "git": "Git 检出", "git_dirty": "Git 基线，工作区有修改", "scp_manifest": "SCP 清单，已核对跟踪文件",
    "missing": "缺少 Git 信息或版本清单", "mismatch": "版本清单与文件不符或清单无效",
}


def valid(value):
    if not isinstance(value, dict):
        return None
    source, commit = value.get("source"), value.get("commit_id")
    if not isinstance(source, str) or source not in SOURCES:
        return None
    if source in ("missing", "mismatch"):
        if commit is not None:
            return None
    elif not isinstance(commit, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", commit):
        return None
    return {"source": source, "commit_id": commit}


def display(value):
    observation = valid(value)
    if not observation:
        return "未采集"
    return (observation["commit_id"] or "未确认") + "（" + SOURCES[observation["source"]] + "）"


def freeze(lines, states, events):
    head = (states.get(ROW) or {}).get("head")
    event = next((e for e in events if head and e["event_id"] == head), {})
    revision = valid((event.get("summary") or {}).get("deployment"))
    if revision:
        for line in lines:
            if line["row_key"] == "SYS-001":
                line["deployment"] = revision
                break


def csv_display(rows, archive_id):
    values = set()
    for row in rows:
        if str(row.get("source_archive_id")) != str(archive_id):
            continue
        line = (row.get("notes") or "").partition("\n")[0]
        if line.startswith("RP1-DEPLOY/1 "):
            fields = line.split()
            if len(fields) == 3:
                value = valid({"source": fields[1], "commit_id": None if fields[2] == "-" else fields[2]})
                values.add(display(value))
    if len(values) > 1:
        return "未确认（同次归档版本信息不一致）"
    return next(iter(values), "未采集")
