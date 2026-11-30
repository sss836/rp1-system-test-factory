"""A4 factory report for a pinned snapshot with its per-row measurements and attribution."""

import math
import re
from collections import Counter
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from app.services.report_channels import report_channels
from app.services.result_csv import CATALOG
from app.services.result_report_evidence import MOTIONS
from reportlab.graphics.shapes import Circle, Drawing, Line, String
from reportlab.graphics.shapes import Path as PlotPath
from reportlab.lib import colors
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
    ("主控、镜像与通信接口", ("RP001", "RP002", "RP003", "RP005", "RP007", "RP008")),
    ("USB 与电池管理", ("RP011", "RP012", "RP013", "RP020", "RP021", "RP022")),
    (
        "串口、主板、IMU 与 BMS 恢复",
        ("RP029", "RP034", "IMU_CONTINUOUS", "IMU_FIRMWARE", "BMS_RECOVERY"),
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


def _text(value, size=9, *, heading=False):
    style = ParagraphStyle(
        "report",
        fontName=report_font(),
        fontSize=size,
        leading=size * 1.42,
        wordWrap="CJK",
        keepWithNext=heading,
        textColor=colors.black,
    )
    # Paragraph's XML parser must never see raw upload text or unsupported control characters.
    clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(value))
    return Paragraph(escape(clean).replace("\n", "<br/>"), style)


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
    values = [[_text(c, size) for c in line] for line in (headers, *data)]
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


def _motion_pages(report, key, segments, rows, provenance):
    row = rows.get(key)
    rule = RULES[key]
    report.extend([PageBreak(), *_section("运控记录 · " + rule["test_name"])])
    verdict = row["verdict"] if row else "未测试"
    report.append(_text(f"{key}    现场结论  {verdict}    {provenance(key)}", 11))
    if key == "SYS-009":
        report.append(_text("站立记录时长要求 ≥7200 秒。时长与现场性能结论分别记录。"))
    else:
        report.append(_text("本项目无两小时时长门槛，动作表现由现场人员评定。"))
    for index, s in enumerate(segments, 1):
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
        stats = s["metrics"] if isinstance(s["metrics"], dict) else {}
        stats = {k: stat for k, stat in stats.items() if len(k) <= 256 and _valid_stat(stat)}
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


def render_report(snapshot, rows, motions=None, history=None):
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
    motions, history = motions or {}, history or {}
    rows = {r["row_key"]: r for r in rows}
    robot, sn, model = (snapshot[k] for k in ("robot_id", "serial_number", "model"))
    kind = "模拟数据 simulated" if snapshot["source_kind"] == "simulated" else "实机来源"
    origins = {}
    for r in rows.values():
        origins.setdefault(r["source_archive_id"], r)
    tags = {aid: f"归档 {i}" for i, aid in enumerate(origins, 1)}

    def provenance(k):
        return tags[rows[k]["source_archive_id"]] if k in rows else "无上传记录"

    def applicable(k):
        return (model, k) not in {("24轴", "SYS-013"), ("28轴", "SYS-011")}

    def result(k):
        return rows[k]["verdict"] if k in rows else ("未测试" if applicable(k) else "不适用")

    def measured(k):
        r = rows.get(k)
        return (r["actual_result"] or "未提供") if r else "无上传记录"

    def standard(k):
        return rows[k]["criterion"] if k in rows and rows[k]["criterion"] else RULES[k]["criterion"]

    def label(k):
        return RULES[k]["test_name"]

    project_keys = [k for k in RULES if "/" not in k]
    applicable_projects = [k for k in project_keys if applicable(k)]
    required = [k for k in RULES if applicable(k)]
    counts = Counter(result(k) for k in required)
    overall = (
        "有不通过项"
        if counts["不通过"]
        else "有中断项"
        if counts["中断"]
        else "全部通过"
        if counts["通过"] == len(required)
        else "待补测或复核"
    )
    conflicts = [
        parent
        for parent in ("SYS-001", "SYS-010")
        if result(parent) == "通过"
        and any(result(k) != "通过" for k in RULES if k.startswith(parent + "/"))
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
        _text(f"样品 SN  {sn}　　{kind}　　归档审批  {ARCHIVE_STATUS[snapshot['status']]}", 10),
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
                "行走与跑步分别记录，合计为 SYS-010 一项。24轴适用 UFO，28轴适用灵巧手。未测试与缺项保留，审批状态单独列示。",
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
        report.extend([PageBreak(), *_section(f"基础自检明细（{i}/3）", topic)])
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
                    measured(k) + "\n" + provenance(k),
                    earlier,
                    standard(k),
                ]
            )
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
                measured(k) + "\n" + provenance(k),
                standard(k),
            ]
            for k in keys
        ]
        report.append(
            _table(["项目 / 现场结论", "实际测试结果", "测试标准"], data, [0.22, 0.47, 0.31])
        )
    unavailable = [label(k) for k in MOTIONS if applicable(k) and not motions.get(k)]
    if unavailable:
        report.extend(
            [
                Spacer(1, 3 * mm),
                _text(
                    "、".join(unavailable)
                    + "：本行没有可核对的采集片段，记录时长、指标统计和趋势均未知。"
                ),
            ]
        )
    for k in MOTIONS:
        if applicable(k) and motions.get(k):
            _motion_pages(report, k, motions[k], rows, provenance)
    report.extend(
        [
            PageBreak(),
            *_section(
                "报告来源与上传记录",
                f"当前快照  {snapshot['id']}  ·  {ARCHIVE_STATUS[snapshot['status']]}",
            ),
        ]
    )
    for aid, r in origins.items():
        report.extend(
            [
                _text(f"{tags[aid]}　{aid}", 11, heading=True),
                _text(
                    f"上传人  {r['submitter_name']}　　工位  {r['station']}　　上传时间  {_time(r['submitted_at'])}（北京时间）"
                ),
                Spacer(1, 2 * mm),
            ]
        )
    data = []
    for k in RULES:
        if k not in rows:
            continue
        r = rows[k]
        original = r["cells"]
        data.append(
            [
                k + "\n" + provenance(k),
                r["record_id"] + "\n" + (r["operator"] or "测试人员未填写"),
                (original[10] or "—") + "\n" + (original[11] or "—"),
                r["notes"] or "—",
            ]
        )
    if data:
        report.append(
            _table(
                ["项目 / 来源", "原始记录编号 / 测试人员", "测试起止", "原始备注"],
                data,
                [0.19, 0.32, 0.21, 0.28],
                size=8,
                pad=3,
            )
        )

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
