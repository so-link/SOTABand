"""对话 Agent：云台工具按参数操作时的参数追问与归一化。"""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

from core.agent.base import AgentSpec

AGENT_PY = Path(__file__).resolve().parents[1] / "resources" / "agents" / "implementations" / "interactive_agent" / "agent.py"


def _agent():
    spec = importlib.util.spec_from_file_location("interactive_agent_param_guide_test", AGENT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.InteractiveAgent(AgentSpec(id="t-agent", name="测试"))


def test_ptz_operate_missing_params_are_asked():
    agent = _agent()
    tool = "ptz-closed-loop-control"
    assert [m["name"] for m in agent._robot_conditional_missing(tool, {}, "operate", [])] == ["action"]
    pos = {"action": "定位"}
    agent._normalize_robot_params(tool, pos, "operate")
    assert pos["action"] == "position"
    assert [m["name"] for m in agent._robot_conditional_missing(tool, pos, "operate", [])] == ["position_axes"]
    assert agent._robot_conditional_missing(tool, {"action": "position", "pan_deg": 30}, "operate", []) == []
    assert [m["name"] for m in agent._robot_conditional_missing(
        tool, {"action": "position", "pan_deg": None}, "operate", [])] == ["position_axes"]
    assert [m["name"] for m in agent._robot_conditional_missing(tool, {"action": "move"}, "operate", [])] == ["direction"]
    assert [m["name"] for m in agent._robot_conditional_missing(tool, {"action": "zoom"}, "operate", [])] == ["direction"]
    assert [m["name"] for m in agent._robot_conditional_missing(tool, {"action": "thermal"}, "operate", [])] == ["type", "points"]
    assert agent._robot_conditional_missing(tool, {}, "test", []) == []


def test_ptz_answer_normalization():
    agent = _agent()
    tool = "ptz-closed-loop-control"
    run = asyncio.run
    assert run(agent._extract_answer_params("定位", tool, {"name": "action", "type": "string"})) == {"action": "position"}
    assert run(agent._extract_answer_params("3", tool, {"name": "action", "type": "string"})) == {"action": "zoom"}
    assert run(agent._extract_answer_params(
        "pan_deg=30 tilt_deg=-10", tool, {"name": "position_axes", "type": "string"})) == {
        "pan_deg": 30.0, "tilt_deg": -10.0}
    assert run(agent._extract_answer_params(
        "上", tool, {"name": "direction", "type": "string", "desc": "转动方向"})) == {"direction": "up"}
    assert run(agent._extract_answer_params(
        "拉近", tool, {"name": "direction", "type": "string", "desc": "变焦方向"})) == {"direction": "in"}
    assert run(agent._extract_answer_params(
        "[420, 610, 600, 700]", tool, {"name": "points", "type": "list"})) == {"points": [420, 610, 600, 700]}
