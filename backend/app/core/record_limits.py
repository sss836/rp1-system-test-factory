"""Wire bytes, canonical summary bytes and decoded CSV characters are separate budgets."""

import csv

MIB = 1024**2
MOTOR_KEYS = frozenset(("SYS-003", "SYS-004"))
MAX_MOTOR_SUMMARY_BYTES = 2 * MIB
MAX_MOTOR_FIELD_CHARS = 2_097_152
MOTOR_COLUMNS = (13, 14, 16)
BASE_CSV_BYTES = 4 * MIB
MAX_CSV_BYTES = 64 * MIB
BASE_TRACE_BYTES = 8 * MIB
MAX_TRACE_BYTES = 192 * MIB
# csv's limit is process-wide. Never lower it between concurrent requests.
PLAN_FIELD_CHARS = csv.field_size_limit()
csv.field_size_limit(max(PLAN_FIELD_CHARS, MAX_MOTOR_FIELD_CHARS))


def motor_cells(row):
    return len(row) == 17 and row[4] == "SYS" and row[6] == "项目" and row[7] in MOTOR_KEYS
