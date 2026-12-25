"""Read complete fields from historical, human-readable motion summaries."""

import math
import re

NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
SEGMENT = re.compile(r"第\d+段：([^；]+)；采集起始 (.*?)；结束 (.*?)；单调采集时长 (.*?)秒。")
CHANNEL = re.compile(r"(?:IMU · (?:角速度 [xyz]|四元数 [wxyz])|关节 \d+ · [^：]+)：(.+)")
JOINT_FIELDS = (
    ("policy_target", "策略目标", "rad"),
    ("position", "反馈位置", "rad"),
    ("torque", "上报力矩", "N·m"),
    ("velocity", "反馈速度", "rad/s"),
)
FIELDS = {
    "最小": ("minimum", "，"),
    "均值": ("mean", r"\s*(?:rad/s|rad|N·m)?\s*；"),
    "最大": ("maximum", "，"),
    "有效": ("valid", "次"),
    "缺失": ("missing", "次"),
    "最大有效间隔": ("maximum_valid_gap_seconds", "秒"),
}


def metrics_from_text(text):
    """Keep fields whose delimiters survived truncation. Store unmatched text verbatim."""
    segments = []
    remainder = []
    for line in text.splitlines():
        if match := SEGMENT.fullmatch(line):
            state, begin, end, duration = match.groups()
            segments.append(
                {
                    "identity": {"state": state, "started_at": begin, "ended_at": end},
                    "duration_seconds": float(duration) if re.fullmatch(NUMBER, duration) else None,
                    "metrics": {},
                    "legacy": True,
                }
            )
            continue
        if not segments:
            remainder.append(line)
            continue
        segment = segments[-1]
        if match := re.fullmatch(r"有效采样：运动 (\d+)/(\d+)；健康 (\d+)/(\d+)。", line):
            motion, motion_total, health, health_total = map(int, match.groups())
            segment["valid_counts"] = {"motion": motion, "health": health}
            segment["sample_counts"] = {"motion": motion_total, "health": health_total}
        elif match := re.match(r"已记录异常 (\d+)次；统计为采集端观察值。", line):
            segment["exception_count"] = int(match[1])
        elif CHANNEL.fullmatch(line):
            label, body = line.split("：", 1)
            if label.startswith("关节"):
                joint, metric = label.split(" · ")
                found = next(
                    ((key, unit) for key, name, unit in JOINT_FIELDS if metric == name), None
                )
                if not found:
                    remainder.append(line)
                    continue
                key = f"joint.{int(joint.split()[1])}.{found[0]}"
                unit = found[1]
            else:
                label, axis = label.rsplit(" ", 1)
                angular = label.endswith("角速度")
                key = f"imu.{'angular_velocity' if angular else 'quaternion'}.{axis}"
                unit = "rad/s" if angular else ""
            stat = {"unit": unit}
            for caption, (field, delimiter) in FIELDS.items():
                if match := re.search(r"(?:^|[，；])" + caption + f" ({NUMBER})" + delimiter, body):
                    value = float(match[1])
                    if math.isfinite(value):
                        if field in {"valid", "missing"}:
                            if value.is_integer() and value >= 0:
                                stat[field] = int(value)
                        else:
                            stat[field] = value
            segment["metrics"][key] = stat
            if "摘要已截短" in line:
                segment["truncated"] = True
        elif line:
            remainder.append(line)
    return segments, "\n".join(remainder)
