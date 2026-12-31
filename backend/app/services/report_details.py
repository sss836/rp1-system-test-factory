"""Public per-project facts from the submitted event set and its pinned evidence only."""

import json
import re

from app.services import ledger_core
from app.services.illustrated_inputs import PUBLIC, instant, numeric, zero_summary

# Stable labels describe what was checked. Only numeric captures and known device fields
# are printed. Never forward arbitrary observations, operator notes, network addresses or IDs.
RULES = {
    "RP001": "最高可读温区须低于本次设定上限",
    "RP002": "核对出厂镜像版本与本次允许版本",
    "RP003": "核对必需网口、运行状态及物理链路",
    "RP005": "核对必需基础软件包与安装版本",
    "RP007": "核对四路 CAN 接口的枚举结果",
    "RP008": "核对 IMU 命名规则与所属软件包",
    "RP011": "按配置核对必需设备数量与连接速率",
    "RP012": "核对外部 USB 3.0 扩展坞的连接速率",
    "RP013": "核对 USB-CAN 驱动绑定及接口枚举",
    "RP020": "确认 BMS 类型、通信端口及端口存在性",
    "RP021": "核对服务运行状态及本次启动后的数据日志",
    "RP022": "按本次允许清单复核固件与硬件版本",
    "RP029": "核对主控和 BMS 所需的串口",
    "RP034": "以板卡原始读取为准，不用整机编号补填",
    "IMU_CONTINUOUS": "检查两路数据的频率、最大间隔和有效性",
    "IMU_FIRMWARE": "核对 IMU 实读版本与本次允许清单",
    "BMS_RECOVERY": "检查服务新实例及恢复数据所用时间",
}
NUM = r"[-+]?\d{1,50}(?:\.\d{1,50})?(?:[eE][-+]?\d{1,3})?"
CAN = r"can[0-3]/[1-7]"
VERSION = r"[A-Za-z0-9._+-]{1,96}"


def match(text, pat, default="—"):
    m = re.search(pat, text)
    return m[1] if m else default


def time_of(raw):
    d = instant(raw)
    return d.strftime("%Y-%m-%d %H:%M:%S") if d else "—"


