"""A4 factory report for a pinned snapshot with its per-row measurements and attribution."""

import math
import re
from collections import Counter
from datetime import datetime
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from app.services.report_channels import report_channels
from app.services.report_header import Header
from app.services.report_motion_summary import JOINT_FIELDS, NUMBER, metrics_from_text
from app.services.result_csv import CATALOG
from app.services.result_report_evidence import MOTIONS
from app.services.special_catalog import display_zero
from reportlab.graphics.shapes import Circle, Drawing, Line, String
from reportlab.graphics.shapes import Path as PlotPath
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

ARCHIVE_STATUS = {
    "PENDING": "待审核",
    "APPROVED": "已通过审核",
    "REJECTED": "已驳回",
    "SUPERSEDED": "已被后续提交替代",
}
BOARD_GROUPS = (
    ("主控温度、镜像、以太网与板卡标识", ("RP001", "RP002", "RP003", "RP034")),
    ("基础软件、CAN 接口与 IMU 命名", ("RP005", "RP007", "RP008")),
    ("USB 设备与电池管理接口", ("RP011", "RP012", "RP013", "RP020", "RP021")),
    (
        "串口、固件、IMU 连续性与 BMS 恢复",
        ("RP029", "RP022", "IMU_FIRMWARE", "IMU_CONTINUOUS", "BMS_RECOVERY"),
    ),
)
WIDTH = 178 * mm
TZ = ZoneInfo("Asia/Shanghai")
RULES = {
    r["case_code"] + ("/" + r["source_id"] if r["level"] == "子项" else ""): r
    for r in CATALOG["rows"]
}


@lru_cache(maxsize=1)
def report_font():
    path = Path("/usr/share/fonts/truetype/arphic/uming.ttc")
    font = TTFont("RP1Chinese", str(path)) if path.is_file() else UnicodeCIDFont("STSong-Light")
    pdfmetrics.registerFont(font)
    return font.fontName


def _text(value, size=9, *, header=False, heading=False, center=False):
    style = ParagraphStyle(
        "report",
        fontName=report_font(),
        fontSize=size,
        leading=size * 1.42,
        wordWrap="CJK",
        keepWithNext=heading,
        textColor=colors.black,
    )
    if center:
        style.alignment = TA_CENTER
    # Paragraph's XML parser must never see raw upload text or unsupported control characters.
    clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(value))
    return (Header if header else Paragraph)(escape(clean).replace("\n", "<br/>"), style)


def _table(headers, data, fractions, *, size=8.5, pad=5, caption=None):
    styles = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), pad),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
        ("LINEBELOW", (0, 0), (-1, 0), 0.85, colors.black),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.black),
    ]
    values = [[_text(c, size, header=True) for c in headers]]
    values.extend([_text(c, size) for c in line] for line in data)
    if caption:
        values.insert(0, [_text(caption, size)] + [""] * (len(headers) - 1))
        styles.append(("SPAN", (0, 0), (-1, 0)))
    return Table(
        values,
        colWidths=[WIDTH * f for f in fractions],
        style=TableStyle(styles),
        hAlign="LEFT",
        repeatRows=2 if caption else 1,
        splitInRow=1,
    )


def _section(title, subtitle=None):
    items = [_text(title, 19, heading=True), Spacer(1, 4 * mm)]
    if subtitle:
        items.extend([_text(subtitle, 9), Spacer(1, 3 * mm)])
    return items


def _numeric(x):
    return type(x) in (int, float) and abs(x) <= 1.7976931348623157e308 and math.isfinite(x)


def _num(x):
    return f"{x:.6g}" if _numeric(x) else "—"


def _time(v):
    return v.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")


def _valid_stat(stat):
    if not isinstance(stat, dict):
        return False
    counts = [stat.get(k) for k in ("valid", "missing", "observations")]
    if (
        not all(type(c) is int and 0 <= c <= 2**63 - 1 for c in counts)
        or sum(counts[:2]) != counts[2]
    ):
        return False
    numeric_fields = (
        "minimum",
        "maximum",
        "mean",
        "maximum_valid_gap_seconds",
        "maximum_age_ms",
        "first_valid_elapsed",
        "last_valid_elapsed",
    )
    if any(stat.get(k) is not None and not _numeric(stat[k]) for k in numeric_fields):
        return False
    return bool(stat["valid"]) or all(stat.get(k) is None for k in ("minimum", "maximum", "mean"))


def _trend_limits(points):
    if not isinstance(points, list) or not 0 < len(points) <= 120:
        return None
    previous_x = -1
    values = []
    for point in points:
        if not isinstance(point, list) or len(point) != 7:
            return None
        t, avg, low, high, valid, total, gap = point
        if (
            not _numeric(t)
            or t < 0
            or t <= previous_x
            or type(gap) is not bool
            or type(valid) is not int
            or type(total) is not int
            or not 0 <= valid <= total
        ):
            return None
        if valid:
            if not all(_numeric(n) for n in (avg, low, high)) or not low <= avg <= high:
                return None
            values.extend((low, high))
        elif any(n is not None for n in (avg, low, high)):
            return None
        previous_x = t
    if not values:
        return None
    return min(values), max(values)


