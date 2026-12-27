"""InteractiveAgentBase.run_tool 必须经平台控制网关（批次1-8，评审 H-2）。

有总线（子进程模式）时直连 call_tool 会绕过网关的身份注入、风险分级与
chat_ops 审计；这里用假总线锁定路由契约：

- ok 回执 → 解包 result 返回
- pending 回执（写操作等确认）→ 本轮不执行，返回 failed
- error 回执 → 透传 error 文案
- 总线异常 → 兜底 failed，不抛
- 无总线 → 退回直连 call_tool（进程内调试豁免，声明一次）
"""

from __future__ import annotations

import pytest

from core.agent.base import AgentContext, AgentSpec
from core.agent.interactive_base import InteractiveAgentBase

pytestmark = pytest.mark.unit


def _agent(bus=None, direct_result=None, direct_exc=None):
    agent = InteractiveAgentBase(AgentSpec(id="t-agent", name="测试"))
    if bus is not None:
        agent._bus = bus

    async def fake_call_tool(tool_id, params=None):
        if direct_exc:
            raise direct_exc
        return direct_result

    agent.call_tool = fake_call_tool
    return agent


class _Bus:
    def __init__(self, receipt=None, exc=None):
        self.receipt = receipt
        self.exc = exc
        self.calls = []

    async def platform_call(self, tool, args=None, *, session_id="default",
                            user_id="default", timeout=300):
        self.calls.append({"tool": tool, "args": args,
                           "session_id": session_id, "user_id": user_id})
        if self.exc:
            raise self.exc
        return self.receipt


CTX = AgentContext(agent_id="t-agent", session_id="s1", user_id="u7")


@pytest.mark.asyncio
async def test_bus_path_routes_through_gateway():
    bus = _Bus(receipt={"status": "ok", "result": {"status": "success", "data": {"square": 25}}})
    agent = _agent(bus=bus)
    out = await agent.run_tool("calc-square", {"n": 5}, CTX)
    assert out == {"status": "success", "data": {"square": 25}}
    (call,) = bus.calls
    assert call["tool"] == "run_tool"
    assert call["args"] == {"tool_id": "calc-square", "params": {"n": 5},
                            "confirmed": True}
    # 归属必须来自本轮 ctx，而不是帧内自报的缺省值
    assert call["session_id"] == "s1" and call["user_id"] == "u7"


@pytest.mark.asyncio
async def test_pending_receipt_does_not_execute():
    bus = _Bus(receipt={"status": "pending", "op_id": "op-1"})
    agent = _agent(bus=bus)
    out = await agent.run_tool("t", {}, CTX)
    assert out["status"] == "failed" and "确认" in out["message"]


@pytest.mark.asyncio
async def test_error_receipt_passthrough():
    bus = _Bus(receipt={"status": "error", "error": "风险等级不足"})
    agent = _agent(bus=bus)
    out = await agent.run_tool("t", {}, CTX)
    assert out == {"status": "failed", "message": "风险等级不足"}


@pytest.mark.asyncio
async def test_bus_exception_becomes_failed():
    bus = _Bus(exc=RuntimeError("通道断开"))
    agent = _agent(bus=bus)
    out = await agent.run_tool("t", {}, CTX)
    assert out["status"] == "failed" and "通道断开" in out["message"]


@pytest.mark.asyncio
async def test_no_bus_falls_back_to_direct():
    agent = _agent(direct_result={"status": "success"})
    out = await agent.run_tool("t", {}, CTX)
    assert out == {"status": "success"}


@pytest.mark.asyncio
async def test_no_bus_direct_exception_becomes_failed():
    agent = _agent(direct_exc=RuntimeError("boom"))
    out = await agent.run_tool("t", {}, CTX)
    assert out["status"] == "failed" and "boom" in out["message"]


@pytest.mark.asyncio
async def test_error_receipt_keeps_detail():
    detail = {"text": "{\"steps\": []}"}
    bus = _Bus(receipt={"status": "error", "error": "执行失败: x", "detail": detail})
    agent = _agent(bus=bus)
    out = await agent.run_tool("t", {}, CTX)
    assert out == {"status": "failed", "message": "执行失败: x", "detail": detail}


