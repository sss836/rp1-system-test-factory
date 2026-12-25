"""Public, illustrated ledger report. Never print raw observations or notes."""

from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

from app.services import deploy_revision
from app.services import ledger_core as core
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont

FORBIDDEN = "不通过"
DISPLAY = ("通过", "通过（不适用）", *core.OPEN_DISPLAYS, core.LEGACY_PENDING)
NOTE_NA = "“通过（不适用）”：该机型或该配置不适用此项目，按通过计。"
LEGACY_NOTE = (
    "“待测试”：该项目尚未完成测试或需要复测。整体结论为“部分功能待测试”时，"
    "本报告不作为出厂合格证明，是否放行以审批结果为准。"
)


def font():
    path = Path("/usr/share/fonts/truetype/arphic/uming.ttc")
    face = (
        TTFont("RP1LedgerChinese", str(path)) if path.is_file() else UnicodeCIDFont("STSong-Light")
    )
    if face.fontName not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(face)
    return face.fontName


def local_time(value):
    return value.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M") if value else "—"


def report_text(context):
    """Validate header, item names and public decisions before drawing."""
    rows = context["report_rows"]
    if any(row["display"] not in DISPLAY for row in rows):
        raise ValueError("报告包含无法发布的项目状态")
    if context["overall"] not in ("通过", "部分功能待测试"):
        raise ValueError("报告整体结论无效")
    approval = {
        "APPROVED": "已批准",
        "REJECTED": "已驳回",
    }.get(context.get("archive_status"), "待审核（以飞书审批结果为准）")
    if context.get("backup_fingerprint"):
        approval = "提交时待审核"
    if context.get("derived") and context.get("archive_id"):
        approval = "签发时状态见原件"
    totals = {label: sum(r["display"] == label for r in rows) for label in core.OPEN_DISPLAYS}
    summary = "，".join(f"{label} {n} 项" for label, n in totals.items() if n)
    if context.get("revises_id"):
        approval = "历史修订，审批以原归档为准"
    header = [
        ("SN", context["sn"]),
        ("机型", context.get("model") or "未登记"),
        ("测试轮次", f"第 {context['cycle_n']} 轮"),
        ("报告版本", f"r{context['revision']}"),
        ("整体结论", summary or context["overall"]),
        (
            "提交账号" if context.get("tester_name") else "提交人",
            context.get("executor_name") or "—",
        ),
        ("提交工位", context.get("station_id") or "—"),
        ("提交时间", local_time(context.get("submitted_at"))),
        ("数据审批", approval),
        ("依据记录", f"{context['event_count']} 条 · {context['basis_digest'][:16]}"),
    ]
    deployment = next((r.get("deployment") for r in rows if r["row_key"] == "SYS-001"), None)
    header.append(("部署提交号", deploy_revision.display(deployment)))
    from app.services.illustrated_inputs import wireless_view
    from app.services.special_catalog import NAMES

    radio = context["radio"] if "radio" in context else wireless_view(rows)
    zero = context.get("zero") or {}
    items = [
        (
            str(int(r["row_key"][-3:])),
            r["row_key"],
            "软件归零测试" if r["row_key"] == "SYS-006" and zero.get("measured") else r["name"],
            r["display"],
        )
        for r in sorted(rows, key=lambda r: r["row_key"])
    ]
    # Raw 13-row legacy projections retain their contract. Every booklet has a radio section.
    include_radio = "radio" in context or any("supplement" in r for r in rows)
    for code, name in NAMES.items() if include_radio else ():
        status = radio.get(code, {}).get("status", "未关联")
        if status not in (*DISPLAY, "未关联", "待补传", "不适用", "不通过", "已中断", "未完成"):
            raise ValueError("无线专项状态无效")
        items.append((str(int(code[-3:])), code, name, status))
    notes = [NOTE_NA]
    if include_radio and not radio:
        notes.append("SYS-014、SYS-015 无线资料未关联")
    meanings = {
        "未测试": "未测试表示本轮没有该项目的有效测试记录。",
        "需复测": "需复测表示该项目已有失败或中断记录。",
        "待复核": "待复核表示已有记录，需人工核实。",
    }
    notes.extend(meanings[label] for label, n in totals.items() if n)
    if any(r["display"] == core.LEGACY_PENDING for r in rows):
        notes.append(LEGACY_NOTE)
    elif summary:
        notes.append("本报告不作为出厂合格证明，是否放行以审批结果为准。")
    title = ("【模拟数据 simulated】" if context.get("simulated") else "") + "RP1 整机出厂测试报告"
    strings = [
        title,
        *(x for pair in header for x in pair),
        *(x for item in items for i, x in enumerate(item) if not (i == 3 and item[1] in NAMES)),
        *notes,
    ]
    if any(FORBIDDEN in s for s in strings):
        raise ValueError("报告文本不得出现“不通过”")
    return title, header, items, notes


def render(context) -> bytes:
    from app.services.illustrated_inputs import wireless_view
    from app.services.illustrated_pdf import Print

    if "radio" not in context:
        context = {**context, "radio": wireless_view(context["report_rows"])}
    return Print(context, font(), *report_text(context)).render()