def _chart(trend, width):
    """Plot bucket means and min/max ranges, clearing the line at gaps and empty buckets."""
    points = trend.get("points")
    bounds = _trend_limits(points)
    if bounds is None:
        return None
    y0, y1 = bounds
    x0, x1 = points[0][0], points[-1][0]
    left, bottom, height = 42, 15, 53
    span = width - left - 10
    plot = Drawing(width, height + bottom + 8)
    font = report_font()
    for y, val in (
        [(bottom, y0), (bottom + height, y1)] if y0 != y1 else [(bottom + height / 2, y0)]
    ):
        plot.add(String(left - 3, y - 2, _num(val), textAnchor="end", fontName=font, fontSize=7))
    plot.add(Line(left, bottom, left + span, bottom, strokeWidth=0.45))
    plot.add(Line(left, bottom, left, bottom + height, strokeWidth=0.45))
    for x, val, anchor in [(left, x0, "start"), (left + span, x1, "end")]:
        plot.add(String(x, 3, f"{_num(val)} s", textAnchor=anchor, fontName=font, fontSize=7))

    def y(v):
        return bottom + height * ((v - y0) / (y1 - y0) if y1 > y0 else 0.5)

    connected = False
    ranges = PlotPath(fillColor=None, strokeWidth=0.36)
    means = PlotPath(fillColor=None, strokeWidth=0.85)
    for t, avg, low, high, valid, total, gap in points:
        if gap or valid < total:
            connected = False
        if not valid:
            continue
        x = left + span * ((t - x0) / (x1 - x0) if x1 > x0 else 0.5)
        if high > low:
            ranges.moveTo(x, y(low))
            ranges.lineTo(x, y(high))
        if connected:
            means.lineTo(x, y(avg))
        else:
            means.moveTo(x, y(avg))
            plot.add(Circle(x, y(avg), 0.9, fillColor=colors.black, strokeWidth=0))
        connected = valid == total and not gap
    plot.add(ranges)
    plot.add(means)
    return plot


def _measurement(v):
    if not _numeric(v):
        return "—"
    if 0 < abs(v) < 0.001 or abs(v) >= 1e5:
        return f"{v:.2e}"
    return f"{v:.3f}".rstrip("0").rstrip(".") if v else "0"


def _measurement_table(headers, data, widths, *, groups=(), size=8.6):
    """Use repeatable headers and aligned numeric cells for printed measurements."""
    header_rows = 2 if groups else 1
    style = [
        ("FONTNAME", (0, 0), (-1, -1), report_font()),
        ("FONTNAME", (1, header_rows), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), size),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (-1, header_rows - 1), colors.HexColor("#F0F2F3")),
        ("LINEABOVE", (0, 0), (-1, 0), 0.7, colors.black),
        ("LINEBELOW", (0, header_rows - 1), (-1, header_rows - 1), 0.6, colors.black),
        ("LINEBELOW", (0, -1), (-1, -1), 0.6, colors.black),
        ("INNERGRID", (0, header_rows), (-1, -1), 0.25, colors.HexColor("#A7AEB4")),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
    ]
    if groups:
        style.append(("SPAN", (0, 0), (0, 1)))
        for index in range(len(groups)):
            style.append(("SPAN", (index * 3 + 1, 0), (index * 3 + 3, 0)))
        headers = [["关节", *[cell for group in groups for cell in (group, "", "")]], headers]
    else:
        headers = [headers]
    return Table(
        [
            *[
                [
                    (_text(cell, size, center=True) if not cell.isascii() and cell != "—" else cell)
                    for cell in row
                ]
                for row in headers
            ],
            *[
                [(_text(cell, size, center=True) if not cell.isascii() else cell) for cell in row]
                for row in data
            ],
        ],
        colWidths=[WIDTH * w for w in widths],
        style=style,
        hAlign="LEFT",
        repeatRows=header_rows,
    )


def _motion_stats(segment):
    stats = segment.get("metrics")
    if not isinstance(stats, dict):
        return {}
    if segment.get("legacy"):
        return stats
    return {key: stat for key, stat in stats.items() if len(key) <= 256 and _valid_stat(stat)}


def _unit_stat(stats, key, unit):
    stat = stats.get(key, {})
    return stat if (stat.get("unit") or "") == unit and stat.get("valid") != 0 else {}


def _motion_tables(report, segment, stats, axes):
    fields = ("minimum", "mean", "maximum")
    imu = [
        [
            f"{name} {axis.upper()}",
            unit or "无量纲",
            *[_measurement(_unit_stat(stats, f"imu.{metric}.{axis}", unit).get(f)) for f in fields],
        ]
        for metric, name, unit, components in (
            ("angular_velocity", "角速度", "rad/s", "xyz"),
            ("quaternion", "四元数", "", "wxyz"),
        )
        for axis in components
    ]
    report.extend(
        [
            Spacer(1, 3 * mm),
            _text("IMU 关键数据", 12, heading=True),
            _measurement_table(
                ["指标", "单位", "最小值", "均值", "最大值"], imu, [0.25, 0.15, 0.2, 0.2, 0.2]
            ),
            Spacer(1, 3 * mm),
            _text(f"逐关节统计（{axes} 轴）", 12, heading=True),
        ]
    )
    joints = []
    for axis in range(axes):
        values = [
            _measurement(_unit_stat(stats, f"joint.{axis}.{key}", unit).get(field))
            for key, _, unit in JOINT_FIELDS
            for field in fields
        ]
        joints.append([f"J{axis:02d}", *values])
    report.append(
        _measurement_table(
            ["", *(["最小", "均值", "最大"] * len(JOINT_FIELDS))],
            joints,
            [0.064] + [0.078] * 12,
            groups=[f"{name}（{unit}）" for _, name, unit in JOINT_FIELDS],
            size=8,
        )
    )
    if segment.get("legacy"):
        note = "数值取自归档文字摘要。"
        if segment.get("truncated"):
            note += "原摘要已截短。"
    else:
        note = f"统计来源  {segment['origin']}。"
    report.extend(
        [
            Spacer(1, 1.5 * mm),
            _text(
                note + "横线表示无可核对数值。小数最多显示三位，极小或极大值使用科学计数法。", 8.5
            ),
        ]
    )


