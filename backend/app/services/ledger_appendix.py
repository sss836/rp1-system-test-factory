"""Read-only appendix to a frozen ledger submission. Does not change the verdict."""

import json
import math
import re
from xml.sax.saxutils import escape

from app.services.ledger_backup import content
from reportlab.graphics.shapes import Circle, Drawing, Line, String
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import PageBreak, Paragraph, Spacer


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


def channel(key, unit, ordinal):
    """Render only typed channel identifiers and units, never an uploaded label."""
    pattern = (
        r"(?:battery\.(?:voltage|current|soc|temperature|power_enabled|rail48_enabled|rail5_enabled|protection)"
        r"|joint\.[0-9]{1,3}\.(?:position|velocity|torque|policy_target|tracking_rms|motor_temperature|voltage|mos_temperature|fault_code)"
        r"|imu\.(?:quaternion|angular_velocity|linear_acceleration)\.[wxyz]"
        r"|host\.(?:thermal\.[0-9]{1,3}(?:\.temperature)?|cpu\.(?:[0-9]+\.)?percent|memory\.percent|uptime))"
    )
    label = key if re.fullmatch(pattern, key) else f"测量通道 {ordinal}"
    return label + (
        "  " + unit
        if unit in ("V", "A", "%", "°C", "rad", "rad/s", "m/s²", "s", "0/1", "单位待核")
        else ""
    )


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
    add("以下为历史测量记录。项目结论以报告首页为准。")
    if data["missing"]:
        add(f"待补传资料共 {len(data['missing'])} 项")
    names = {r["row_key"]: r["name"] for r in context["report_rows"]}
    # Backups are internal evidence. Do not publish free text, attachment previews or events.
    for row in data["rows"]:
        key = row["row_key"]
        if key not in names:
            continue
        verdict = {
            "通过": "通过",
            "不通过": "需复测",
            "中断": "需复测",
            "不适用": "通过（不适用）",
            "未测试": "未测试",
        }.get(row["verdict"], "待复核")
        add(f"{key}　{names[key]}　{verdict}")
    for f in data["files"]:
        if f["kind"] == "attachment":
            continue
        report = json.loads(content(context["cycle_id"], f))
        story.append(PageBreak())
        motion = report.get("test_type")
        add(
            "运动实测"
            + (" · " + motion if motion in ("standing", "walking", "running", "stunt") else ""),
            title,
        )
        add(f"时长 {fmt(report.get('duration_seconds'))} s")
        add("曲线为分段均值，采集中断处断开。最小、均值、最大值取自完整统计。")
        for ordinal, series in enumerate(report.get("trends", []), 1):
            stats = report.get("metrics", {}).get(series["key"], {})
            add(
                channel(series["key"], series.get("unit"), ordinal)
                + "    "
                + "  /  ".join(fmt(stats.get(k)) for k in ("minimum", "mean", "maximum"))
                + f"   缺失 {fmt(stats.get('missing'))}"
            )
            plot = graph(series, width, font)
            if plot:
                story.extend([plot, Spacer(1, 7)])
            else:
                add("曲线缺失")
    return story