def observation(code, text, versions=None):
    def field(p):
        return match(text, p)

    if not text:
        return "本轮没有可核对的实测摘要"
    if code == "RP001":
        values = re.findall(r"thermal[:：]\s*(" + NUM + r")\s*℃", text)
        top = max(map(float, values)) if values else "—"
        return (
            f"最高 {top} ℃，可读温区 {len(values)} 个，上限 "
            + field(r"低于\s*(" + NUM + r")\s*℃")
            + " ℃"
        )
    if code == "RP002":
        return (
            "镜像 "
            + field(r"镜像版本\s*(" + VERSION + ")")
            + "，插件 "
            + field(r"RP002 插件\s*(" + VERSION + ")")
            + "，构建 "
            + field(r"BUILD_REPOSITORY_COMMIT[:：]\s*([0-9a-f]{7,12})")
        )
    if code == "RP003":
        return (
            "驱动 "
            + field(r"驱动 ([a-zA-Z0-9_-]{1,16})，")
            + "，协商速率 "
            + field(r"协商速率 (\d+)Mb/s")
            + " Mb/s"
            + ("，已检测到物理链路" if "已检测到物理链路" in text else "")
        )
    if code == "RP005":
        if versions and versions.get("bms_service"):
            return (
                "BMS 服务版本 "
                + versions["bms_service"]
                + "，基础包 "
                + field(r"roboparty-base：(" + VERSION + ")")
                + "，已读取 "
                + field(r"已读取 (\d+) 个相关软件包")
                + " 个包"
            )
        return (
            "读取 "
            + field(r"已读取 (\d+) 个相关软件包")
            + " 个包，基础包 "
            + field(r"roboparty-base：(" + VERSION + ")")
            + "，BMS "
            + field(r"roboparty-bms：(" + VERSION + ")")
        )
    if code == "RP007":
        buses = sorted(set(re.findall(r"\bcan[0-9]{1,2}(?=：已识别)", text)))
        rates = sorted(set(re.findall(r"波特率 / bit/s (\d{1,9})", text)))
        return (
            ("、".join(buses) or "接口未列明") + "，位速率 " + (" / ".join(rates) or "—") + " bit/s"
        )
    if code == "RP008":
        return (
            "已读取 99-can_hipnuc.rules" if "99-can_hipnuc.rules" in text else "规则文件未列明"
        ) + ("，来自 roboparty-base" if "所属软件包：roboparty-base" in text else "")
    if code == "RP011":
        n = re.findall(r"：(\d{1,3})/(\d{1,3}) 台", text)
        return (
            (
                "设备数量 %s / %s 台，速率 %s Mb/s"
                % (
                    sum(int(v[0]) for v in n),
                    sum(int(v[1]) for v in n),
                    "、".join(sorted(set(re.findall(r"：(\d+) Mb/s", text)))) or "—",
                )
            )
            if n
            else "设备计数未列明"
        )
    if code == "RP012":
        return (
            "扩展坞 "
            + field(r"Hub：([a-fA-F0-9]{4}:[a-fA-F0-9]{4})")
            + "，连接速率 "
            + field(r"(?:连接速率|速率达到)\s*(\d+) Mb/s")
            + " Mb/s"
        )
    if code == "RP013":
        return (
            ("已绑定 gs_usb" if "已发现绑定 gs_usb" in text else "驱动绑定未列明")
            + "，连接速率 "
            + field(r"连接速率 (\d+) Mb/s")
            + " Mb/s，"
            + str(len(set(re.findall(r"\bcan[0-9]{1,2}\b", text))))
            + " 路 CAN"
        )
    if code == "RP020":
        return (
            "BMS 类型 "
            + field(r"BMS 类型：([A-Za-z0-9_-]{1,14})")
            + "，端口 "
            + field(r"通信端口：(/dev/tty[A-Za-z0-9]{1,12})")
        )
    if code == "RP021":
        return (
            "进程 "
            + field(r"进程状态：(running|exited|dead|failed)")
            + "，"
            + field(r"本次 (\d+) 秒")
            + " 秒内记录 "
            + field(r"数据日志：(\d+) 条")
            + " 条数据"
        )
    if code == "RP022":
        if versions and versions.get("battery_firmware"):
            return (
                "电池固件版本 "
                + versions["battery_firmware"]
                + "，硬件 "
                + field(r"硬件版本：((?:0[xX])?[\da-fA-F.]{1,12})")
                + ("，未提供允许版本清单" if "允许版本清单未提供" in text else "")
            )
        return (
            "固件 "
            + field(r"固件版本：((?:0x)?[\da-fA-F.]{1,12})")
            + "，硬件 "
            + field(r"硬件版本：((?:0x)?[\da-fA-F.]{1,12})")
            + ("，未提供允许版本清单" if "允许版本清单未提供" in text else "")
        )
    if code == "RP029":
        return (
            "共识别 "
            + field(r"共识别 (\d+) 个串口")
            + " 个串口，必需端口 "
            + (
                "、".join(sorted(set(re.findall(r"(/dev/tty[A-Za-z0-9]{1,10})：已识别", text))))
                or "—"
            )
        )
    if code == "RP034":
        return (
            "板卡序列号已读取，完整编号见追溯原件"
            if "已读取板卡序列号" in text
            else "板卡序列号未列明"
        )
    if code == "IMU_CONTINUOUS":
        return (
            "四元数 "
            + field(r"四元数：\d+帧，(" + NUM + ") Hz")
            + " Hz，角速度 "
            + field(r"角速度：\d+帧，(" + NUM + ") Hz")
            + " Hz，无效帧 "
            + field(r"无效目标帧 (\d+)")
        )
    if code == "IMU_FIRMWARE":
        return (
            "固件 " + field(r"固件版本：(" + VERSION + ")") + "，设备 ID " + field(r"设备ID：(\d+)")
        )
    if code == "BMS_RECOVERY":
        return (
            "恢复耗时 "
            + field(r"完成后 (" + NUM + r") 秒恢复")
            + " 秒，要求 "
            + field(r"要求(\d+)秒内")
            + " 秒内恢复"
        )
    return "详见本次归档"