def _sample_fraction(segment, field):
    groups = (segment.get(key) for key in ("valid_counts", "sample_counts"))
    counts = [group.get(field) if isinstance(group, dict) else None for group in groups]
    return " / ".join(str(c) if type(c) is int and c >= 0 else "—" for c in counts)


def _motion_time(value):
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is not None:
            return timestamp.astimezone(TZ).strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError):
        pass
    return value or "—"


def _motion_comparison(report, motions, rows, running_result):
    # One entry per actual fragment. Use qualified interval values from the same fragment.
    sections = [
        (key, index, segment)
        for key, segments in motions.items()
        for index, segment in enumerate(segments, 1)
    ]
    if not sections:
        return
    report.extend(
        [PageBreak(), *_section("运控测试实测对照"), _text("记录时长与采样情况", 12, heading=True)]
    )

    def name(key, index):
        return RULES[key]["test_name"] + (f" {index}" if len(motions[key]) > 1 else "")

    report.append(
        _measurement_table(
            [
                "动作",
                "记录起止（北京时间）",
                "时长（s）",
                "运动采样\n有效 / 总数",
                "健康采样\n有效 / 总数",
                "已记异常",
                "现场结论",
            ],
            [
                [
                    name(key, index),
                    "\n".join(
                        _motion_time(s["identity"].get(t)) for t in ("started_at", "ended_at")
                    ),
                    _measurement(s.get("duration_seconds")),
                    _sample_fraction(s, "motion"),
                    _sample_fraction(s, "health"),
                    _measurement(s.get("exception_count")),
                    rows[key]["verdict"],
                ]
                for key, index, s in sections
            ],
            [0.14, 0.21, 0.12, 0.15, 0.15, 0.11, 0.12],
        )
    )
    report.extend([Spacer(1, 2 * mm), _text(f"跑步子项  {running_result}。", 9)])
    if len(sections) > 8:
        return
    tracks, quality = [], []
    for key, index, segment in sections:
        label = name(key, index)
        stats = _motion_stats(segment)
        for axis in "xyz":
            values = _unit_stat(stats, f"imu.angular_velocity.{axis}", "rad/s")
            lo, mean, hi = (values.get(f) for f in ("minimum", "mean", "maximum"))
            if all(_numeric(v) for v in (lo, mean, hi)) and lo <= mean <= hi:
                tracks.append((axis.upper(), label, lo, mean, hi))
        axes = []
        for axis in "xyz":
            stat = stats.get(f"imu.angular_velocity.{axis}")
            if stat and stat.get("unit") == "rad/s":
                values = (
                    _num(stat.get("valid")),
                    _num(stat.get("missing")),
                    _measurement(stat.get("maximum_valid_gap_seconds")),
                )
                axes.append((axis.upper(), values))
        if len(axes) == 3 and len({values for _, values in axes}) == 1:
            quality.append([label, "每轴", *axes[0][1]])
        else:
            quality.extend([label, axis, *values] for axis, values in axes)
    if tracks:
        report.extend(
            [
                Spacer(1, 3 * mm),
                _text("三轴角速度范围（rad/s）", 12, heading=True),
                _text("线段两端为最小值与最大值，点为均值。各动作使用相同横轴。", 8.5),
                _interval_plot(sorted(tracks, key=lambda track: track[0])),
            ]
        )
    if quality:
        report.extend([Spacer(1, 3 * mm), _text("IMU 角速度数据连续性", 12, heading=True)])
        report.append(
            _measurement_table(
                ["动作", "分量", "有效观测", "缺失观测", "最大有效间隔（s）"],
                quality,
                [0.22, 0.12, 0.18, 0.18, 0.30],
            )
        )


