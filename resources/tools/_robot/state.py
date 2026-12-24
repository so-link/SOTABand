"""回执状态跟踪与完成判定。

契约出处：《机器狗智能体工具ToolSchema规范(1).md》第 1.2 节、§6.3；
《PROTOCOLV1.1.md》第 6 节。
规则：只有 final=true 才是终态；业务成功 = 终态 + code=OK + 证据等级达标。
"""
from __future__ import annotations

from dataclasses import dataclass

# 各工具的完成判定（证据等级要求与预算）
RULES = {
    "ptz_position_set": {"evidence": ("telemetry",), "poll_ms": 1500, "budget_ms": 25000},
    "ptz_move": {"evidence": ("gateway", "sdk", "telemetry"), "poll_ms": 500, "budget_ms": 5000},
    "ptz_zoom": {"evidence": ("gateway", "sdk", "telemetry"), "poll_ms": 500, "budget_ms": 5000},
    "ptz_center": {"evidence": ("telemetry",), "poll_ms": 1000, "budget_ms": 25000},
    "ptz_stop": {"evidence": ("gateway", "sdk", "telemetry"), "poll_ms": 500, "budget_ms": 5000},
    "photo_capture": {"evidence": ("gateway", "server"), "poll_ms": 1000, "budget_ms": 25000},
    "thermal_measure_once": {"evidence": ("telemetry", "server"), "poll_ms": 1000, "budget_ms": 25000},
}
DEFAULT_RULE = {"evidence": ("gateway",), "poll_ms": 1000, "budget_ms": 25000}


@dataclass(frozen=True)
class CompletionRule:
    terminal_evidence: frozenset
    poll_interval_ms: int
    budget_ms: int

    @classmethod
    def for_tool(cls, tool: str) -> "CompletionRule":
        raw = RULES.get(tool, DEFAULT_RULE)
        return cls(frozenset(raw["evidence"]), raw["poll_ms"], raw["budget_ms"])


def is_success(receipt: dict | None, rule: CompletionRule) -> bool:
    """终态 + code=OK + 证据等级达标。"""
    if not receipt:
        return False
    outcome = receipt.get("outcome") or {}
    if not outcome.get("final"):
        return False
    if outcome.get("phase") != "SUCCEEDED":
        return False
    if outcome.get("code") != "OK":
        return False
    return outcome.get("evidence") in rule.terminal_evidence
