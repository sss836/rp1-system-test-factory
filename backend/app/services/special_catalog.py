"""Shared titles without any archive or database dependencies."""

ZERO = "SYS-006"
ZERO_NAME = "软件归零与刻线核对"
SCOPE = ("serial_number", "robot_id", "model", "source_kind")
NAMES = {"SYS-014": "Wi-Fi 连接测试", "SYS-015": "机器人 AP 热点"}


def display_zero(name):
    return "软件归零测试" if name == ZERO_NAME else name
