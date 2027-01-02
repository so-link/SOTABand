"""机器人相关测试共用的小工具。"""
from __future__ import annotations

RESULT_FIELDS = (
    "request_id", "mission_id", "step_id", "tool", "phase", "final",
    "code", "message", "evidence", "observed_at", "data", "quality",
    "retryable", "warnings",
)


def is_complete(result: dict) -> bool:
    """14 字段齐全（原 resources/tools/_robot/result.py 的测试辅助断言）。"""
    return all(k in result for k in RESULT_FIELDS)