def _interval_plot(tracks):
    height = 42 + 15 * len(tracks)
    plot = Drawing(WIDTH, height)
    left, right = 105, 330
    bound = max(0.001, max(max(abs(low), abs(high)) for _, _, low, _, high in tracks))
    power = 10 ** math.floor(math.log10(bound))
    # Round up to a readable scale while keeping all observed extremes inside the plot.
    bound = next(
        (power * unit for unit in (1, 2, 5, 10) if bound <= power * unit < float("inf")), bound
    )

    def x(value):
        return (left + right) / 2 + (value / bound) * (right - left) / 2

    def label(px, py, value, *, numeric=False, anchor="start"):
        plot.add(
            String(
                px,
                py,
                value,
                fontName="Helvetica" if numeric else report_font(),
                fontSize=8.5,
                textAnchor=anchor,
            )
        )

    for tick in (-bound, -bound / 2, 0, bound / 2, bound):
        plot.add(
            Line(x(tick), 4, x(tick), height - 22, strokeWidth=0.45, strokeColor=colors.lightgrey)
        )
        label(x(tick), height - 13, _measurement(tick), numeric=True, anchor="middle")
    for px, title in zip((397, 448, 499), ("最小值", "均值", "最大值"), strict=True):
        label(px, height - 13, title, anchor="end")
    for i, (axis, action, low, mean, high) in enumerate(tracks):
        y = height - 33 - i * 15
        label(4, y - 3, axis)
        label(26, y - 3, action)
        plot.add(
            Line(x(low), y, x(high), y, strokeWidth=1.05, strokeColor=colors.HexColor("#354D62"))
        )
        for value in (low, high):
            plot.add(Line(x(value), y - 2, x(value), y + 2, strokeWidth=0.7))
        plot.add(Circle(x(mean), y, 1.8, fillColor=colors.black, strokeWidth=0))
        for px, value in zip((397, 448, 499), (low, mean, high), strict=True):
            label(px, y - 3, _measurement(value), numeric=True, anchor="end")
    return plot


RUNNING = "SYS-010/running"

MOTION_CRITERION_NOTES = {
    "SYS-010": ("行走和跑步无两小时时长要求；", ""),
    "SYS-010/walking": ("本动作无两小时时长要求。", ""),
    "SYS-010/running": ("本动作无两小时时长要求。", ""),
    "SYS-011": ("，特技无两小时时长要求；", "。"),
}


