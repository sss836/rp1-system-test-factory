"""Paginated internal report. All verdicts come from the archive projection."""

from app.services.result_pdf import _section, _table, _text, _time
from app.services.special_catalog import display_zero
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, PageBreak, Spacer


def provenance(row):
    return (
        f"工位 {row.get('station') or row.get('source_id') or '—'}　上传人 {row['submitter_name'] or '—'}　"
        f"上传时间 {_time(row['submitted_at'])}（北京时间）　行版本 {row['row_version']}"
    )


def value(number):
    return "—" if number is None else f"{number:.6g}"


def zero_page(report, row):
    name = row["test_name"]
    title = display_zero(name)
    report.extend([PageBreak(), *_section("SYS-006　" + title, provenance(row))])
    pairs = [
        ("原始项目名称", name),
        ("有效结论", row["verdict"] + "　·　" + row["state"]),
        ("实测摘要", row["actual_result"]),
        ("判据", row["criterion"]),
        ("操作人", row["operator"]),
        ("备注", row["notes"]),
        ("归档 / 记录", f"{row['source_archive_id']} / {row['record_id']}"),
    ]
    a = row.get("attempt")
    if a:
        pairs.extend(
            [
                (
                    "原结论",
                    row["original_verdict"]
                    + ("　改判原因　" + row["edit_reason"] if row.get("edit_reason") else ""),
                ),
                ("测量 / 人工核对", a["observed_at"] + " / " + (a["reviewed_at"] or "未核对")),
                ("运行 / 结果编号", a["run_id"] + " / " + a["result_id"]),
                (
                    "最终读数",
                    f"{a['dof']} 轴　目标 0°　最大绝对偏差 "
                    + (value(a["max_abs_deg"]) + "°" if a["angles_deg"] else "—"),
                ),
            ]
        )
        if a["reason"]:
            pairs.append(("中断原因", a["reason"]))
        peak = a.get("tracking_peak")
        if peak:
            pairs.append(
                (
                    "运动过程峰值",
                    f"索引 {peak['joint_index']}　目标 {value(peak['target_deg'])}°　实测 {value(peak['actual_deg'])}°",
                )
            )
        if "elbow_release_complete" in a:
            pairs.append(("肘部释放", "完成" if a["elbow_release_complete"] else "未完成"))
        for k, label in (
            ("configuration_sha256", "配置 SHA256"),
            ("reset_sha256", "回位程序 SHA256"),
        ):
            if k in a:
                pairs.append((label, a[k]))
    report.append(
        _table(
            ["归零记录", "本次有效行及对应原件"],
            [(k, v or "—") for k, v in pairs],
            [0.20, 0.80],
            pad=4,
        )
    )
    if a and a["angles_deg"]:
        vals = a["angles_deg"]
        lines = [
            [c for i in range(j, j + 4) for c in (str(i), f"{vals[i]:+.6g}")]
            for j in range(0, len(vals), 4)
        ]
        report.extend(
            [
                Spacer(1, 5 * mm),
                _text("各轴最终角度（原始索引从 0 开始）", 11, heading=True),
                Spacer(1, 2 * mm),
                _table(["索引", "角度 (°)"] * 4, lines, [0.09, 0.16] * 4, pad=4),
            ]
        )
    if row.get("audit"):
        report.append(Spacer(1, 4 * mm))
    for event in row.get("audit", []):
        report.append(
            _text(f"同次归零　{event['at']}　{event['decision']}　{event['result_id']}", 8)
        )


def append_pages(report, specials):
    if specials.get("zero"):
        zero_page(report, specials["zero"])
    w = specials.get("wifi")
    report.extend(
        [
            PageBreak(),
            *_section("无线专项"),
        ]
    )
    if w and w.get("id"):
        report.extend(
            [
                _text(provenance(w)),
                _text(f"来源归档 {w['id']}　证据状态 {w['state']}"),
                Spacer(1, 3 * mm),
            ]
        )
    if not w or w["state"] != "就绪":
        status = w["state"] if w else "无记录"
        report.append(
            _text(
                {
                    "待补传": "无线原件待补传，暂不判定。",
                    "证据校验异常": "无线证据校验异常，请复核。",
                }.get(status, "本次归档无无线记录，请由保存原件的工位核实后提交 SYS-001。")
            )
        )
        return
    origin = "独立标准" if w["profile"] == "image" else "通用标准"
    report.extend(
        [
            _table(
                ["镜像身份", w["applicability"]],
                [
                    (
                        "出厂 / 运行版本",
                        f"{w['factory'] or '—'} / {w['runtime'] or '—'}　{w['board'] or '—'}",
                    ),
                    ("镜像 UUID", w["uuid"] or "—"),
                    ("构建提交号", w["build"] or "—"),
                    (
                        "插件",
                        origin
                        + "　"
                        + "　".join(f"{k} 插件 {v}" for k, v in sorted(w["plugins"].items())),
                    ),
                    ("Deploy 提交号", w["commit"] or "未记录"),
                    ("实际配置核对", w["deploy"]),
                    ("RP002 报告编号", w["report_id"]),
                ],
                [0.20, 0.80],
                pad=3,
            ),
            Spacer(1, 4 * mm),
            _table(
                ["项目", "最近一次收发结论", "测量次数"],
                [
                    (p["code"] + "　" + p["name"], p["verdict"], str(p["count"]))
                    for p in w["projects"]
                ],
                [0.5, 0.3, 0.2],
            ),
        ]
    )
    for p in w["projects"]:
        records = [m for m in w["measurements"] if m["code"] == p["code"]]
        for i, m in enumerate(records):
            lines = []
            for s in m["stages"]:
                rate = "—" if s["rate"] is None else f"{s['rate']:.3f}".rstrip("0").rstrip(".")
                lines.append(
                    (
                        s["name"],
                        "—" if s["sent"] is None else f"{s['received']} / {s['sent']}",
                        rate,
                        "—"
                        if s["meets_target"] is None
                        else ("达标" if s["meets_target"] else "未达标"),
                        value(s["avg_ms"]),
                        value(s["max_ms"]),
                        value(s["mbps"]),
                    )
                )
            report.append(
                KeepTogether(
                    [
                        Spacer(1, 5 * mm),
                        _text(
                            f"{m['code']}　{'最近一次' if i == 0 else '历史记录'}　{m['saved']}　收发结论　{m['verdict']}",
                            10.5,
                            heading=True,
                        ),
                        _text(
                            f"原始状态　{m['status']}　网络{'已恢复' if m['restored'] else '未恢复'}"
                        ),
                        _text("测量编号　" + m["measurement_id"], 8),
                        Spacer(1, 1.8 * mm),
                        _table(
                            [
                                "阶段",
                                "回包 / 发包",
                                "回包率 (%)",
                                "判定",
                                "平均 (ms)",
                                "最大 (ms)",
                                "吞吐 (Mbit/s)",
                            ],
                            lines,
                            [0.105, 0.18, 0.13, 0.10, 0.145, 0.145, 0.195],
                            size=8,
                            pad=4,
                        ),
                    ]
                )
            )