@pytest.mark.asyncio
async def test_no_bus_failure_aligns_detail_from_data():
    agent = _agent(direct_result={"status": "failed", "message": "执行失败: x",
                                  "data": {"field": "p"}})
    out = await agent.run_tool("t", {}, CTX)
    assert out["status"] == "failed" and out["detail"] == {"field": "p"}


@pytest.mark.asyncio
async def test_failure_detail_card_default_off_and_hook_override():
    # 通用交互基类默认不发失败详情卡（避免把单一业务卡扩散到无关交互 Agent）
    agent = _agent()

    async def fake_run_tool(tool_id, params, ctx=None, run=None):
        return {"status": "failed", "message": "执行失败: x",
                "detail": {"text": "{\"steps\": []}"}}

    agent.run_tool = fake_run_tool
    tool = {"id": "city-info-query-agent", "name": "城市查询"}
    events = [e async for e in agent._execute_and_reply(CTX, tool, {}, {})]
    assert [e for e in events if e["event"] == "card"] == []
    errs = [e for e in events if e["event"] == "error"]
    assert errs and errs[0]["data"]["message"] == "执行失败: x"

    # 子类覆写钩子后才发卡；失败回执缺 detail 时回退到 data
    class _CardAgent(InteractiveAgentBase):
        def _failure_detail_card(self, tool_id, tool_name, msg, detail):
            if not isinstance(detail, dict):
                return None
            return {
                "type": "result-summary",
                "title": f"工具执行: {tool_name}",
                "summary": msg,
                "data": {"tool_id": tool_id,
                         "result": {"status": "failed", "message": msg,
                                    "data": detail}},
            }

    agent2 = _CardAgent(AgentSpec(id="t-card", name="测试"))

    async def fake_run_tool2(tool_id, params, ctx=None, run=None):
        return {"status": "failed", "message": "执行失败: y", "data": {"steps": []}}

    agent2.run_tool = fake_run_tool2
    events2 = [e async for e in agent2._execute_and_reply(CTX, tool, {}, {})]
    cards = [e for e in events2 if e["event"] == "card"]
    assert len(cards) == 1
    card = cards[0]["data"]
    assert card["type"] == "result-summary"
    assert card["data"]["tool_id"] == "city-info-query-agent"
    assert card["data"]["result"]["status"] == "failed"
    assert card["data"]["result"]["data"] == {"steps": []}


@pytest.mark.asyncio
async def test_run_id_passed_to_run_tool_and_direct_call(monkeypatch):
    bus = _Bus(receipt={"status": "ok", "result": {"status": "success"}})
    agent = _agent(bus=bus)
    await agent.run_tool("calc-square", {"n": 5}, CTX, run="r-abc")
    assert bus.calls[0]["args"] == {"tool_id": "calc-square", "params": {"n": 5},
                                    "confirmed": True, "run": "r-abc"}

    from core.executor.tool_executor import ToolExecutor

    seen = {}

    async def fake_execute(tool_id, params=None, timeout=None, code=None, *,
                           _ticket=None, run_id=None):
        seen.update({"tool_id": tool_id, "run_id": run_id})
        return {"status": "success"}

    monkeypatch.setattr(ToolExecutor, "execute", fake_execute)
    agent2 = _agent(direct_result={"status": "success"})
    out = await agent2.run_tool("t", {}, CTX, run="r-def")
    assert out == {"status": "success"}
    assert seen == {"tool_id": "t", "run_id": "r-def"}


@pytest.mark.asyncio
async def test_execute_and_reply_emits_run_and_passes_to_run_tool():
    agent = _agent()
    seen = {}

    async def fake_run_tool(tool_id, params, ctx=None, run=None):
        seen["tool_id"] = tool_id
        seen["run"] = run
        return {"status": "success", "output_format": "file", "message": "ok", "data": {}}

    agent.run_tool = fake_run_tool
    tool = {"id": "ptz-closed-loop-control", "name": "云台控制"}
    events = [e async for e in agent._execute_and_reply(CTX, tool, {}, {})]
    steps = [e["data"] for e in events
             if e["event"] == "step" and e["data"].get("id") == "call_tool"]
    running = next(s for s in steps if s["status"] == "running")
    run = running.get("run")
    assert isinstance(run, str) and len(run) == 32
    assert running.get("tool") == "ptz-closed-loop-control"
    assert seen["tool_id"] == "ptz-closed-loop-control"
    assert seen["run"] == run
    assert all(s.get("run") == run for s in steps)
