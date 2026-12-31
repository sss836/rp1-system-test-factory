"""Printable A4 report. Coordinates are points measured from the top left."""

import re
from io import BytesIO

from app.services.illustrated_inputs import MOTIONS, instant, numeric
from app.services.special_catalog import NAMES
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

INK = "#102C43"
SOFT = "#455F76"
FAINT = "#D6E0E8"
MIST = "#F1F6FA"
TEAL = "#007363"
BLUE = "#195DA6"
AMBER = "#97500D"
WHITE = "#FFFFFF"
W, H = A4
L = 38
R = W - L
WIDTH = R - L


def fmt(v, precision=4):
    return (
        str(v)
        if type(v) is int and 0 <= v <= 999999999
        else (f"{v:.{precision}g}" if numeric(v) else "—")
    )


def elapsed(v):
    if not numeric(v) or v < 0:
        return "—"
    m, s = divmod(round(v), 60)
    h, m = divmod(m, 60)
    return f"{h:02}:{m:02}:{s:02}"


def color(status):
    if status in ("通过", "已结束", "已确认"):
        return TEAL
    return SOFT if status in ("未关联", "未测试", "通过（不适用）", "不适用", "—") else AMBER


class Print:
    def __init__(self, ctx, font, title, header, items, notes):
        self.ctx = ctx
        self.font = font
        self.out = BytesIO()
        self.c = Canvas(self.out, pagesize=A4, invariant=1, pageCompression=1)
        self.c.setTitle(title)
        self.c.setAuthor("RP1 量产测试系统")
        self.c.setSubject("RP1 图文报告 V3")
        self.head = dict(header)
        self.notes = notes
        self.items = items
        self.no = 0
        self.runs = ctx.get("motions", [])
        self.chapters = self.chapter_pages()
        self.overview = 7 if self.chapters else 6
        self.first_check = 3 + max(0, (len(self.runs) - self.overview + 16) // 17)
        self.first_motion = self.first_check + len(self.chapters)
        self.count = self.first_motion - 1 + len(self.runs)

    def box(self, x, y, w, h, fill):
        self.c.setFillColor(HexColor(fill))
        self.c.rect(x, H - y - h, w, h, stroke=0, fill=1)

    def line(self, x, y, x2, y2=None, ink=FAINT, weight=0.6):
        self.c.setStrokeColor(HexColor(ink))
        self.c.setLineWidth(weight)
        self.c.line(x, H - y, x2, H - (y if y2 is None else y2))

    def t(self, x, y, text, size=10, ink=INK, b=False, align="left", limit=None):
        text = re.sub(r"[\x00-\x1f\x7f]", " ", str(text))
        if "不通过" in text and text != "不通过":
            raise ValueError("未经转换的原始状态不能输出到公开报告")
        font = ("Helvetica-Bold" if b else "Helvetica") if text.isascii() else self.font
        c = self.c
        if limit:
            length = c.stringWidth(text, font, size)
            if length > limit:
                size = (
                    size * limit / length * 0.99
                    if getattr(self, "exact", False)
                    else max(7.4, size * limit / length)
                )
                if c.stringWidth(text, font, size) > limit:
                    while text and c.stringWidth(text + "...", font, size) > limit:
                        text = text[:-1]
                    text += "..."
        w = c.stringWidth(text, font, size)
        x -= w if align == "right" else w / 2 if align == "center" else 0
        c.saveState()
        c.setFillColor(HexColor(ink))
        c.setStrokeColor(HexColor(ink))
        tx = c.beginText(x, H - y)
        tx.setFont(font, size)
        if b and font == self.font:
            tx.setTextRenderMode(2)
            c.setLineWidth(size * 0.026)
        tx.textOut(text)
        c.drawText(tx)
        c.restoreState()

    def start(self, chapter):
        self.no += 1
        self.box(L, 28, 4, 15, TEAL)
        self.t(L + 10, 41, "RP1", 15, INK, True)
        self.t(L + 55, 40, "整机出厂测试报告", 10, SOFT, True)
        if self.ctx.get("simulated"):
            self.t(250, 40, "模拟数据 simulated", 10, AMBER, True)
        self.t(R, 40, chapter, 10, SOFT, True, "right")
        self.line(L, 53, R, ink=INK, weight=0.9)

    def end(self):
        self.line(L, 787, R)
        self.t(L, 805, self.ctx["sn"], 9, INK, True, limit=235)
        self.t(
            287,
            805,
            f"第 {self.ctx['cycle_n']} 轮   /   r{self.ctx['revision']}   /   "
            + ("图文副本" if self.ctx.get("derived") else "图文报告"),
            9,
            SOFT,
        )
        self.t(R, 805, f"{self.no:02}   /   {self.count:02}", 9, INK, True, "right")
        self.c.showPage()

    def section(self, y, number, name, note=""):
        self.t(L, y, number, 11, TEAL, True)
        self.t(L + 30, y, name, 13, INK, True)
        self.t(R, y, note, 9, SOFT, False, "right", 310)

    def table(self, y, columns, rows, step=23, emphasis=False, size=10):
        # Repeated labels are fixed to a single grid. Long identifiers stay in the archive.
        for i, values in enumerate(rows):
            if i == 0:
                self.box(L, y, WIDTH, step, INK)
            elif i % 2 == 0:
                self.box(L, y, WIDTH, step, "#F5F8FB")
            for j, (value, left) in enumerate(zip(values, columns)):
                dx = columns[j + 1] if j + 1 < len(columns) else WIDTH
                col = (
                    WHITE if not i else color(value) if emphasis and j == len(columns) - 1 else INK
                )
                self.t(
                    L + left + 9,
                    y + step / 2 + 3.3,
                    value,
                    9.3 if not i else size,
                    col,
                    not i or (emphasis and j == len(columns) - 1),
                    limit=dx - left - 15,
                )
            y += step
            self.line(L, y, R)
        return y

    def facts(self, y, values):
        w = WIDTH / len(values)
        self.box(L, y, WIDTH, 60, MIST)
        for i, (name, value, ink) in enumerate(values):
            x = L + i * w
            if i:
                self.line(x, y + 10, x, y + 50)
            self.t(x + 12, y + 20, name, 9, SOFT)
            self.t(x + 12, y + 44, value, 15, ink, True, limit=w - 20)

    def cover(self):
        self.start("01    测试结论")
        ctx, h = self.ctx, self.head
        self.t(L, 91, "整机出厂测试报告", 24, INK, True)
        if self.ctx.get("software_edition"):
            self.box(L + 210, 70, 86, 24, "#EDF7F4")
            self.t(L + 253, 86, "软件明细版", 11, TEAL, True, "center")
        self.t(R, 89, ctx["overall"], 19, color(ctx["overall"]), True, "right", 190)
        self.t(
            L,
            116,
            ctx["sn"] + ("    /    " + ctx["device"] if ctx.get("device") else ""),
            14,
            BLUE,
            True,
            limit=335,
        )
        self.t(
            R,
            115,
            "数据审批   "
            + (
                h["数据审批"]
                if ctx.get("archive_id") or ctx.get("revises_id")
                else "未关联审批归档"
            ),
            9,
            SOFT,
            False,
            "right",
            210,
        )
        self.line(L, 128, R)
        for j, labels in enumerate(
            [
                ("机型", "提交工位", "提交时间"),
                ("报告版本", "提交账号" if ctx.get("tester_name") else "提交人", "依据记录"),
            ]
        ):
            for name, x, w in zip(labels, [L, L + 131, L + 286], [76, 94, 179]):
                self.t(x, 147 + 22 * j, name, 9, SOFT)
                val = h[name]
                if name == "报告版本":
                    val = f"第 {ctx['cycle_n']} 轮 / " + val
                self.t(x + 49, 147 + 22 * j, val, 9.5, INK, True, limit=w)
        self.line(L, 181, R)
        self.t(L, 197, "部署提交号", 9, SOFT)
        self.t(L + 66, 197, h["部署提交号"], 9, INK, limit=WIDTH - 250)
        basic = ctx.get("basic", [])
        if basic:
            passed = sum(row[2] == "通过" for row in basic)
            self.t(
                R,
                197,
                f"基础自检   {passed} / {len(basic)} 项通过"
                + ("，其余详见明细" if passed < len(basic) else ""),
                9,
                AMBER if passed < len(basic) else TEAL,
                True,
                "right",
            )
        if ctx.get("tester_name"):
            self.t(L, 213, "实际测试人    " + ctx["tester_name"], 9, INK, limit=246)
            self.t(L + 263, 213, "报告提交人    " + ctx["report_uploader"], 9, INK, limit=246)
        actual = [r for r in self.items if r[1] not in NAMES]
        passed = sum(r[3] == "通过" for r in actual)
        na = sum(r[3] == "通过（不适用）" for r in actual)
        self.section(
            230,
            "01",
            "整机项目",
            f"通过 {passed} 项    不适用 {na} 项    待处理 {len(actual) - na - passed} 项",
        )
        bottom = self.table(
            243,
            [0, 55, 155, 403],
            [("序号", "项目编号", "测试内容", "结果")] + actual,
            23,
            True,
            10.2,
        )
        self.section(bottom + 30, "02", "无线专项")
        wireless = [r for r in self.items if r[1] in NAMES]
        self.table(
            bottom + 42,
            [0, 55, 155, 403],
            [("序号", "项目编号", "测试内容", "结果")] + wireless,
            21,
            True,
        )
        self.t(
            L,
            690,
            "不适用项按原机型规则计入结论。报告记录测试结果，出厂放行以审批流程为准。",
            9.4,
            SOFT,
        )
        self.t(
            L,
            709,
            "归零与无线见第 2 页。"
            + (f"自检明细从第 {self.first_check} 页开始。" if ctx.get("basic") else "")
            + (
                f"运动曲线从第 {self.first_motion} 页开始。"
                if self.runs
                else "本轮未附运动曲线原件。"
            ),
            9.4,
            SOFT,
        )
        self.box(L, 726, WIDTH, 41, MIST)
        self.t(L + 10, 743, "追溯编号", 9, SOFT, True)
        self.t(L + 72, 743, str(ctx.get("id") or "—"), 9, INK, True, limit=350)
        self.t(
            L + 10,
            759,
            "原始记录、完整指标和附件校验清单按本次提交独立归档。",
            8.8,
            SOFT,
        )
        self.end()

    def details(self):
        ctx = self.ctx
        self.start("02    专项与运动概览")
        zero = ctx.get("zero") or {}
        _, _, title, state = next(
            (r for r in self.items if r[1] == "SYS-006"),
            ("", "", "软件归零测试", "未测试"),
        )
        self.t(L, 88, "SYS-006", 13, TEAL, True)
        self.t(L + 73, 89, title, 17, INK, True)
        self.t(R, 88, state, 14, color(state), True, "right")
        dt = instant(zero.get("reviewed"))
        n = zero.get("axes")
        self.facts(
            104,
            [
                (
                    "人工核对结果",
                    zero.get("manual") or "未记录",
                    color(zero.get("manual")) if zero.get("manual") else SOFT,
                ),
                (
                    "公差范围内轴数",
                    f"{zero['within']} / {n}" if n else "未记录",
                    AMBER if n and zero["within"] != n else INK,
                ),
                (
                    "最大绝对偏差",
                    f"{fmt(zero['maximum'], 6)}°" if numeric(zero.get("maximum")) else "未记录",
                    INK,
                ),
            ],
        )
        if n:
            self.t(L, 186, "缓降前实测    /    目标 0°    /    公差 ±0.5°", 10, INK, True)
            self.t(
                R,
                186,
                ("核对时间  " + dt.strftime("%Y-%m-%d %H:%M:%S")) if dt else "核对时间未记录",
                9,
                SOFT,
                False,
                "right",
            )
            self.t(
                L,
                207,
                "取自本次关联归档的逐轴实测原件。项目结论以本轮台账为准。"
                if zero.get("source_archive_id")
                else (
                    "角度来自本次测量原件。"
                    + ctx.get("joint_note", "")
                    + " 终判以人工刻线核对记录为准。"
                    if zero.get("from_facts")
                    else "取自本轮有效记录的归零摘要。逐轴角度以该次测量原件为准，缺失值不补零。"
                ),
                9.3,
                SOFT,
            )
        else:
            self.t(L, 188, "本轮有效记录没有可核对的归零数值，保留原项目结论。", 10, SOFT)
        self.line(L, 226, R)
        self.section(255, "03", "无线专项")
        radio = ctx.get("radio", {})
        rows = [("编号", "测试内容", "阶段", "收包 / 发包", "回包率", "项目结果")]
        for key, name in NAMES.items():
            info = radio.get(key, {})
            stages = info.get("stages") or [{}]
            for i, record in enumerate(stages):
                sent, recv = record.get("sent"), record.get("received")
                counts = f"{recv} / {sent}" if numeric(sent) and numeric(recv) else "—"
                rate = record.get("rate")
                rows.append(
                    (
                        key if i == 0 else "",
                        name if i == 0 else "",
                        record.get("name", "—"),
                        counts,
                        f"{rate:.2f}%" if numeric(rate) else "—",
                        info.get("status", "未关联") if not i else "",
                    )
                )
        self.table(270, [0, 77, 203, 267, 365, 437], rows, 22, True, 9.6)
        if any(v.get("saved") for v in radio.values()):
            times = []
            for k, v in radio.items():
                if v.get("saved"):
                    times.append(
                        f"{k}   {instant(v['saved']).strftime('%m-%d %H:%M:%S')}   共 {v['count']} 次"
                    )
            self.t(L, 442, "       /       ".join(times), 9, TEAL, True)
        self.section(
            462,
            "04",
            "运动实测",
            f"{len(self.runs)} 个片段    /    {sum(m['state'] == '已中断' for m in self.runs)} 个中断",
        )
        if self.runs:
            self.run_table(475, 0, self.overview)
            if len(self.runs) > self.overview:
                self.t(L, 655, "其余片段见后续概览页。", 9, SOFT)
        else:
            self.t(L, 496, "本轮没有可展示的运动片段，项目结论见首页。", 10, SOFT)
        self.t(L, 674, "片段状态描述采集过程。每项测试结论以首页冻结结果为准。", 9.3, SOFT)
        self.line(L, 693, R)
        self.t(L, 718, "追溯范围", 11, INK, True)
        self.t(
            L,
            741,
            f"工位快照 {ctx.get('snapshots', 0)} 份    /    运动片段 {len(self.runs)} 个    /    附件 {ctx.get('attachments', 0)} 份    /    待补传 {ctx.get('pending', 0)} 项",
            10,
            SOFT,
        )
        self.t(L, 762, "时间均为北京时间。冻结后新增的测试记录不并入本版报告。", 9, SOFT)
        self.end()
        for j in range(self.overview, len(self.runs), 17):
            self.start("02    运动概览续表")
            self.run_table(88, j, 17)
            self.end()

    def run_table(self, y, offset, limit):
        rows = [("片段", "动作", "开始时间", "记录时长", "事件", "状态")]
        for index, m in enumerate(self.runs[offset : offset + limit], offset + 1):
            rows.append(
                (
                    f"{index:02}",
                    MOTIONS.get(m["kind"], "运动"),
                    m["at"] or "—",
                    elapsed(m["duration"]),
                    fmt(m["events"]),
                    m["state"],
                )
            )
        self.table(y, [0, 54, 117, 277, 369, 427], rows, 20.5 if limit == 7 else 23, True, 9.5)

    def graph(self, m, s, y, ink):
        stats = s["stats"]
        self.t(L, y, s["label"] + "  /  " + s["unit"], 11.6, INK, True, limit=174)
        self.t(
            R,
            y,
            "    ".join(
                label + " " + fmt(stats.get(k))
                for k, label in [
                    ("minimum", "最小"),
                    ("mean", "均值"),
                    ("maximum", "最大"),
                    ("missing", "缺失"),
                ]
            ),
            9.1,
            SOFT,
            False,
            "right",
            342,
        )
        points = s["points"]

        def valid(p):
            return numeric(p[0]) and numeric(p[1]) and numeric(p[4]) and p[4] > 0

        good = [p for p in points if valid(p)]
        lo = min(p[1] for p in good)
        hi = max(p[1] for p in good)
        pad = (hi - lo) * 0.09 or max(abs(hi) * 0.025, 0.01)
        lo -= pad
        hi += pad
        duration = m["duration"]
        end = max([duration if numeric(duration) else 0, 0.001] + [p[0] for p in good])
        left = L + 48
        right = R - 13
        top = y + 18
        height = 112
        for n in range(5):
            yp = top + height * n / 4
            self.line(left, yp, right, ink="#D6E2EB", weight=0.5)
            self.t(
                left - 6,
                yp + 3,
                fmt(hi - (hi - lo) * n / 4, 5),
                8,
                SOFT,
                False,
                "right",
                42,
            )
        for n in range(5):
            x = left + (right - left) * n / 4
            self.t(
                x,
                top + height + 15,
                fmt(end * n / 4, 5) + " s",
                8,
                SOFT,
                False,
                "center",
            )
        prev = None
        c = self.c
        c.saveState()
        c.setLineJoin(1)
        c.setLineCap(1)
        for p in points:
            if not valid(p):
                prev = None
                continue
            x = left + (right - left) * p[0] / end
            yy = top + height * (hi - p[1]) / (hi - lo)
            if prev and not p[6] and prev[0] < x:
                self.line(prev[0], prev[1], x, yy, ink, 1.55)
            else:
                c.setFillColor(HexColor(ink))
                c.circle(x, H - yy, 1.65, stroke=0, fill=1)
            prev = (x, yy)
        c.restoreState()

    def run(self, i, m):
        self.start(f"07    运动实测    /    {i:02}  ·  {len(self.runs):02}")
        self.t(L, 87, MOTIONS.get(m["kind"], "运动") + "实测曲线", 18, INK, True)
        self.t(L + 160, 86, m["kind"], 12, SOFT)
        self.t(R, 86, m["state"], 13, color(m["state"]), True, "right")
        self.t(L, 109, "开始时间   " + (m["at"] or "—"), 9.5, SOFT)
        self.t(R, 109, "片段 " + f"{i:02}", 9.5, SOFT, False, "right")
        self.facts(
            122,
            [
                ("记录时长", elapsed(m["duration"]), INK),
                ("有效通道", f"{m['valid']} / {m['total']}", INK),
                ("事件数", fmt(m["events"]), INK),
                ("异常数", fmt(m["exceptions"]), AMBER if m["exceptions"] else INK),
            ],
        )
        for j, chart in enumerate(m["charts"]):
            self.graph(m, chart, 215 + j * 179, [BLUE, TEAL, "#70529B"][j])
        if not m["charts"]:
            self.t(L, 235, "该片段没有可绘制的有效采样，完整记录见追溯归档。", 10, SOFT)
        self.line(L, 735, R)
        self.t(
            L,
            753,
            "横轴为片段内经过秒数。曲线取分段均值，采集中断处断开。统计值取自完整记录。",
            9,
            SOFT,
        )
        tip = "关节力矩展示绝对峰值最大的有效轴。"
        if not any("力矩" in s["label"] for s in m["charts"]):
            tip = ""
        self.t(
            L,
            770,
            tip
            + (
                "本段采集中断，保留中断前的测量值。"
                if m["state"] == "已中断"
                else "全量通道和事件明细见追溯归档。"
            ),
            9,
            AMBER if m["state"] == "已中断" else SOFT,
        )
        self.end()

    def start_detail(self, heading, subtitle, label):
        self.start(label)
        self.t(L, 87, heading, 19, INK, True)
        self.t(R, 86, self.ctx.get("device") or self.ctx["sn"], 12, BLUE, True, "right", 190)
        self.t(L, 110, subtitle, 10, SOFT, limit=WIDTH)
        self.line(L, 124, R, ink=INK)

    def checks(self, offset):
        basic = self.ctx["basic"]
        counts = {
            s: sum(1 for r in basic if r[2] == s)
            for s in ("通过", "待复核", "需复测", "未测试", "不适用")
        }
        note = "    /    ".join(f"{k} {v} 项" for k, v in counts.items() if v)
        self.start_detail(f"基础自检    {len(basic)} 项", note, "03    基础自检    /    SYS-001")
        y = 141
        for index, (code, name, status, value, rule, at) in enumerate(
            basic[offset : offset + 9], offset + 1
        ):
            flag = status not in ("通过", "不适用")
            self.box(L, y, WIDTH, 65, "#FFF6E6" if flag else (MIST if index % 2 else WHITE))
            self.box(L, y, 3, 65, AMBER if flag else TEAL)
            self.t(L + 13, y + 19, f"{index:02}", 10, SOFT, True)
            self.t(L + 42, y + 19, code, 9.2, BLUE, True, limit=100)
            self.t(L + 154, y + 19, name, 11.4, INK, True, limit=178)
            if at != "—":
                self.t(R - 71, y + 18, at, 8.5, SOFT, False, "right")
            self.t(R - 12, y + 19, status, 11, color(status), True, "right")
            self.t(L + 42, y + 38, "实测", 9.1, SOFT, True)
            self.t(L + 77, y + 38, value, 10.3, INK, limit=WIDTH - 87)
            self.t(L + 42, y + 55, "依据", 8.9, SOFT)
            self.t(L + 77, y + 55, rule, 9.1, SOFT, limit=WIDTH - 88)
            y += 68
        self.t(
            L,
            772,
            "仅展示本次核对批次的有效子项。历史判定及原件可在追溯包中查询。"
            if self.ctx.get("backup_fingerprint")
            else "子项展示本次提交时的有效记录。基础自检总项保留人员复核结论。",
            9.1,
            SOFT,
        )
        self.end()

    def motor_writes(self, entries):
        self.start_detail(
            "逐台电机写后读回",
            "按原记录顺序展示，核对状态沿用实测回执。",
            "04    电机核查    /    SYS-004",
        )
        self.table(
            140, [0, 100, 205, 430], [("地址", "参数", "写后实测", "核验"), *entries], 19, False, 9
        )
        self.t(L, 726, "完整记录与判据见追溯包 ledger/motors。", 9.4, SOFT)
        self.end()

    def motor_page(self, kind, buses, keys=None):
        m = self.ctx["motor"]
        title, subtitle = {
            "version": (
                "逐台电机固件与版本",
                f"固件读取   {m['read']}       参数回执   {m['measured']}",
            ),
            "range": (
                "电机参数与量程",
                f"回执声明 {m['coverage']} 台    /    可读参数 {len(m['params'])} 台    /    CAN_TIMEOUT {m['timeouts']} 台    /    驱动参考 {m['ref']}",
            ),
            "expected": ("电机参数期望量程", "参数版本 SHA256   " + m.get("profile", "—")),
            "extend": ("电机扩展参数", "按电机地址列出参数回执中的实测值。未记录的参数保留空缺。"),
            "more": (
                "电机扩展参数续表",
                "按电机地址列出附加寄存器读数。不同型号可用的寄存器不同。",
            ),
        }[kind]
        self.start_detail(
            title,
            subtitle,
            "04    电机核查    /    " + ("SYS-003" if kind == "version" else "SYS-004"),
        )
        if kind == "version":
            cols = [0, 37, 104, 207, 252, 320, 386, 461]
            rows = [("序号", "地址", "固件版本", "型号", "FW", "HW", "协议", "超时")]
        elif kind in ("range", "expected"):
            cols = [0, 66, 126, 181, 263, 333, 408]
            rows = [("地址", "KP", "KD", "位置", "速度", "力矩", "量程核对")]
        else:
            cols = [0, *(75 + i * (WIDTH - 75) / len(keys) for i in range(len(keys)))]
            rows = [("地址", *keys)]

        def span(v):
            if not v:
                return "—"
            return "±" + v[1] if v[0] == "-" + v[1] else v[0] + " ~ " + v[1]

        for bus in buses:
            p = m["params"].get(bus, {})
            if kind == "version":
                rows.append(
                    (
                        str(m["buses"].index(bus) + 1),
                        bus,
                        m["firmware"].get(bus, "—"),
                        *(p.get(k, "—") for k in ("model", "fw", "hw", "protocol")),
                        p.get("timeout", "—"),
                    )
                )
            elif kind in ("range", "expected"):
                names = ["KP", "KD", "POS", "SPD", "TOR"]
                diff = [
                    k
                    for k in names
                    if k in p and (k in p.get("different", []) or p[k][:2] != p[k][2:])
                ]
                state = (
                    "差异 " + " / ".join(diff)
                    if diff
                    else "一致"
                    if all(k in p for k in names)
                    else "记录不全"
                    if p
                    else "未记录"
                )
                if p.get("errors"):
                    state = f"读取异常 {p['errors']} 项"
                rows.append(
                    (
                        bus,
                        *(
                            span(p.get(k, ())[2:] if kind == "expected" else p.get(k))
                            for k in names
                        ),
                        state,
                    )
                )
            else:
                row = m["ext"].get(bus, {})
                rows.append((bus, *(row.get(k, "—").replace(" ～ ", " ~ ") for k in keys)))
        self.exact = True
        self.table(140, cols, rows, 19, False, 9)
        self.exact = False
        self.line(L, 705, R)
        note = {
            "version": f"固件读数 {len(m['firmware'])} 台，参数版本明细 {len(m['params'])} 台。FW 与 HW 来自参数回执。超时单位为 ms。",
            "range": f"位置 rad，速度 rad/s，力矩 N·m。量程一致仅代表编码范围一致。扩展差异 {m['diff']} 项，未知 {m['unknown']} 项。",
            "expected": "期望量程来自本次检查回执。",
            "extend": "扩展项按本次回执列出。Kt 为力矩常数，CUR 为电流量程。",
            "more": "横线代表本次回执没有对应的实测值，不能视为数值 0。",
        }[kind]
        self.t(L, 726, note, 9.4, SOFT, limit=WIDTH)
        if m["overflow"]:
            self.t(L, 767, "明细超出正文容量，全部记录见追溯包。", 9, AMBER)
        if m["truncated"]:
            self.t(
                L,
                749,
                f"摘要已截短，参数可读 {len(m['params'])} 台，超时可读 {m['timeouts']} 台。缺失部分须补传同次测试原件。",
                9.5,
                AMBER,
                True,
            )
        else:
            self.t(
                L,
                749,
                ("已核对同次归档原件。" if m["recovered"] else "")
                + "正文为摘要，完整实测、判据和备注见追溯包 ledger/motors 及原始证据。",
                9.3,
                SOFT,
            )
        self.end()

    def angle_page(self):
        values = self.ctx["angles"]
        self.start_detail(
            "软件归零    逐轴角度",
            "缓降前实测值，以 0° 为中心。浅绿色为 ±0.5° 参考区间，橙色标出超出范围的轴。",
            "05    软件归零    /    SYS-006",
        )
        x0 = 310
        scale = 135 / max(1.25, max(map(abs, values)))
        self.t(L + 11, 148, "轴序号", 9, SOFT, True)
        self.t(L + 90, 148, "实测角度", 9, SOFT, True)
        self.t(x0, 148, "0°", 9, TEAL, True, "center")
        self.t(R - 10, 148, "参考范围", 9, SOFT, True, "right")
        for i, v in enumerate(values):
            y = 157 + i * 19
            ink = TEAL if abs(v) <= 0.5 else AMBER
            self.box(L, y, WIDTH, 19, MIST if i % 2 == 0 else WHITE)
            self.box(x0 - 0.5 * scale, y, scale, 19, "#E1F3EF")
            self.line(x0, y, x0, y + 19, TEAL, 0.6)
            self.box(x0 + min(0, v * scale), y + 7, max(0.75, abs(v * scale)), 5, ink)
            self.t(L + 11, y + 13, f"{i + 1:02}", 9.5, INK, True)
            self.t(L + 135, y + 13, f"{v:+.4f}°", 9.6, ink, True, "right")
            self.t(
                R - 10, y + 13, "范围内" if abs(v) <= 0.5 else "超出范围", 9.6, ink, True, "right"
            )
        largest = max(range(len(values)), key=lambda j: abs(values[j]))
        self.t(
            L,
            718,
            f"最大绝对偏差出现在第 {largest + 1} 轴，实测 {values[largest]:+.4f}°。"
            + self.ctx.get("joint_note", ""),
            10,
            INK,
            True,
            limit=WIDTH,
        )
        self.t(
            L, 742, "按原始记录顺序从 1 编号。范围比较仅供核对，人工刻线结论见第 2 页。", 9.6, SOFT
        )
        self.end()

    def other_page(self):
        self.start_detail(
            "功能核对与运动采样",
            "显示本轮有记录的功能项及动作子项。时间采用北京时间，缺少原始时间时显示横线。",
            "06    功能与采样",
        )
        y = 146
        for code, name, text, at, status in self.ctx["extra"]:
            self.line(L, y, R)
            self.t(L + 5, y + 16, code, 9.2, BLUE, True, limit=110)
            self.t(L + 119, y + 16, name, 10.8, INK, True)
            self.t(R - 68, y + 16, at, 9, SOFT, False, "right")
            self.t(R - 6, y + 16, status, 10.4, color(status), True, "right")
            self.t(L + 119, y + 32, text, 9.5, SOFT, limit=WIDTH - 129)
            y += 40
        self.line(L, y, R)
        self.t(L, y + 26, "运动记录    /    有效采样", 12, INK, True)
        data = [("项目", "片段", "运动样本", "健康样本", "异常记录")]
        for code, (counts, errors) in self.ctx["motion_evidence"].items():
            for i, (move, health) in enumerate(counts):
                reviews = self.ctx.get("measurements", {}).get("motion_reviews", {})
                label = "本次复核" if code in reviews else str(i + 1)
                data.append((code, label, move, health, errors[i] if i < len(errors) else "—"))
        if len(data) > 1:
            self.table(y + 38, [0, 138, 201, 306, 417], data[:9], 18)
        self.t(
            L,
            767,
            "采样数以有效数 / 总数展示。复测历史及全部原始指标可通过该报告的独立追溯归档核查。",
            9,
            SOFT,
        )
        self.end()

    def hand_page(self, hand):
        side = "左手" if hand["side"] == "left" else "右手"
        samples = hand["samples"]
        self.start_detail(
            f"灵巧手    /    {side}六轴轨迹",
            f"{hand['bus']}    /    节点 {hand['node']}    /    {len(samples)} 个采样点    /    采集结束 {hand['ended_at']}",
            "灵巧手动作    /    SYS-013",
        )
        self.box(L, 136, WIDTH, 32, MIST)
        for x, value in zip(
            (10, 138, 258, 384),
            (
                f"位置帧  {hand['position_frames']}",
                f"状态帧  {hand['status_frames']}",
                "起始失能  " + ("确认" if hand["baseline"] else "未确认"),
                "结束失能  " + ("确认" if hand["disabled"] else "未确认"),
            ),
        ):
            self.t(L + x, 156, value, 10, INK, True)
        self.t(L, 191, "位置    /    满程 10000", 11, INK, True)
        for x, ink, label in ((R - 136, BLUE, "目标"), (R - 64, TEAL, "实测")):
            self.line(x, 187, x + 23, ink=ink, weight=1.8)
            self.t(x + 29, 191, label, 10, ink, True)
        start = L + 157
        span = R - start - 6
        for i, axis in enumerate(hand["axes"]):
            y = 210 + 84 * i
            travel = axis["travel"] if axis["travel"] is not None else "—"
            error = axis["max_error"] if axis["max_error"] is not None else "—"
            self.t(L, y + 10, axis["name"], 11, INK, True)
            self.t(L, y + 28, f"往返 {travel}    /    要求 {axis['limit']}", 9, SOFT)
            self.t(L, y + 44, f"最大偏差 {error}    故障码 {axis['fault']}", 9, SOFT)
            self.box(L, y + 53, 122, 5, MIST)
            if axis["travel"] is not None:
                self.box(L, y + 53, 122 * axis["travel"] / 10000, 5, TEAL)
            k = L + 122 * axis["limit"] / 10000
            self.line(k, y + 50, k, y + 61, INK, 1)
            for j in range(6):
                x = start + span * j / 5
                self.line(x, y, x, y + 60)
                if i == 5:
                    self.t(x, y + 77, f"{2 * j} s", 8, SOFT, align="center")
            for h in (0, 30, 60):
                self.line(start, y + h, start + span)
            for index, ink in ((1, BLUE), (2, TEAL)):
                prev = None
                for sample in samples:
                    t, v = sample[0], sample[index][i]
                    if v is None:
                        prev = None
                        continue
                    x, y1 = start + span * t / 10, y + 60 - 60 * v / 10000
                    if prev is not None and t - prev[0] <= 0.101:
                        self.line(prev[1], prev[2], x, y1, ink, 1.15)
                    else:
                        self.box(x - 0.6, y1 - 0.6, 1.2, 1.2, ink)
                    prev = t, x, y1
        self.t(
            L,
            731,
            "拇指侧摆 0–2 秒    /    拇指屈伸 2–4 秒    /    四指波浪 4–10 秒。最大偏差仅供参考。",
            9,
            SOFT,
        )
        self.t(L, 750, "行程条刻线为最低要求。缺失的反馈不插值，采样不连续时不计算行程。", 9, SOFT)
        self.t(L, 769, "原件 SHA-256    " + hand["sha256"], 8, SOFT, limit=WIDTH)
        self.end()

    def hand_signals(self, hand):
        from app.services.dexhand_proof import version

        label = "左手" if hand["side"] == "left" else "右手"
        d = hand["device"]
        log = hand["health"]
        self.start_detail(
            f"灵巧手    /    {label}通信与反馈",
            f"DH116S    /    {d['serial']}    /    {version(d['version'])}    /    {hand['bus']} · 1",
            "通信及采集    /    SYS-013",
        )
        self.box(L, 135, WIDTH, 34, MIST)
        self.t(
            L + 10,
            156,
            f"通信{'正常' if log['ok'] else '未核实'}    {log['successful']} / {log['attempted']}    {log['duration']:.1f} 秒",
            10,
            INK,
            True,
        )

        def fmt(v):
            return f"{v:.3f}" if v is not None else "—"

        self.t(
            R - 10,
            156,
            f"P50  {fmt(log['p50'])}     P95  {fmt(log['p95'])}     MAX  {fmt(log['maximum'])} ms",
            10,
            BLUE,
            True,
            "right",
        )

        def trace(x, y, w, h, times, values, duration, limit, ink):
            low = min(0, *values)
            high = max(1, *values)
            self.box(x, y, w, h, MIST)
            zero = y + h * high / (high - low)
            self.line(x, zero, x + w)
            last = None
            for t, v in zip(times, values):
                px = x + w * t / duration
                py = y + h * (high - v) / (high - low)
                if last and t - last[0] <= limit:
                    self.line(last[1], last[2], px, py, ink, 0.92)
                else:
                    self.box(px - 0.5, py - 0.5, 1, 1, ink)
                last = t, px, py

        points = log["points"]
        if points:
            duration = max(30, log["duration"], points[-1][0])
            self.t(L, 189, "通信往返延迟  /  ms", 10, SOFT, True)
            self.t(R, 189, f"0–{duration:.1f} 秒", 9, SOFT, align="right")
            trace(
                L,
                199,
                WIDTH,
                56,
                [p[0] for p in points],
                [p[1] for p in points],
                duration,
                0.2,
                BLUE,
            )
        self.t(
            L,
            276,
            "计数增量    "
            + "    ".join(f"{k}  {v if v is not None else '—'}" for k, v in log["delta"].items()),
            8,
            SOFT,
            limit=WIDTH,
        )
        if hand.get("signals"):
            self.t(L, 307, "六轴反馈  /  0–10 秒", 11, INK, True)
            times = [s[0] for s in hand["samples"]]
            for col, (title, ink) in enumerate(
                (("速度 · SDK 位置量", BLUE), ("电流 · SDK 原值", TEAL), ("状态字", SOFT))
            ):
                x = L + 79 + col * 148
                self.t(x, 325, title, 9, ink, True)
                for i, axis in enumerate(hand["axes"]):
                    y = 338 + i * 60
                    values = [s[col][i] for s in hand["signals"]]
                    if col == 0:
                        self.t(L, y + 19, axis["name"], 10, INK, True)
                    trace(x, y, 132, 31, times, values, 10, 0.101, ink)
                    self.t(x, y + 44, f"{min(values)}  ~  {max(values)}", 8, SOFT)
        else:
            self.t(L, 336, "未取得可核验的六轴信号，保留通信统计。", 10, AMBER)
        self.t(L, 724, "曲线独立缩放。区间标注最小值和最大值。温度未采集。", 9, SOFT)
        self.t(
            L, 744, "安装记录    " + (hand.get("installation") or "未登记"), 9, SOFT, limit=WIDTH
        )
        self.end()

    def software_page(self, offset):
        inventory = self.ctx["software"]
        packages = inventory["rows"]
        stamp = instant(inventory.get("observed"))
        time = stamp.strftime("%Y-%m-%d %H:%M:%S") if stamp else "未记录"
        rendering = packages[offset : offset + 19]
        self.start_detail(
            "已安装软件版本" + ("（续）" if offset else ""),
            f"整机自检    /    RP005      ·      读取时间    {time}      ·      共读取 {inventory['total']} 个软件包",
            "03    基础自检    /    软件明细",
        )
        versions = (self.ctx.get("measurements") or {}).get("board_versions") or {}
        for x, title, value, tint in (
            (L, "BMS 服务版本", versions.get("bms_service"), TEAL),
            (L + WIDTH / 2 + 5, "电池固件版本", versions.get("battery_firmware"), BLUE),
        ):
            w = WIDTH / 2 - 5
            self.box(x, 137, w, 40, "#EDF7F4" if tint == TEAL else "#EFF5FC")
            self.box(x, 137, 3, 40, tint)
            self.t(x + 14, 161, title, 10, INK, True)
            self.t(x + w - 14, 162, value or "—", 14, tint, True, "right", w - 105)
        y = 190
        self.box(L, y, WIDTH, 26, INK)
        for x, label in ((12, "序号"), (54, "软件包"), (252, "用途")):
            self.t(L + x, y + 17, label, 9.5, WHITE, True)
        self.t(R - 14, y + 17, "实测包版本", 9.5, WHITE, True, "right")
        y += 26
        for i, (name, purpose, version) in enumerate(rendering):
            focus = name in {"roboparty-bms", "roboparty-imu", "roboparty-motors", "robopi-addon"}
            self.box(L, y, WIDTH, 25, "#EDF7F4" if focus else (MIST if i % 2 else WHITE))
            if focus:
                self.box(L, y, 2, 25, TEAL)
            self.t(L + 17, y + 16.5, f"{i + offset + 1:02}", 9, SOFT)
            self.t(L + 54, y + 16.5, name, 10.4, INK, focus, limit=189)
            self.t(L + 252, y + 16.5, purpose, 10, INK, focus, limit=106)
            self.t(R - 14, y + 16.5, version, 10.6, TEAL if focus else INK, True, "right", 144)
            self.line(L, y + 25, R, ink="#DFE8ED", weight=0.4)
            y += 25
        self.t(L, 714, "版本说明", 10, INK, True)
        self.t(
            R,
            714,
            f"{offset + 1} – {offset + len(rendering)}  /  {len(packages)}",
            9,
            SOFT,
            False,
            "right",
        )
        self.t(
            L,
            734,
            "表内保留完整软件包版本及打包修订号。电池固件取自同批次 RP022，另列于页首。",
            9.4,
            SOFT,
        )
        self.t(
            L,
            752,
            "用途仅作说明。RP005 检查必需基础包的安装情况，各软件包的版本仅作实测记录。",
            9.4,
            SOFT,
        )
        if inventory["total"] != len(packages):
            self.t(L, 770, "部分条目无法安全展示，完整清单请核对 RP005 原件。", 9, AMBER)
        self.end()

    def chapter_pages(self):
        tasks = []
        for offset in range(0, len(self.ctx.get("basic", [])), 9):
            tasks.append((self.checks, (offset,)))
        for offset in range(0, len((self.ctx.get("software") or {}).get("rows", [])), 19):
            tasks.append((self.software_page, (offset,)))
        m = self.ctx.get("motor", {})
        if m.get("truncated") and not m.get("buses"):
            tasks.append((self.motor_page, ("version", [])))
        for i in range(0, len(m.get("buses", [])), 28):
            buses = m["buses"][i : i + 28]
            tasks.append((self.motor_page, ("version", buses)))
            if m["params"]:
                tasks.append((self.motor_page, ("range", buses)))
                tasks.append((self.motor_page, ("expected", buses)))
            # Register sets vary by product version. Emit all known numeric fields in groups.
            keys = m["extension_keys"]
            for start in range(0, len(keys), 5):
                tasks.append(
                    (
                        self.motor_page,
                        ("more" if start else "extend", buses, keys[start : start + 5]),
                    )
                )
        for start in range(0, len(m.get("readbacks", [])), 28):
            tasks.append((self.motor_writes, (m["readbacks"][start : start + 28],)))
        if self.ctx.get("angles"):
            tasks.append((self.angle_page, ()))
        for hand in self.ctx.get("hand_charts", []):
            if hand.get("axes"):
                tasks.append((self.hand_page, (hand,)))
            if hand.get("health") and hand.get("device"):
                tasks.append((self.hand_signals, (hand,)))
        if self.ctx.get("extra"):
            tasks.append((self.other_page, ()))
        return tasks

    def render(self):
        self.cover()
        self.details()
        for fn, args in self.chapters:
            fn(*args)
        for i, m in enumerate(self.runs, 1):
            self.run(i, m)
        self.c.save()
        return self.out.getvalue()