def _motion_pages(report, key, segments, rows, provenance, axes):
    row = rows.get(key)
    rule = RULES[key]
    report.extend([PageBreak(), *_section(rule["test_name"] + "实测明细")])
    verdict = row["verdict"] if row else "未测试"
    report.append(_text(f"{key}    现场结论  {verdict}    {provenance(key)}", 11))
    for index, s in enumerate(segments, 1):
        if index > 1:
            report.extend([PageBreak(), *_section(rule["test_name"] + "实测明细")])
        stats = _motion_stats(s)
        if s.get("legacy"):
            report.append(
                _text(f"第 {index} 段    记录时长  {_measurement(s.get('duration_seconds'))} s")
            )
            if stats:
                _motion_tables(report, s, stats, axes)
            continue
        identity = s["identity"]
        report.extend(
            [
                Spacer(1, 5 * mm),
                _text(
                    f"片段 {index} / {len(segments)}    {identity['segment_id']}", 12, heading=True
                ),
            ]
        )
        dur = s["duration_seconds"]
        state = {"sealed": "已封存", "interrupted": "中断", "fault": "故障"}.get(
            identity["state"], identity["state"] or "未知"
        )
        duration_note = ""
        if key == "SYS-009" and _numeric(dur) and dur >= 0:
            duration_note = "（达到时长要求）" if dur >= 7200 else "（未达时长要求）"
        report.extend(
            [
                _text(
                    f"起止  {identity['started_at'] or '未知'}  至  {identity['ended_at'] or '未知'}"
                ),
                _text(
                    f"记录时长  {_num(dur)} 秒{duration_note}　状态  {state}　策略  {identity['policy'] or '未知'}　数据来源  {identity['source_kind']}"
                ),
                _text(f"原始片段 SHA256  {identity['sha256']}", 8),
            ]
        )
        duration_basis = {
            "recording_duration_seconds": "记录计时",
            "last_recorded_elapsed": "最后一条保存样本的经过秒数",
        }.get(s.get("duration_basis"), "来源未注明")
        report.append(_text("时长依据  " + duration_basis, 8))
        if s.get("bundle_id"):
            report.append(_text(f"证据包  {s['bundle_id']}", 8))
        counts = s.get("sample_counts") if isinstance(s.get("sample_counts"), dict) else {}
        valid_counts = s.get("valid_counts") if isinstance(s.get("valid_counts"), dict) else {}
        group_counts = [
            f"{group}  {_num(valid_counts.get(g))}/{_num(counts.get(g))}"
            for g, group in (("motion", "运动"), ("health", "健康"))
        ]
        report.append(
            _text(
                "有效数 / 采样数　"
                + "　".join(group_counts)
                + "　异常次数  "
                + _num(s.get("exception_count"))
                + "　事件总数  "
                + _num(s.get("event_count"))
            )
        )
        windows = s.get("exception_windows")
        events = []
        for window in windows if isinstance(windows, list) else []:
            if isinstance(window, dict) and isinstance(window.get("event"), dict):
                event = window["event"]
                brief = " · ".join(
                    str(event[f])
                    for f in ("source", "metric", "value", "message", "source_at")
                    if isinstance(event.get(f), (str, int, float))
                )
                events.append(f"{_num(window.get('elapsed_seconds'))} s　{brief or '事件信息未知'}")
        if events:
            report.append(
                _text(
                    "已保存异常窗口　"
                    + "\n".join(events)
                    + "　未保存窗口数  "
                    + _num(s.get("exception_windows_omitted")),
                    8,
                )
            )
        if stats:
            _motion_tables(report, s, stats, axes)
        available = {
            t["key"]: t
            for t in s["trends"]
            if isinstance(t, dict)
            and isinstance(t.get("key"), str)
            and t["key"] in stats
            and stats[t["key"]]["valid"]
            and t.get("unit") == stats[t["key"]].get("unit")
            and _trend_limits(t.get("points")) is not None
        }
        selected, chart_keys = report_channels(stats, available.values())
        metric_rows = []
        for k, reasons in selected.items():
            stat = stats[k]
            metric_rows.append(
                [
                    str(stat.get("label") or k)
                    + ("\n" + k if stat.get("label") and stat["label"] != k else "")
                    + (" · " + str(stat["unit"]) if stat.get("unit") else "")
                    + "\n"
                    + reasons,
                    *[
                        _num(stat.get(f)) if stat["valid"] else "—"
                        for f in ("minimum", "mean", "maximum")
                    ],
                    f"{stat['valid']} / {stat['missing']}",
                    f"{_num(stat.get('first_valid_elapsed'))} / {_num(stat.get('last_valid_elapsed'))}",
                    _num(stat.get("maximum_valid_gap_seconds")),
                    _num(stat.get("maximum_age_ms")),
                    "存样"
                    if stat.get("statistics_basis", s["statistics_basis"]) == "stored_samples"
                    else "观测"
                    if stat.get("statistics_basis", s["statistics_basis"])
                    == "collector_observations"
                    else "—",
                ]
            )
        basis = {"collector_observations": "采集端观测", "stored_samples": "已存样本"}.get(
            s["statistics_basis"], "未注明"
        )
        report.extend(
            [
                Spacer(1, 3 * mm),
                _text(
                    f"关键数据统计    来源  {s['origin']}    统计口径  {basis}", 11, heading=True
                ),
            ]
        )
        segment_caption = (
            f"{rule['test_name']}  ·  {key}  ·  片段 {identity['segment_id']}  ·  {provenance(key)}"
        )
        if metric_rows:
            all_missing = sum(stat["valid"] == 0 for stat in stats.values())
            total_valid = sum(stat["valid"] for stat in stats.values())
            total_missing = sum(stat["missing"] for stat in stats.values())
            report.append(
                _text(
                    f"共 {len(stats)} 个统计通道，全部缺失 {all_missing} 个；跨通道有效 / 缺失观测 {total_valid} / {total_missing}。"
                    f"正文列 {len(metric_rows)} 项，优先电池、原始姿态与全轴最不利指标，同分按通道自然顺序。完整统计见{s['origin']}。",
                    8,
                )
            )
            report.append(
                _table(
                    [
                        "指标 / 单位",
                        "最小",
                        "均值",
                        "最大",
                        "有效 / 缺失",
                        "首 / 末有效(s)",
                        "最大间隔(s)",
                        "最大年龄(ms)",
                        "口径",
                    ],
                    metric_rows,
                    [0.255, 0.089, 0.089, 0.089, 0.102, 0.115, 0.097, 0.101, 0.063],
                    size=8,
                    pad=3,
                    caption=segment_caption,
                )
            )
        else:
            report.append(_text("无可核对的指标统计。"))
        panels = []
        for channel in chart_keys:
            trend = available[channel]
            name = str(trend.get("label") or channel)[:256]
            unit = trend.get("unit")
            panels.append(
                [
                    _text(f"{name}  ({unit})" if unit else name, 8),
                    _text(channel, 7),
                    _chart(trend, WIDTH / 2 - 10),
                ]
            )
        if not panels:
            report.append(_text("趋势未知：未提供可核对的有效时间桶。"))
            continue
        report.extend(
            [
                Spacer(1, 4 * mm),
                _text("低频趋势", 12, heading=True),
                _text(
                    "横轴为片段内秒数，纵轴单位随通道列示。折线与孤立点表示桶均值，竖线表示桶内最小至最大值。断流或缺失处断线。",
                    9,
                ),
            ]
        )
        panels += [None] * (len(panels) % 2)
        report.append(
            Table(
                [[_text(segment_caption, 8), None]]
                + [panels[i : i + 2] for i in range(0, len(panels), 2)],
                repeatRows=1,
                colWidths=[WIDTH / 2] * 2,
                hAlign="LEFT",
                style=[
                    ("SPAN", (0, 0), (-1, 0)),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.4, colors.black),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ],
            )
        )


MOTOR_FIRMWARE = re.compile(
    r"(can\d+)/(\d+)：型号 (\d+)；FW ([\w.-]+)；HW ([\w.-]+)；协议 ([\w.-]+)。"
)
MOTOR_RANGE = re.compile(
    rf"(KP|KD|POS|SPD|TOR) 实际 ({NUMBER}) ～ ({NUMBER})，期望 ({NUMBER}) ～ ({NUMBER})(?: rad/s| rad| N·m)?"
)


def _motor_firmware(text):
    readouts, notes = [], []
    for line in text.splitlines():
        match = MOTOR_FIRMWARE.fullmatch(line)
        if match:
            readouts.append(match.groups())
        else:
            notes.append(line)
    return sorted(readouts, key=lambda row: (int(row[0][3:]), int(row[1]))), notes


