"""Public software inventory from the RP005 input of the exact selected board batch."""

import hashlib
import json
import re

from app.core.errors import AppError

PURPOSE = {
    "roboparty-all": "软件集合包",
    "roboparty-analyze": "数据分析",
    "roboparty-base": "基础环境",
    "roboparty-bms": "电池管理软件",
    "roboparty-camera": "相机",
    "roboparty-deploy": "运控部署",
    "roboparty-description": "机器人模型描述",
    "roboparty-dexhand": "灵巧手",
    "roboparty-imu": "IMU 驱动",
    "roboparty-inference": "推理程序",
    "roboparty-lidar": "激光雷达",
    "roboparty-motors": "电机驱动",
    "roboparty-onnxruntime": "推理运行库",
    "roboparty-rp-head": "头部模块",
    "roboparty-rp-server": "机器人服务",
    "roboparty-start": "启动程序",
    "robopi-addon": "主控扩展组件",
    "robopi-firmware": "主控固件包",
    "robopi-tui": "主控测试工具",
}
NAME = re.compile(r"(?:roboparty|robopi)-[a-z0-9][a-z0-9.+-]{0,54}")
VERSION = re.compile(r"[0-9][A-Za-z0-9.+:~-]{0,95}")


def inventory(tables, batch, robot):
    """Ignore other boots and previous batches, including older versions of the same package."""
    if not batch or not robot:
        return None
    for item in tables.get("board_assessments", ()):
        if item.get("sha256") != batch:
            continue
        assessment = json.loads(item["payload"])
        assessment.pop("assessed_at", None)
        if assessment.get("review_of"):
            continue
        raw = json.dumps(assessment, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
        if hashlib.sha256(raw).hexdigest() != batch:
            continue
        sha = assessment.get("inputs", {}).get("RP005")
        if not sha:
            continue
        for rec in tables.get("board_evidence", ()):
            if rec.get("plugin_id") != "RP005" or rec.get("sha256") != sha:
                continue
            raw = rec["payload"]
            if hashlib.sha256(raw.encode()).hexdigest() != sha:
                raise AppError("report_facts_invalid", "RP005 原件校验失败", 409)
            data = json.loads(raw)
            if data.get("robot_id") != robot or data.get("source_kind") != "ros2":
                continue
            details = data.get("details")
            packages = details.get("packages") if isinstance(details, dict) else None
            if not isinstance(packages, list) or not packages:
                continue
            rows = []
            for pkg in packages[:256]:
                if not isinstance(pkg, dict):
                    continue
                name, version = pkg.get("name"), pkg.get("version")
                if not isinstance(name, str) or not NAME.fullmatch(name):
                    continue
                if not isinstance(version, str) or not VERSION.fullmatch(version):
                    version = "—"
                rows.append((name, PURPOSE.get(name, "其他组件"), version))
            if rows:
                return dict(
                    rows=sorted(rows),
                    total=len(packages),
                    observed=data.get("created_at"),
                    sha256=sha,
                )
    return None