def rows_at_submission(events, cid, frozen=None):
    from app.services.robot_ledger import summary_row

    byid = {event["event_id"]: event for event in events}
    states = (
        frozen
        if frozen is not None
        else ledger_core.effective_for_report(ledger_core.project(events, cid))
    )
    rows = {}
    for key, state in states.items():
        head = byid.get(state.get("head"))
        if not head or state["status"] != "有效":
            continue
        row = summary_row(head)
        if (
            frozen is not None
            and key not in ("SYS-003", "SYS-004")
            and not row
            and len(head["parents"]) == 1
        ):
            parent = byid.get(head["parents"][0])
            if parent and parent["row_key"] == key:
                row = summary_row(parent)
        if row.get("row_key", key) == key and isinstance(row.get("actual_result", ""), str):
            rows[key] = row
    return states, rows


def basic_details(states, rows, versions=None):
    from app.services.result_csv import CATALOG

    items = []
    for item in CATALOG["rows"]:
        if item["case_code"] != "SYS-001" or item["level"] != "子项":
            continue
        code = item["source_id"]
        key = "SYS-001/" + code
        state = states.get(key, {})
        row = rows.get(key, {})
        text = row.get("actual_result", "")
        status = PUBLIC.get(state.get("verdict"), "待复核" if state else "未测试")
        if state.get("status") not in (None, "有效"):
            status = "待复核"
        stamp = match(text, r"报告时间：([0-9T:+.Z-]+)", row.get("ended_at"))
        items.append(
            (
                code,
                item["test_name"],
                status,
                observation(code, text, versions),
                RULES.get(code, "按工位规则核对"),
                time_of(stamp),
            )
        )
    return items


def motor_details(fw, short, fulls):
    """Expand only an exact, unique match to the submitted truncated observation."""
    candidates = set()
    if short.endswith("…（摘要已截短）"):
        prefix = short.removesuffix("…（摘要已截短）")
        if len(prefix) > 512 and "工位参数版本 SHA256" in prefix and "观察时间" in prefix:
            candidates = {t for t in fulls if t.startswith(prefix) and "摘要已截短" not in t}
    text = next(iter(candidates)) if len(candidates) == 1 else short
    firmware = dict(re.findall("(" + CAN + ")：(" + VERSION + ")(?=[；。（\\n]|$)", fw))
    # The SYS-003 receipt can also use a detailed board-style version line.
    for bus, version in re.findall("(" + CAN + r")：型号 \d{1,3}；FW (" + VERSION + ")；HW ", fw):
        firmware.setdefault(bus, version)
    params = {}
    ext = {}
    readbacks = []
    for line in text.splitlines():
        m = re.match(
            "("
            + CAN
            + r")：型号 (\d{1,3})；FW ("
            + VERSION
            + ")；HW ("
            + VERSION
            + ")；协议 ("
            + VERSION
            + r")。",
            line,
        )
        if m:
            p = dict(
                model=m[2],
                fw=m[3],
                hw=m[4],
                protocol=m[5],
                timeout=match(line, "CAN_TIMEOUT (" + NUM + ") ms"),
            )
            for token, a, b, c, d in re.findall(
                r"(KP|KD|POS|SPD|TOR) 实际 ("
                + NUM
                + ") ～ ("
                + NUM
                + ")，期望 ("
                + NUM
                + ") ～ ("
                + NUM
                + ")",
                line,
            ):
                p[token] = (a, b, c, d)
            params[m[1]] = p
        write = re.fullmatch(
            "("
            + CAN
            + r") (Pn[A-Fa-f0-9]{3}|Kt|CUR|CAN_TIMEOUT|KP|KD|POS|SPD|TOR) 写后实测 ("
            + NUM
            + "(?: ～ "
            + NUM
            + r")?|未读取|—)（(已核对|未核验)）",
            line,
        )
        if write:
            readbacks.append(write.groups())
        tag = re.match("(" + CAN + ") 扩展项实测：", line)
        if tag:
            ext.setdefault(tag[1], {}).update(
                re.findall(
                    r"(?:：|；)(Kt|CUR|CAN_TIMEOUT|Pn[A-Fa-f0-9]{3})=("
                    + NUM
                    + "(?: ～ "
                    + NUM
                    + ")?)(?=；|。|$)",
                    line,
                )
            )
    buses = list(dict.fromkeys([*firmware, *params, *ext]))
    keys = list(dict.fromkeys(key for values in ext.values() for key in values))
    return dict(
        buses=buses,
        extension_keys=keys,
        overflow=False,
        readbacks=readbacks,
        firmware=firmware,
        params=params,
        ext=ext,
        coverage=match(text, r"回执记录覆盖 (\d+/\d+) 台"),
        diff=match(text, r"扩展参数差异 (\d+) 项"),
        unknown=match(text, r"未知 (\d+) 项"),
        ref=match(text, r"驱动参考版本 ([a-f0-9]{7,12})"),
        measured=time_of(match(text, r"观察时间：([0-9T:+.Z-]+)")),
        read=time_of(match(fw, r"保存时间 ([0-9T:+.Z-]+)", match(fw, r"观察时间：([0-9T:+.Z-]+)"))),
        truncated="摘要已截短" in text or "摘要已截短" in fw,
        recovered=text != short,
        timeouts=sum(v["timeout"] != "—" for v in params.values()),
    )


