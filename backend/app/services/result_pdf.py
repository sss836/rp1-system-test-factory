"""Render the pinned manufacturing snapshot, with provenance for every submitted row."""

from collections import Counter, defaultdict
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from app.services.result_csv import CATALOG
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

ARCHIVE_STATUS = {
    "PENDING": "待审核",
    "APPROVED": "已通过审核",
    "REJECTED": "已驳回",
    "SUPERSEDED": "已被后续提交替代",
}


@lru_cache(maxsize=1)
def report_font():
    # Embedded in the production container. CID provides a Chinese text fallback for source installs.
    path = Path("/usr/share/fonts/truetype/arphic/uming.ttc")
    font = TTFont("RP1Chinese", str(path)) if path.is_file() else UnicodeCIDFont("STSong-Light")
    pdfmetrics.registerFont(font)
    return font.fontName


def render_report(snapshot, rows):
    stream = BytesIO()
    doc = SimpleDocTemplate(
        stream,
        pagesize=A4,
        title="RP1 整机测试报告",
        author="RP1 量产测试系统",
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=22 * mm,
        bottomMargin=18 * mm,
    )
    font = report_font()
    base = ParagraphStyle(
        "body",
        fontName=font,
        fontSize=10,
        leading=15,
        wordWrap="CJK",
        textColor=colors.black,
        spaceAfter=3,
    )
    heading = ParagraphStyle(
        "heading",
        parent=base,
        fontSize=14,
        leading=20,
        keepWithNext=1,
        spaceBefore=8,
        textColor=colors.black,
    )
    title = ParagraphStyle("title", parent=heading, fontSize=23, leading=32)
    note = ParagraphStyle(
        "note", parent=base, fontSize=9, leading=13, textColor=colors.black
    )

    def line(value, style=base):
        return Paragraph(escape(str(value)).replace("\n", "<br/>"), style)

    sn = snapshot["serial_number"]
    kind = "模拟数据 simulated" if snapshot["source_kind"] == "simulated" else "实机来源"
    report = [
        line("整机测试报告", title),
        line(f"{sn}  ·  {snapshot['robot_id']}  ·  {snapshot['model']}  ·  {kind}"),
        line(f"报告归档 {snapshot['id']}   {ARCHIVE_STATUS[snapshot['status']]}", note),
    ]
    by_key = defaultdict(list)
    for row in rows:
        by_key[row["row_key"]].append(row)
    counts = Counter(r["verdict"] for r in rows if r["level"] == "项目")
    if counts:
        report.append(
            line("项目结论    " + "    ".join(f"{v} {n}" for v, n in counts.items()), note)
        )
    report.append(Spacer(1, 3 * mm))
    missing = []
    for rule in CATALOG["rows"]:
        code = rule["case_code"]
        key = code + ("/" + rule["source_id"] if rule["level"] == "子项" else "")
        if key not in by_key:
            missing.append(f"{key}  {rule['test_name']}")
            continue
        for row in by_key[key]:
            report.append(line(f"{key}  ·  {row['test_name']}  ·  {row['verdict']}", heading))
            for field, label in (
                ("actual_result", "实际结果"),
                ("criterion", "通过标准"),
                ("notes", "备注"),
            ):
                if row[field]:
                    report.append(line(label + "    " + row[field]))
            cells = row["cells"]
            report.append(
                line(
                    f"测试人员 {row['operator'] or '未填写'}    开始 {cells[10] or '未填写'}"
                    f"    结束 {cells[11] or '未填写'}",
                    note,
                )
            )
            submitted = (
                row["submitted_at"]
                .astimezone(ZoneInfo("Asia/Shanghai"))
                .isoformat(timespec="seconds")
            )
            report.extend(
                [
                    line(
                        f"上传人 {row['submitter_name']}    工位 {row['station']}    上传 {submitted}",
                        note,
                    ),
                    line(f"来源归档 {row['source_archive_id']}    记录 {row['record_id']}", note),
                ]
            )
    if missing:
        report.extend([line("尚无上传记录", heading), line("\n".join(missing), note)])

    def page(canvas, page_doc):
        canvas.setFont(font, 9)
        canvas.setFillColor(colors.black)
        canvas.drawString(21 * mm, A4[1] - 13 * mm, f"RP1 量产测试系统   /   {kind}")
        canvas.drawRightString(A4[0] - 21 * mm, 10 * mm, f"第 {page_doc.page} 页")

    doc.build(report, onFirstPage=page, onLaterPages=page)
    return stream.getvalue()
