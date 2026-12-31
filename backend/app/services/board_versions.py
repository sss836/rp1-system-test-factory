"""Normalize only device observations. Never extract values from the acceptance profile."""

import re

from app.core.errors import AppError

SERVICE = re.compile(r"roboparty-bms[：:]\s*([0-9]+\.[0-9]+\.[0-9]+)(?:-[0-9]+)?", re.ASCII)
BATTERY = re.compile(r"(?:BMS\s*)?固件版本(?:[：:]\s*|\s+)(0[xX][0-9A-Fa-f]{1,8})(?=$|[，。；;\s])")


def observations(rows):
    result = {"format": 1}
    for code, field, pattern in (
        ("RP005", "bms_service", SERVICE),
        ("RP022", "battery_firmware", BATTERY),
    ):
        text = rows.get("SYS-001/" + code, {}).get("actual_result", "")
        values = set()
        for line in text.splitlines():
            line = line.strip()
            if line.startswith(("本次冻结标准", "允许版本清单", "核对依据", "原报告结论")):
                break
            if field == "bms_service":
                hit = pattern.fullmatch(line)
                if hit and len(line) <= 96:
                    values.add(hit[1])
            else:
                hit = pattern.match(line)
                if hit and int(hit[1], 16):
                    values.add(f"0X{int(hit[1], 16):06X}")
        if len(values) > 1:
            raise AppError(
                "ledger_board_versions", f"SYS-001/{code} 同次版本记录冲突，请核对原件", 409
            )
        if values:
            result[field] = values.pop()
    return result