def complete_motor_receipt(text, model):
    expected = {"24轴": 24, "28轴": 28}.get(model)
    if not expected or "摘要已截短" in text:
        return False
    decoded = motor_details("", text, [])
    return (
        len(decoded["params"]) == decoded["timeouts"] == expected
        and decoded["coverage"] == f"{expected}/{expected}"
        and all(
            all(k in p for k in ("KP", "KD", "POS", "SPD", "TOR"))
            for p in decoded["params"].values()
        )
    )


def same_motor_test(source, candidate, sn):
    # Matching time alone, a different workstation or a duplicate address is never sufficient.
    fields = (
        "row_key",
        "record_id",
        "station_id",
        "sample_id",
        "verdict",
        "started_at",
        "ended_at",
    )
    return (
        source.get("sample_id") == sn
        and all(
            isinstance(source.get(k), str) and source[k].strip() and source[k] == candidate.get(k)
            for k in fields
        )
        and all(
            not source.get(k) or source[k] == candidate.get(k)
            for k in ("robot_id", "source_token", "model", "model_dof", "source_kind")
        )
    )


def on_record(ctx, events, snaps):
    from app.services import hand_charts, installed_packages
    from app.services import ledger_backup as backup
    from app.services.report_trace import manifest_checked

    if not events:
        return
    cid = ctx["cycle_id"]
    states, rows = rows_at_submission(events, cid, ctx.get("effective_rows"))
    roots = {r["row_key"]: r.get("head") for r in ctx["report_rows"]}
    for key, head in roots.items():
        if head and states.get(key, {}).get("head") != head:
            from app.core.errors import AppError

            raise AppError("trace_basis", "项目与冻结记录不匹配", 409)

    # A legacy summary may contain only an older, interrupted prefix. Read
    # the same frozen, evidence-backed measurement as the submitted CSV.
    for key, proof in ctx.get("measurements", {}).get("motion_reviews", {}).items():
        if key not in rows or states.get(key, {}).get("head") != proof["head"]:
            from app.core.errors import AppError

            raise AppError("report_facts_invalid", "动作复核与冻结事件不一致", 409)
        rows[key] = dict(rows[key], actual_result=proof["reviewed_result"])

    def raw(k):
        return rows.get(k, {}).get("actual_result", "")

    versions = ctx.get("measurements", {}).get("board_versions")
    if versions is not None:
        from app.core.errors import AppError
        from app.services.board_versions import observations

        if versions != observations(rows):
            raise AppError("report_facts_invalid", "自检版本与冻结来源不一致", 409)
    ctx["basic"] = basic_details(states, rows, versions)
    robots = {
        r.get("robot_id")
        for r in rows.values()
        if isinstance(r.get("robot_id"), str) and r["robot_id"]
    }
    robot = next(iter(robots)) if len(robots) == 1 else None
    ctx["device"] = robot if robot and re.fullmatch(r"[A-Za-z0-9_-]{2,32}", robot) else None
    facts_seen = set()
    hand_docs = []
    params = set()
    angles = set()
    for snap in snaps:
        m = manifest_checked(ctx, snap)
        if (
            not robot
            or m["robot_id"] != robot
            or m["source_kind"] != "ros2"
            or ctx.get("simulated")
        ):
            continue
        for f in m["files"]:
            if f["kind"] != "facts" or f["sha256"] in facts_seen:
                continue
            facts_seen.add(f["sha256"])
            doc = json.loads(backup.content(cid, f))
            if doc.get("cycle_id") != cid or doc.get("sn") != ctx["sn"]:
                continue
            tables = backup.report_tables(
                doc, m, ctx["sn"], approved=ctx.get("corrected_sources", ())
            )
            batch = states.get("SYS-001", {}).get("board_batch")
            if (
                batch
                and not ctx.get("software")
                and rows.get("SYS-001/RP005", {}).get("board_batch") == batch
            ):
                ctx["software"] = installed_packages.inventory(tables, batch, robot)
            if tables.get("dexhand_checks"):
                hand_docs.append(hand_charts.evidence(tables))
            for row in doc["rows"]:
                if (
                    row.get("row_key") == "SYS-004"
                    and isinstance(row.get("actual_result"), str)
                    and raw("SYS-004").endswith("…（摘要已截短）")
                    and same_motor_test(rows.get("SYS-004", {}), row, ctx["sn"])
                    and complete_motor_receipt(row["actual_result"], ctx.get("model"))
                ):
                    params.add(row["actual_result"])
            for history in tables["report_source_history"]:
                if history.get("row_key") != "SYS-006" or not raw("SYS-006"):
                    continue
                try:
                    s = json.loads(history["snapshot"])
                except (TypeError, KeyError, ValueError):
                    continue
                if (
                    not isinstance(s, dict)
                    or s.get("actual_result") != raw("SYS-006")
                    or s.get("sample_id") not in {ctx["sn"], *tables.get("_source_sns", ())}
                    or s.get("sample_id") != history.get("sn", ctx["sn"])
                ):
                    continue
                if not isinstance(s.get("evidence_inputs"), list):
                    continue
                for obj in s["evidence_inputs"]:
                    if not isinstance(obj, dict) or obj.get("sn") != s["sample_id"]:
                        continue
                    z = obj.get("software_zero")
                    if (
                        not isinstance(z, dict)
                        or z.get("robot_id") != robot
                        or z.get("review_tolerance_deg") != 0.5
                    ):
                        continue
                    a = z.get("angles_deg")
                    if (
                        isinstance(a, list)
                        and len(a) in (24, 28)
                        and f"{len(a)}轴" == ctx["model"]
                        and z.get("dof") == len(a)
                        and all(numeric(v) and abs(v) <= 360 for v in a)
                        and isinstance(z.get("observed_at"), str)
                        and instant(z["observed_at"])
                        and z["observed_at"] in raw("SYS-006")
                    ):
                        angles.add(tuple(a))
    if ctx.get("model") == "28轴" and robot and not ctx.get("simulated"):
        ctx["hand_charts"] = hand_charts.charts(rows, ctx["sn"], robot, hand_docs)
    zero = zero_summary(ctx["report_rows"], events, ctx["model"], cid)
    if not (ctx.get("zero") or {}).get("axes") and zero.get("axes"):
        ctx["zero"] = zero
    if len(angles) == 1 and ctx.get("zero"):
        a = next(iter(angles))
        within = sum(abs(v) <= 0.5 for v in a)
        if ctx["zero"].get("within") == within:
            ctx["angles"] = a
            ctx["zero"] = dict(ctx["zero"], maximum=max(map(abs, a)), from_facts=True)
    axis = re.search(
        r"([左右](?:踝|膝|肩|髋|肘|腕)) · (侧摆|俯仰|偏航) / (roll|pitch|yaw) ([-+]?\d{1,3}\.\d{1,5})°",
        raw("SYS-006"),
    )
    if axis and ctx.get("angles") and any(abs(v - float(axis[4])) <= 0.0051 for v in ctx["angles"]):
        ctx["joint_note"] = axis[1] + axis[2] + " " + axis[4] + "°。"
    from app.services.motor_receipts import view

    ctx["motor"] = (
        view(ctx["measurements"])
        if "measurements" in ctx
        else motor_details(raw("SYS-003"), raw("SYS-004"), params)
    )
    ctx["extra"] = extra_details(rows, states)
    ctx["motion_evidence"] = {}
    for key in ("SYS-009", "SYS-010", "SYS-010/walking", "SYS-010/running", "SYS-011"):
        text = raw(key)
        fields = re.findall(r"有效采样：运动 (\d+/\d+)；健康 (\d+/\d+)", text)
        errors = re.findall(r"已记录异常 (\d+)次", text)
        if fields and (key != "SYS-010/walking" or not raw("SYS-010")):
            ctx["motion_evidence"][key] = (fields[:8], errors[:8])


