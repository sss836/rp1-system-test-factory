"""Outgoing test report of a final submission.

Only catalog names and display values are printed: 通过 / 通过（不适用） / 待测试, and the overall
通过 / 部分功能待测试. Original verdicts, notes and measured summaries stay in the submission
snapshot and the ledger; they are never copied into this file, so "不通过" cannot appear even
through free text.
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

FORBIDDEN = "不通过"
DISPLAY = ("通过", "通过（不适用）", "待测试")
NOTE_NA = "“通过（不适用）”：该机型或该配置不适用此项目，按通过计。"
NOTE_PENDING = (
    "“待测试”：该项目尚未完成测试或需要复测。整体结论为“部分功能待测试”时，"
    "本报告不作为出厂合格证明，是否放行以审批结果为准。"
)


def font():
    path = Path("/usr/share/fonts/truetype/arphic/uming.ttc")
    face = TTFont("RP1LedgerChinese", str(path)) if path.is_file() else UnicodeCIDFont("STSong-Light")
    if face.fontName not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(face)
    return face.fontName


def local_time(value):
    return value.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M") if value else "—"


def report_text(context):
    """Every string the PDF prints, in order. Raises if a forbidden word would be printed."""
    rows = context["report_rows"]
    if any(row["display"] not in DISPLAY for row in rows):
        raise ValueError("报告单项只能显示通过、通过（不适用）或待测试")
    if context["overall"] not in ("通过", "部分功能待测试"):
        raise ValueError("报告整体结论无效")
    approval = {
        "APPROVED": "已批准",
        "REJECTED": "已驳回",
    }.get(context.get("archive_status"), "待审核（以飞书审批结果为准）")
    header = [
        ("SN", context["sn"]),
        ("机型", context.get("model") or "未登记"),
        ("测试轮次", f"第 {context['cycle_n']} 轮"),
        ("报告版本", f"r{context['revision']}"),
        ("整体结论", context["overall"]),
        ("提交人", context.get("executor_name") or "—"),
        ("提交工位", context.get("station_id") or "—"),
        ("提交时间", local_time(context.get("submitted_at"))),
        ("数据审批", approval),
        ("依据记录", f"{context['event_count']} 条 · {context['basis_digest'][:16]}"),
    ]
    items = [(str(i), row["row_key"], row["name"], row["display"]) for i, row in enumerate(rows, 1)]
    notes = [NOTE_NA] + ([NOTE_PENDING] if context["overall"] == "部分功能待测试" else [])
    title = ("【模拟数据 simulated】" if context.get("simulated") else "") + "RP1 整机出厂测试报告"
    strings = [title, *(x for pair in header for x in pair), *(x for item in items for x in item), *notes]
    if any(FORBIDDEN in s for s in strings):
        raise ValueError("报告文本不得出现“不通过”")
    return title, header, items, notes


def render(context) -> bytes:
    title, header, items, notes = report_text(context)
    name = font()
    body = ParagraphStyle("body", fontName=name, fontSize=9.5, leading=14)
    heading = ParagraphStyle("heading", fontName=name, fontSize=16, leading=22, spaceAfter=6)

    def cell(text):
        return Paragraph(escape(text), body)

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=title,
        author="RP1 量产测试系统",
    )
    width = A4[0] - 32 * mm
    meta = Table(
        [[cell(k), cell(v), cell(k2), cell(v2)] for (k, v), (k2, v2) in zip(header[0::2], header[1::2])],
        colWidths=[width * 0.14, width * 0.36, width * 0.14, width * 0.36],
    )
    grid = TableStyle(
        [
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#9aa4b2")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
    )
    meta.setStyle(grid)
    table = Table(
        [[cell("序号"), cell("项目编号"), cell("测试内容"), cell("结果")]]
        + [[cell(x) for x in item] for item in items],
        colWidths=[width * 0.08, width * 0.16, width * 0.52, width * 0.24],
        repeatRows=1,
    )
    style = TableStyle(grid.getCommands() + [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8edf3"))])
    for index, item in enumerate(items, 1):
        if item[3] == "待测试":
            style.add("BACKGROUND", (3, index), (3, index), colors.HexColor("#fff4e5"))
    table.setStyle(style)
    story = [Paragraph(escape(title), heading), meta, Spacer(1, 6 * mm), table, Spacer(1, 4 * mm)]
    story += [Paragraph(escape(note), body) for note in notes]
    doc.build(story)
    return buffer.getvalue()