def _motor_ranges(text):
    readouts, notes, differences = [], [], []
    for line in text.splitlines():
        if not (match := MOTOR_FIRMWARE.match(line)):
            notes.append(line)
            continue
        bus, motor_id, model, *_ = match.groups()
        address = f"{bus}/{motor_id}"
        tail = line[match.end() :].strip()
        if not tail.startswith("回执量程："):
            notes.append(line)
            continue
        ranges = {}
        for field, low, high, expected_low, expected_high in MOTOR_RANGE.findall(tail):
            ranges[field] = f"{low} ~ {high}"
            if (low, high) != (expected_low, expected_high):
                differences.append(
                    f"{address}　{field} 实际 {low} ~ {high}，期望 {expected_low} ~ {expected_high}"
                )
        timeout = re.search(r"CAN_TIMEOUT (" + NUMBER + r") ms（只读记录，未判定合规）。", tail)
        readouts.append(
            [
                address,
                model,
                *(ranges.get(key, "—") for key in ("KP", "KD", "POS", "SPD", "TOR")),
                timeout[1] if timeout else "—",
            ]
        )
        remaining = MOTOR_RANGE.sub("", tail).removeprefix("回执量程：")
        if timeout:
            remaining = remaining.replace(timeout[0], "")
        remaining = re.sub(r"^[；。\s]*", "", remaining)
        remaining = remaining.replace("KP/KD/POS/SPD/TOR一致。", "").strip()
        if remaining:
            notes.append(address + "　" + remaining)
    return readouts, [*notes, *differences]


def _motor_page(report, key, title, verdict, measured, criterion, remarks=""):
    # PDF is a readable projection. Avoid unbounded ReportLab layout for very long text.
    def section(value, label):
        if len(value) <= 16000 and value.count("\n") <= 300:
            return value
        return f"{label}共 {len(value)} 字符，正文省略长文本。请按归档编号下载 17 列 CSV 原件查看全文。"

    criterion = section(criterion, "通过标准")
    remarks = section(remarks, "备注")
    if "摘要已截短" in measured:
        remarks = "历史摘要已截短，缺失部分须补传同次测试原件。\n" + remarks
    if len(measured) > 16000 or measured.count("\n") > 300:
        # Keep the motor table for genuine long receipts. Unstructured text stays in the CSV.
        remarks = (
            f"实测共 {len(measured)} 字符，正文仅列电机明细。完整文本请下载对应 17 列 CSV 原件。\n"
            + remarks
        )
        details = []
        for line in measured.splitlines():
            if re.match(r"^can\d{1,2}/\d{1,3}(?:：| )", line):
                details.append(line)
        measured = "\n".join(details) or "长文本详见 CSV 原件。"

    if key == "SYS-003":
        motors, notes = _motor_firmware(measured)
        headers = ["总线", "电机 ID", "型号", "固件版本 FW", "硬件版本 HW", "协议版本"]
        widths = [0.17, 0.15, 0.14, 0.18, 0.18, 0.18]
    else:
        motors, notes = _motor_ranges(measured)
        headers = [
            "总线 / ID",
            "型号",
            "KP",
            "KD",
            "POS\nrad",
            "SPD\nrad/s",
            "TOR\nN·m",
            "超时\nms",
        ]
        widths = [0.14, 0.08, 0.12, 0.10, 0.15, 0.14, 0.15, 0.12]
    report.extend(
        [
            PageBreak(),
            *_section(title, f"{key}    现场结论  {verdict}"),
            _text("测试标准", 11, heading=True),
            _text(criterion, 9),
        ]
    )
    report.extend([Spacer(1, 3 * mm), _text("回执明细", 11, heading=True)])
    if motors:
        report.append(_measurement_table(headers, motors, widths))
        if key == "SYS-004":
            report.append(_text("表中列回执实际范围，横线表示缺值。CAN_TIMEOUT 为只读值。", 8.5))
    if remarks:
        notes.append("备注 · " + remarks)
    if notes:
        report.extend([Spacer(1, 1.5 * mm), _text("\n".join(notes), 8.5)])