def extra_details(rows, states):
    out = []
    for key, name in (
        ("SYS-002", "灯板点亮确认"),
        ("SYS-005", "整机标定"),
        ("SYS-007", "远程急停"),
        ("SYS-008", "热换电"),
        ("SYS-012", "急停开关对频"),
        ("SYS-013/left", "灵巧手 · 左手"),
        ("SYS-013/right", "灵巧手 · 右手"),
        ("SYS-010/walking", "行走"),
        ("SYS-010/running", "跑步"),
        ("SYS-011", "UFO 特技"),
    ):
        t = rows.get(key, {}).get("actual_result", "")
        if not t:
            continue
        desc = []
        if "现场人员确认灯板亮灯" in t:
            desc.append("现场确认点亮")
        if "标定流程：已完成" in t:
            desc.append("标定流程已完成")
        if "验收结论：待复核" in t:
            desc.append(
                "原始逐轴验收待复核，结论经人工确认"
                if states[key].get("verdict") in {"通过", "不通过"}
                else "逐轴验收仍待复核"
            )
        if "急停切断电机电源，主控保持供电" in t:
            desc.append("电机断电，主控保持供电")
        if "已实际换电" in t and "人工确认：已确认" in t:
            desc.append("人工确认换电")
        if "SOC监听备注：曾断流" in t:
            desc.append("SOC 曾断流或切换")
        soc = match(t, r"本次结论关联 (\d+)条", None)
        if soc is not None:
            desc.append("关联 SOC 记录 " + soc + " 条")
        if "人员对频测试结论" in t:
            desc.append("现场人员确认对频结果")
        if "六轴反馈已确认一轮动作完成" in t:
            desc.append("六轴完成动作")
        if "故障码全零" in t:
            desc.append("故障码全零")
        if "六轴已失能" in t:
            desc.append("已失能")
        if "当前无跑步策略" in t:
            desc.append("未配置跑步策略")
        if "有效采样" in t:
            desc.append("实测数据见运动章节")
        at = match(t, r"(?:确认时间：|采集起始 )([0-9T:+.Z-]+)", rows[key].get("ended_at"))
        out.append(
            (
                key,
                name,
                "，".join(desc) or "保留本轮项目记录",
                time_of(at),
                PUBLIC.get(states[key].get("verdict"), "待复核"),
            )
        )
    return out
