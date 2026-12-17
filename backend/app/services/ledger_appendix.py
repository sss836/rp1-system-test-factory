"""Read-only appendix to a frozen ledger submission. Does not change the verdict."""

import json
import math
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.graphics.shapes import Circle, Drawing, Line, String
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Image, PageBreak, Paragraph, Spacer

from app.services.ledger_backup import content


def number(x):
    return isinstance(x, (int, float)) and math.isfinite(x)


def fmt(value):
    return f"{value:.4g}" if number(value) else "缺失"


def graph(series, width, font):
    points = series["points"]
    valid = [p for p in points if len(p) >= 7 and number(p[0]) and number(p[1])]
    if not valid:
        return
    lo = min(p[1] for p in valid)
    hi = max(p[1] for p in valid)
    end = max(p[0] for p in valid)
    drawing = Drawing(width, 86)
    for y, v in [(18, lo), (73, hi)]:
        drawing.add(String(0, y - 2, fmt(v), fontName=font, fontSize=8))
        drawing.add(Line(49, y, width, y, strokeColor=colors.HexColor("#d7dfeb")))
    drawing.add(String(49, 3, "0 s", fontName=font, fontSize=8))
    drawing.add(String(width - 52, 3, fmt(end) + " s", fontName=font, fontSize=8))
    last = None
    for p in points:
        if len(p) < 7 or not number(p[0]) or not number(p[1]):
            last = None
            continue
        xy = (
            49 + (width - 49) * p[0] / (end or 1),
            18 + 55 * (p[1] - lo) / (hi - lo or 1),
        )
        ink = colors.HexColor("#1467b3")
        if last and not p[6]:
            drawing.add(Line(*last, *xy, strokeColor=ink, strokeWidth=1))
        else:
            drawing.add(Circle(*xy, 1, fillColor=ink, strokeColor=ink))
        last = xy
    return drawing


def appendix(context, font, width):
    data = context["backup"]
    body = ParagraphStyle(
        "measurement",
        fontName=font,
        fontSize=9,
        leading=14,
        spaceAfter=4,
        wordWrap="CJK",
    )
    title = ParagraphStyle(
        "subtitle",
        parent=body,
        fontSize=13,
        leading=20,
        textColor=colors.HexColor("#193c62"),
    )
    story = [PageBreak()]

    def add(text, style=body):
        clean = "".join(ch for ch in str(text) if ord(ch) >= 32 or ch == "\n")
        story.append(Paragraph(escape(clean).replace("\n", "<br/>"), style))

    add("本轮测试与复测记录", title)
    add("按工位保留历史实测。项目结论以报告首页为准。未记录的读数及时间不作推断。")
    for problem in data["missing"]:
        add("待补传 · " + problem)
    for row in data["rows"]:
        add(row["row_key"] + "  " + row["test_name"], title)
        add(
            " · ".join(
                [
                    row["station"],
                    row["operator"] or "测试人未填",
                    row["started_at"] or "开始时间缺失",
                    row["ended_at"] or "结束时间缺失",
                    row["verdict"] or "未测试",
                ]
            )
        )
        add(row["actual_result"] or "实测数据缺失")
        if row["notes"]:
            add(row["notes"])
    for f in data["files"]:
        cid = context["cycle_id"]
        if f["kind"] == "attachment":
            add("附件 · " + f["name"] + " · " + f["station"], title)
            add("SHA256 " + f["sha256"])
            if f["size"] <= 16 * 1024**2:
                raw = content(cid, f)
                if raw.startswith((b"\x89PNG", b"\xff\xd8\xff")):
                    from PIL import Image as Raster

                    try:
                        with Raster.open(
                            BytesIO(raw), formats=("PNG", "JPEG")
                        ) as image:
                            if image.width * image.height > 16000000:
                                raise ValueError
                            image.thumbnail((1280, 960))
                            buf = BytesIO()
                            image.convert("RGB").save(buf, format="JPEG", quality=88)
                            buf.seek(0)
                            story.append(
                                Image(buf, width=width, height=345, kind="proportional")
                            )
                    except (ValueError, OSError, Raster.DecompressionBombError):
                        add("截图预览不可用，请查看原件。")
            continue
        report = json.loads(content(cid, f))
        story.append(PageBreak())
        add("运动实测 · " + str(report["test_type"]) + " · " + f["station"], title)
        add(
            f"{report['started_at']} / {report['state']} · 时长 {fmt(report.get('duration_seconds'))} s · 事件 {report.get('event_count', 0)}"
        )
        if report.get("fault"):
            add(report["fault"])
        for e in report.get("events", []):
            add(str(e["at"]) + "  " + json.dumps(e["detail"], ensure_ascii=False))
        add("曲线为分段均值，采集中断处断开。最小、均值、最大值取自完整统计。")
        for series in report.get("trends", []):
            stats = report.get("metrics", {}).get(series["key"], {})
            add(
                f"{series.get('label') or series['key']}  {series.get('unit') or ''}    "
                + "  /  ".join(
                    fmt(stats.get(k)) for k in ("minimum", "mean", "maximum")
                )
                + f"   缺失 {stats.get('missing', '未知')}"
            )
            plot = graph(series, width, font)
            if plot:
                story.extend([plot, Spacer(1, 7)])
            else:
                add("曲线缺失")
    return story