def render_report(
    snapshot,
    rows,
    motions=None,
    history=None,
    *,
    uploader=None,
    include_approval=True,
    running_test_enabled=False,
):
    stream = BytesIO()
    doc = SimpleDocTemplate(
        stream,
        pagesize=A4,
        title="RP1 整机出厂测试报告",
        author="RP1 量产测试系统",
        leftMargin=16 * mm - 6,
        rightMargin=16 * mm - 6,
        topMargin=17 * mm,
        bottomMargin=16 * mm,
    )
    from app.services.deploy_revision import csv_display

    motions, history = dict(motions or {}), history or {}
    rows = {r["row_key"]: r for r in rows}
    robot, sn, model = (snapshot[k] for k in ("robot_id", "serial_number", "model"))
    kind = "模拟数据 simulated" if snapshot["source_kind"] == "simulated" else "实机来源"
    approval = ARCHIVE_STATUS[snapshot["status"]] if include_approval else None
    origins = {}
    for r in rows.values():
        origins.setdefault(r["source_archive_id"], r)
    tags = {aid: f"归档 {i}" for i, aid in enumerate(origins, 1)}

    def provenance(k):
        return tags[rows[k]["source_archive_id"]] if k in rows else "无上传记录"

    def applicable(k):
        return (model, k) not in {("24轴", "SYS-013"), ("28轴", "SYS-011")}

    motion_remainders = {}
    for key in MOTIONS:
        if applicable(key) and key in rows and not motions.get(key):
            legacy, remainder = metrics_from_text(rows[key]["actual_result"] or "")
            if legacy:
                motions[key] = legacy
                motion_remainders[key] = remainder

    running = rows.get(RUNNING, {})
    running_deferred = (
        not running_test_enabled
        and running.get("verdict", "未测试") == "未测试"
        and not motions.get(RUNNING)
        and not (running.get("started_at") or running.get("ended_at"))
    )

    motion_parent = rows.get("SYS-010", {})
    walking = rows.get("SYS-010/walking", {})
    parent_passes_current_scope = (
        motion_parent.get("verdict") == "待复核"
        and (running_deferred or running.get("verdict") == "不适用")
        and walking.get("verdict") == "通过"
        and motion_parent.get("source_archive_id") == walking.get("source_archive_id")
        and "按已测子项提交，组合项保留待复核。" in (motion_parent.get("notes") or "")
    )

    def result(k):
        if k == "SYS-010" and parent_passes_current_scope:
            return "通过"
        if k == RUNNING and running_deferred:
            return "不适用"
        return rows[k]["verdict"] if k in rows else ("未测试" if applicable(k) else "不适用")

    def measured(k):
        r = rows.get(k)
        if k == RUNNING and running_deferred:
            if r and r["actual_result"]:
                return "跑步测试暂未启用。原归档备注：" + r["actual_result"]
            return "跑步测试暂未启用。"
        if k in motions:
            summary = "记录时长、采样和逐关节统计见运控实测明细。"
            remainder = motion_remainders.get(k)
            if k in motion_remainders:
                return "\n".join(filter(None, (summary, remainder)))
            # Structured segments carry the measurements. Keep any separately written observations.
            text = (r.get("actual_result") or "") if r else ""
            legacy, remainder = metrics_from_text(text)
            return "\n".join(filter(None, (summary, remainder if legacy else text)))
        if k == "SYS-010":
            text = (r.get("actual_result") or "") if r else ""
            if result(RUNNING) == "不适用":
                text = text.replace("跑步 未测试", "跑步 不适用", 1)
            if parent_passes_current_scope:
                text = "按本阶段检验范围汇总：行走通过，跑步不适用。原归档父项为待复核。\n" + text
            if motions.get("SYS-010/walking"):
                # The parent row may embed the same legacy measurements as the child row.
                source = text.replace("父项记录：行走：第", "父项记录见行走明细。\n第", 1)
                details, remainder = metrics_from_text(source)
                if details:
                    return remainder
            if text:
                return text
        return (r["actual_result"] or "未提供") if r else "无上传记录"

    def standard(k):
        if k == RUNNING and running_deferred:
            return "本阶段跑步测试暂未启用，当前检验范围不含该子项。"
        value = (
            rows[k]["criterion"] if k in rows and rows[k]["criterion"] else RULES[k]["criterion"]
        )
        if k in MOTION_CRITERION_NOTES:
            old, new = MOTION_CRITERION_NOTES[k]
            value = value.replace(old, new, 1).lstrip()
        return value

    def label(k):
        if k == "SYS-006" and k in rows and rows[k].get("test_name"):
            return display_zero(rows[k]["test_name"])
        return RULES[k]["test_name"]

    project_keys = [k for k in RULES if "/" not in k]
    applicable_projects = [k for k in project_keys if applicable(k)]
    required = [k for k in RULES if applicable(k) and (k != RUNNING or result(k) != "不适用")]
    counts = Counter(result(k) for k in required)
    overall = (
        "有不通过项"
        if counts["不通过"]
        else "有中断项"
        if counts["中断"]
        else "待补测或复核"
        if counts["未测试"] and counts["待复核"]
        else "待补测"
        if counts["未测试"]
        else "全部通过"
        if counts["通过"] == len(required)
        else "待复核"
    )
    conflicts = [
        parent
        for parent in ("SYS-001", "SYS-010")
        if result(parent) == "通过"
        and any(result(k) != "通过" for k in required if k.startswith(parent + "/"))
    ]
    board = [k for k in RULES if k.startswith("SYS-001/")]
    headline = f"适用项目 {len(applicable_projects)} 项　基础自检 {sum(result(k) == '通过' for k in board)}/17 通过"
    report = [
        Spacer(1, 3 * mm),
        _text("RP1 整机出厂测试报告", 24, heading=True),
        Spacer(1, 3 * mm),
        _text(
            f"机器人  {robot}　　机型  RP1 · {model}　　编制依据日期  {_time(snapshot['submitted_at'])[:10]}",
            11,
        ),
        _text(f"样品 SN  {sn}　　{kind}" + (f"　　归档审批  {approval}" if approval else ""), 10),
        _text("roboparty_deploy 提交号　" + csv_display(rows.values(), snapshot.get("id")), 10),
        _text(
            f"报告上传人  {uploader or '未知'}　　工位  {snapshot.get('source_id') or '未知'}　　"
            f"上传时间  {_time(snapshot['submitted_at'])}（北京时间）",
            9.4,
        ),
        _text(f"快照 V{snapshot.get('revision') or '—'}　{snapshot.get('id') or '—'}", 8.5),
        Spacer(1, 5 * mm),
    ]
    conclusion = Table(
        [[_text("测试结论", 11), _text(overall, 13), _text(headline, 10)]],
        colWidths=[WIDTH * 0.16, WIDTH * 0.25, WIDTH * 0.59],
        hAlign="LEFT",
        style=[
            ("BOX", (0, 0), (-1, -1), 0.85, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 9),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
        ],
    )
    report.extend([conclusion, Spacer(1, 4 * mm), _text("逐项测试结果", 15, heading=True)])
    project_counts = Counter(result(k) for k in applicable_projects)
    report.append(
        _text(
            "按整机项目统计　"
            + "　".join(
                f"{state} {project_counts[state]} 项"
                for state in ("通过", "待复核", "不通过", "中断", "未测试")
                if project_counts[state] or state == "通过"
            ),
            10,
        )
    )
    cover = []
    for k in project_keys:
        for sub in ("SYS-010/walking", "SYS-010/running") if k == "SYS-010" else (k,):
            cover.append([RULES[k]["category"], k, label(sub), result(sub)])
    report.append(
        _table(
            ["类别", "编号", "测试项目", "现场结论"], cover, [0.14, 0.18, 0.43, 0.25], size=9, pad=4
        )
    )
    report.extend(
        [
            Spacer(1, 3 * mm),
            _text(
                "行走与跑步分别记录，合计为 SYS-010 一项。24轴适用 UFO，28轴适用灵巧手。未测试与缺项保留。",
                8.5,
            ),
        ]
    )
    if conflicts:
        report.append(
            _text(
                "父子项结论待核实："
                + "、".join(conflicts)
                + " 原父项填写通过，相关子项仍有缺测或其他结论。",
                9,
            )
        )
    for i, (topic, ids) in enumerate(BOARD_GROUPS, 1):
        report.extend([PageBreak(), *_section(f"基础自检明细（{i}/{len(BOARD_GROUPS)}）", topic)])
        board_rows = []
        for sid in ids:
            k = "SYS-001/" + sid
            prior = history.get(k)
            earlier = "—"
            if prior:
                earlier = f"{prior['verdict']} · {_time(prior['submitted_at'])}\n{prior['actual_result']}\n归档 {prior['archive_id']}"
            board_rows.append(
                [
                    sid + "\n" + label(k) + "\n" + result(k),
                    measured(k) + ("\n" + provenance(k) if len(origins) > 1 else ""),
                    earlier,
                    standard(k),
                ]
            )
        if not any("SYS-001/" + sid in history for sid in ids):
            report.append(
                _table(
                    ["项目 / 现场结论", "本次实测", "测试标准"],
                    [[item[0], item[1], item[3]] for item in board_rows],
                    [0.20, 0.46, 0.34],
                )
            )
            continue
        report.append(
            _table(
                ["项目 / 现场结论", "本次实测", "历史上传对照", "测试标准"],
                board_rows,
                [0.2, 0.31, 0.22, 0.27],
            )
        )
    for section, keys in (
        ("主控与标定测试", [k for k in project_keys if RULES[k]["category"] in {"主控", "标定"}]),
        ("功能与运控测试", [k for k in RULES if RULES[k]["category"] in {"功能", "运控"}]),
    ):
        report.extend([PageBreak(), *_section(section)])
        data = [
            [
                k + "\n" + label(k) + "\n" + result(k),
                measured(k) + ("\n" + provenance(k) if len(origins) > 1 else ""),
                standard(k),
            ]
            for k in keys
            if k not in {"SYS-003", "SYS-004"}
        ]
        report.append(
            _table(["项目 / 现场结论", "实际测试结果", "测试标准"], data, [0.22, 0.47, 0.31])
        )
        for motor in ("SYS-003", "SYS-004"):
            if motor in keys:
                _motor_page(
                    report,
                    motor,
                    label(motor),
                    result(motor),
                    measured(motor),
                    (rows.get(motor) or {}).get("criterion") or "未记录",
                    (rows.get(motor) or {}).get("notes") or "",
                )
    all_motion = {
        key: motions[key] for key in MOTIONS if applicable(key) and motions.get(key) and key in rows
    }
    _motion_comparison(report, all_motion, rows, result(RUNNING))
    axes = 28 if model == "28轴" else 24
    for key, segments in all_motion.items():
        _motion_pages(report, key, segments, rows, provenance, axes)
    if len(origins) > 1:
        report.extend([Spacer(1, 3 * mm), _text("合并结果的归档版本", 10, heading=True)])
        for aid, row in origins.items():
            report.append(
                _text(f"{tags[aid]}　{aid}　工位 {row['station']}　{_time(row['submitted_at'])}", 8)
            )

    if history.get("specials"):
        from app.services.special_pdf import append_pages

        append_pages(report, history["specials"])

    def page(canvas, page_doc):
        w, h = A4
        x = 16 * mm
        canvas.setStrokeColor(colors.black)
        canvas.setLineWidth(0.6)
        canvas.line(x, h - 14 * mm, w - x, h - 14 * mm)
        canvas.line(x, 13 * mm, w - x, 13 * mm)
        canvas.setFont(report_font(), 8.5)
        canvas.drawRightString(w - x, h - 11 * mm, robot)
        canvas.drawString(x, 8.3 * mm, kind)
        canvas.drawCentredString(w / 2, 8.3 * mm, f"RP1 整机出厂测试报告  ·  第 {page_doc.page} 页")

    doc.build(report, onFirstPage=page, onLaterPages=page)
    return stream.getvalue()
