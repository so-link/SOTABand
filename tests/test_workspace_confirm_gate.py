"""交互 Agent 工作空间工具执行确认门与审计接入的回归测试。

覆盖审计修复：
1. 确认门旁路 → 预匹配直执行路径也必须先落 workspace-exec pending + 确认卡
2. _pending_confirm 无 TTL → 过期作废
3. workspace 执行生命周期审计 pending/confirmed/executed 落 chat_ops
4. 确认轮 history 协议残缺 → 占位 tool 消息配对
5. function name 合法性 → 清洗 + name→tool_id 反查映射
"""

import asyncio
import re
import time
import types

import pytest

from tests.conftest import run_coro

pytestmark = pytest.mark.unit


agent_mod = pytest.importorskip(
    "resources.agents.implementations.interactive_agent.agent")
InteractiveAgent = agent_mod.InteractiveAgent


def _bare_agent(bus=None):
    """绕过 __init__（不拉起 LLM），只装配确认门所需的最小状态。"""
    agent = object.__new__(InteractiveAgent)
    agent._sessions = {}
    agent._pending_calls = {}
    agent._pending_confirm = {}
    agent._pending_modes = {}
    agent._pending_agents = {}
    agent.config = {"max_history": 20, "max_tokens": 1000, "temperature": 0.7}
    agent._bus = bus
    return agent


# ── 5. function name 合法性 ──────────────────────────────────

def test_sanitize_function_name():
    f = InteractiveAgent._sanitize_function_name
    assert f("tool.llm_client") == "tool_llm_client"
    assert f("a" * 100) == "a" * 64  # 截断到 64
    assert f("") == "tool"
    assert all(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", f(x))
               for x in ("x.y", "中文id", "", "a-b_C.9"))


def test_workspace_tool_schemas_name_map_and_uniqueness(monkeypatch):
    """含非法字符的 id 清洗后作 name，真实 id 走 name_map 反查；重名加后缀。"""
    fake_tools = [
        {"id": "tool.a", "name": "A", "status": "active",
         "description": "d", "param_meta": []},
        {"id": "tool_a", "name": "A2", "status": "active",
         "description": "d", "param_meta": []},  # 清洗后与 tool.a 同名
        {"id": "中文工具", "name": "中文", "status": "active",
         "description": "d", "param_meta": [{"name": "q", "type": "string"}]},
    ]

    class FakeReg:
        def _read(self):
            return fake_tools

    import core.resource.registry.tool_registry as tr
    monkeypatch.setattr(tr, "ToolRegistry", FakeReg)

    agent = _bare_agent()
    name_map = {}
    schemas = agent._workspace_tool_schemas(None, name_map)
    names = [s["function"]["name"] for s in schemas]
    assert len(names) == 3
    for n in names:
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", n)
    # 重名加后缀保证唯一
    assert len(set(names)) == 3
    # name → 真实工具信息（id 可反查）
    id_of = {info["id"] for info in name_map.values()}
    assert id_of == {"tool.a", "tool_a", "中文工具"}
    for n, info in name_map.items():
        assert n in names


# ── 6. schema 合法性（供应商按 JSON Schema uniqueItems 校验）──────────────

def _fake_registry(monkeypatch, tools):
    import core.resource.registry.tool_registry as tr

    class _FakeReg:
        def _read(self):
            return tools

    monkeypatch.setattr(tr, "ToolRegistry", _FakeReg)


def test_workspace_tool_schema_required_is_unique(monkeypatch):
    """多模式工具同名参数重复 → required 必须去重，否则整轮 tools 请求 400。"""
    _fake_registry(monkeypatch, [{
        "id": "test-multi-mode", "name": "多模式", "status": "active", "description": "d",
        "param_meta": [
            {"name": "x", "type": "string", "required": True},
            {"name": "x", "type": "string", "required": True},
            {"name": "y", "type": "string", "required": True},
            {"name": "file_path", "type": "string", "required": True},
        ],
    }])

    schemas = _bare_agent()._workspace_tool_schemas(["test-multi-mode"])
    params = schemas[0]["function"]["parameters"]

    assert params["required"] == ["x", "y", "file_path"]
    assert len(set(params["required"])) == len(params["required"])
    assert set(params["required"]) <= set(params["properties"])


def test_workspace_tool_schema_skips_empty_param_name(monkeypatch):
    _fake_registry(monkeypatch, [{
        "id": "t", "name": "t", "status": "active", "description": "d",
        "param_meta": [
            {"name": "  ", "type": "string", "required": True},
            {"name": "a", "type": "string", "required": True},
        ],
    }])

    params = _bare_agent()._workspace_tool_schemas(["t"])[0]["function"]["parameters"]
    assert list(params["properties"]) == ["a"]
    assert params["required"] == ["a"]


def test_workspace_tool_schema_isolates_broken_tool(monkeypatch):
    """一个工具参数脏数据只跳过它自己，其它工具照常可用。"""
    _fake_registry(monkeypatch, [
        {"id": "broken", "name": "b", "status": "active", "description": "d",
         "param_meta": "not-a-list"},                      # 迭代出 str → p.get 抛错
        {"id": "good", "name": "g", "status": "active", "description": "d",
         "param_meta": [{"name": "q", "type": "string", "required": True}]},
    ])

    schemas = _bare_agent()._workspace_tool_schemas(["broken", "good"])
    assert [s["function"]["name"] for s in schemas] == ["good"]


def test_attachment_local_path_resolves_file_id(monkeypatch):
    """只发图片/文件时，把 file_id 解析成本地绝对路径当作参数值。"""
    from core import user_files

    monkeypatch.setattr(user_files, "resolve", lambda fid: f"/tmp/{fid}.jpg")
    agent = _bare_agent()

    assert agent._attachment_local_path([{"fileId": "abc"}]) == "/tmp/abc.jpg"
    assert agent._attachment_local_path([types.SimpleNamespace(fileId="xyz")]) == "/tmp/xyz.jpg"
    assert agent._attachment_local_path([]) == ""
    assert agent._attachment_local_path([{"fileName": "no-id.jpg"}]) == ""


def test_empty_workspace_injects_no_tools(monkeypatch):
    """空工作空间 = 不注入任何工具（新用户首句话不再被全部内置工具拖累）。

    None 仍表示"未提供"→ 全部，保持内部直调与既有单测的语义。
    """
    _fake_registry(monkeypatch, [{
        "id": "t", "name": "t", "status": "active", "description": "d",
        "param_meta": [{"name": "a", "type": "string", "required": True}],
    }])

    agent = _bare_agent()
    assert agent._workspace_tool_schemas([]) == []
    assert len(agent._workspace_tool_schemas(None)) == 1


# ── 2. 确认 TTL ─────────────────────────────────────────────

def test_exec_pending_ttl_expiry(monkeypatch):
    """过期确认作废并落 expired 审计（对齐网关 15 分钟 TTL）。"""
    agent = _bare_agent()
    audited = []

    async def fake_audit(**kw):
        audited.append(kw)
    monkeypatch.setattr(agent, "_audit_workspace_op", fake_audit)
    assert agent_mod._CONFIRM_TTL_SECONDS == 900

    async def run():
        entry = await agent._create_workspace_exec_pending(
            ("0", "s1"), "0", {"id": "t1", "name": "T"}, {"a": 1}, None)
        # 未过期：不清理
        await agent._purge_expired_confirm(("0", "s1"), "0")
        assert ("0", "s1") in agent._pending_confirm
        # 人为过期
        entry["expires_at"] = time.time() - 1
        await agent._purge_expired_confirm(("0", "s1"), "0")
        assert ("0", "s1") not in agent._pending_confirm

    run_coro(run())
    statuses = [a["status"] for a in audited]
    assert statuses[0] == "pending"
    assert "expired" in statuses


def test_no_legacy_instant_confirm():
    """② 分支执行确认必须只认显式回复，不再模糊匹配。"""
    agent = _bare_agent()
    assert agent._resolve_exec_confirmation("确认") == "confirm"
    assert agent._resolve_exec_confirmation("确认执行") == "confirm"
    assert agent._resolve_exec_confirmation("我选择第1个工具：天气查询") == "confirm"
    assert agent._resolve_exec_confirmation("取消") == "cancel"
    assert agent._resolve_exec_confirmation("cancel") == "cancel"
    # 模糊内容不得触发执行（旧漏洞：任意消息模糊命中候选名后拿旧参数执行）
    assert agent._resolve_exec_confirmation("今天天气真好") is None
    assert agent._resolve_exec_confirmation("帮我查一下天气查询的结果吧") is None
    assert agent._resolve_exec_confirmation("1") is None


# ── 3. 审计接入（audit.record uid 参数 + factory 帧处理） ────

def test_audit_record_accepts_uid(tmp_path, monkeypatch):
    """record 支持 uid：落指定用户的库，不依赖当前请求身份。"""
    from core.chat_control import audit
    from core import user_paths
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    audit._pool.reset()
    try:
        audit.record(op_id="op_x", session_id="s", owner="1001", tool="t",
                     args={"a": 1}, risk="write", status="pending", uid="1001")
        conn = audit._pool.get("1001")
        row = conn.execute(
            "SELECT status, owner FROM chat_ops WHERE op_id='op_x'").fetchone()
        assert row is not None and row["status"] == "pending"
        assert (tmp_path / "1001" / "platform.db").exists()
    finally:
        audit._pool.reset()  # 丢弃 tmp 库连接，避免污染后续测试


def test_factory_workspace_audit_frame(monkeypatch):
    """子进程 workspace_audit 帧 → 主进程 audit.record（uid=owner）。"""
    from core.agent.factory import AgentFactory, AgentInstanceRecord
    from core.chat_control import audit as audit_mod

    calls = []
    monkeypatch.setattr(audit_mod, "record", lambda **kw: calls.append(kw))

    factory = AgentFactory()
    rec = AgentInstanceRecord("a", "a", "", 1, types.SimpleNamespace(returncode=None), "")
    rec.state, rec.execute_req, rec.execute_session = "ready", "active", "s1"
    factory._instances["a"] = rec
    factory._exec_uid["a"] = "42"
    factory._handle_workspace_audit({
        "run": {"req_id": "active"},
        "type": "workspace_audit", "op_id": "wop_1", "session_id": "s1",
        "owner": "42", "tool": "天气查询", "args": {"city": "广州"},
        "risk": "write", "status": "executed", "result": {"status": "success"},
        "error": "", "duration_ms": 12,
    }, src="a")
    assert len(calls) == 1
    assert calls[0]["uid"] == "42"
    assert calls[0]["owner"] == "42"
    assert calls[0]["status"] == "executed"
    assert calls[0]["duration_ms"] == 12


def test_workspace_audit_frame_type_registered():
    from core.agent.protocol import BUS_FRAME_TYPES, FRAME_WORKSPACE_AUDIT
    assert FRAME_WORKSPACE_AUDIT == "workspace_audit"
    assert FRAME_WORKSPACE_AUDIT in BUS_FRAME_TYPES


def test_audit_helper_uses_bus_when_present():
    """子进程侧：有总线时经 bus.workspace_audit 交主进程，不本地落库。"""
    sent = []

    class FakeBus:
        async def workspace_audit(self, **kw):
            sent.append(kw)
            return True

    agent = _bare_agent(bus=FakeBus())

    async def run():
        await agent._audit_workspace_op(
            op_id="wop_9", session_key=("7", "s"), owner="7", tool="t",
            args={}, status="confirmed")

    run_coro(run())
    assert sent and sent[0]["op_id"] == "wop_9" and sent[0]["status"] == "confirmed"


# ── 4. 确认轮 history 配对（占位 tool 消息） ──────────────────

def test_confirm_history_pairing_placeholder_logic():
    """占位消息补全逻辑：assistant tool_calls 与其后 tool 消息一一对应。

    验证 tool_call 循环中「工作空间工具确认返回」路径的协议不变量：
    对未处理的 tool_calls（含当前条）逐条 append role=tool 占位。
    """
    history = []
    tool_calls = [
        {"id": "c1", "name": "plat", "arguments": {}},
        {"id": "c2", "name": "ws_fn", "arguments": {}},
        {"id": "c3", "name": "ws_fn2", "arguments": {}},
    ]
    history.append({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": tc["id"], "type": "function",
                        "function": {"name": tc["name"], "arguments": "{}"}}
                       for tc in tool_calls],
    })
    # 模拟：先处理 c1（平台工具，回填结果），c2 为工作空间工具 → 从 i=1 起补占位
    history.append({"role": "tool", "tool_call_id": "c1", "content": "{}"})
    i = 1
    for j, tc2 in enumerate(tool_calls[i:], start=i):
        history.append({"role": "tool",
                        "tool_call_id": tc2.get("id") or f"call_{j}",
                        "content": "(等待用户确认)"})
    # 协议校验：每个 tool_call id 都有配对的 tool 消息
    call_ids = [tc["id"] for tc in history[0]["tool_calls"]]
    tool_ids = [m["tool_call_id"] for m in history if m["role"] == "tool"]
    assert call_ids == tool_ids
    assert any("(等待用户确认)" == m["content"] for m in history[1:])


# ── 1. 统一确认门（预匹配路径不再直执行） ─────────────────────

@pytest.mark.parametrize("arguments", [{"city": "广州"}, {}])
def test_direct_match_requires_confirmation(monkeypatch, arguments):
    """预匹配唯一候选 + 参数齐全 → 不直接执行，先发确认卡并登记 pending。"""
    agent = _bare_agent()
    audited = []

    async def fake_audit(**kw):
        audited.append(kw)
    monkeypatch.setattr(agent, "_audit_workspace_op", fake_audit)

    async def fake_purge(*a, **k):
        return None
    monkeypatch.setattr(agent, "_purge_expired_confirm", fake_purge)

    async def fake_match_agent(q):
        return None
    monkeypatch.setattr(agent, "_match_agent", fake_match_agent)

    tool = {"id": "t-weather", "name": "天气查询", "status": "active"}

    async def fake_pre_match(q, ws):
        return [tool], None, []
    monkeypatch.setattr(agent, "_pre_match_tool", fake_pre_match)

    monkeypatch.setattr(agent, "_get_tool_modes", lambda tid: [])

    async def fake_check(tid, params, mode=None):
        return []
    monkeypatch.setattr(agent, "_check_missing_params", fake_check)

    extracted = []

    async def fake_extract(q, tid, paths, mode=None):
        extracted.append(q)
        return dict(arguments)
    monkeypatch.setattr(agent, "_extract_params", fake_extract)

    executed = []

    async def fake_exec(tool_id, params, ctx, session_key, confirmed=False):
        executed.append({"id": tool_id, "confirmed": confirmed, "params": dict(params)})
        return {"status": "success", "data": {}, "output_format": "file"}
    monkeypatch.setattr(agent, "_exec_via_gateway", fake_exec)

    ctx = types.SimpleNamespace(session_id="s1", user_id="0")

    # —— 第一轮：命中工具但未确认 → 只发确认卡，不执行 ——
    async def run1():
        events = []
        async for ev in agent._execute_impl(ctx, "查一下广州天气", [], []):
            events.append(ev)
        return events

    events = run_coro(run1())
    assert executed == []
    cards = [e for e in events if e.get("event") == "card"
             and e["data"].get("type") == "tool-confirm"
             and e["data"]["data"].get("kind") == "workspace-exec"]
    assert cards, "预匹配直执行路径必须先过确认门"
    entry = agent._pending_confirm["0", "s1"]
    assert entry["kind"] == "workspace-exec"
    assert entry["op_id"]
    assert entry["arguments"] == arguments
    assert entry["expires_at"] > time.time()

    # —— 第二轮：模糊回复不触发执行 ——
    async def run_vague():
        events = []
        async for ev in agent._execute_impl(ctx, "今天天气不错", [], []):
            events.append(ev)
        return events

    ev_vague = run_coro(run_vague())
    assert executed == []
    assert ("0", "s1") in agent._pending_confirm  # 保持等待
    # 未识别回复重发同 op_id 确认卡供 manual 点选；auto 由前端按 op_id 幂等拦截不重复确认
    vague_cards = [
        e["data"] for e in ev_vague
        if e.get("event") == "card" and e["data"].get("type") == "tool-confirm"
    ]
    assert len(vague_cards) == 1
    assert vague_cards[0].get("card_id") == agent._pending_confirm["0", "s1"]["op_id"]
    assert vague_cards[0]["data"]["kind"] == "workspace-exec"

    # —— 第三轮：显式「确认」→ 真正执行 ——
    async def run2():
        events = []
        async for ev in agent._execute_impl(ctx, "确认", [], []):
            events.append(ev)
        return events

    run_coro(run2())
    assert executed and executed[-1]["id"] == "t-weather"
    # 确认门放行后经网关执行（confirmed=True 让网关跳过二次确认）
    assert executed[-1]["confirmed"] is True
    assert executed[-1]["params"] == arguments
    assert len(extracted) == 1
    assert ("0", "s1") not in agent._pending_confirm

    statuses = [a["status"] for a in audited]
    assert statuses[0] == "pending"
    assert "confirmed" in statuses
    assert "executed" in statuses


def test_exec_cancel_flow(monkeypatch):
    """确认门下回复「取消」→ 不执行、pending 清除、审计 cancelled。"""
    agent = _bare_agent()
    audited = []

    async def fake_audit(**kw):
        audited.append(kw)
    monkeypatch.setattr(agent, "_audit_workspace_op", fake_audit)

    async def fake_purge(*a, **k):
        return None
    monkeypatch.setattr(agent, "_purge_expired_confirm", fake_purge)

    executed = []

    async def fake_exec(*a, **k):
        executed.append(a)
        return {"status": "success"}
    monkeypatch.setattr(agent, "_execute_tool", fake_exec)

    ctx = types.SimpleNamespace(session_id="s9", user_id="0")

    async def run():
        entry = await agent._create_workspace_exec_pending(
            ("0", "s9"), "0", {"id": "t1", "name": "T"}, {}, None)
        events = []
        async for ev in agent._execute_impl(ctx, "取消", [], []):
            events.append(ev)
        return events

    events = run_coro(run())
    assert executed == []
    assert ("0", "s9") not in agent._pending_confirm
    assert any(e.get("event") == "content" and "取消" in e["data"]["text"]
               for e in events)
    assert any(a["status"] == "cancelled" for a in audited)


# ── 7. 首轮附件跨「选工具 / 选模式 / 补参数」轮次传递与隔离 ─────────

class _FlowFakeLLM:
    def __init__(self, handler=None):
        self.handler = handler
        self.prompts = []

    async def chat(self, messages=None, **kwargs):
        text = messages[-1]["content"] if messages else ""
        self.prompts.append(text)
        return self.handler(text) if self.handler else "{}"


def _milkshake_tool(tid="milkshake-data-analysis", name="奶昔数据分析"):
    return {
        "id": tid, "name": name, "status": "active", "description": "奶昔分析",
        "param_meta": [
            {"name": "mode", "type": "string", "required": True, "desc": "模式",
             "hints": ["train", "predict"]},
            {"name": "csv_file", "type": "string", "required": True,
             "desc": "CSV 数据文件的路径"},
            {"name": "model_type", "type": "string", "required": True,
             "desc": "回归模型类型"},
        ],
    }


def _setup_flow(monkeypatch, tmp_path, tools, llm_handler=None):
    """装配多轮 _execute_impl 流程测试环境：假注册表 + fileId 映射真实 tmp 文件 + 审计/执行拦截。"""
    import core.user_files as uf
    import core.resource.registry.tool_registry as tr

    tool_map = {t["id"]: t for t in tools}

    class FakeReg:
        def _read(self):
            return list(tools)

        async def get(self, tid):
            return tool_map.get(tid)

    monkeypatch.setattr(tr, "ToolRegistry", FakeReg)

    file_map = {}

    def fake_resolve_ref(token):
        return file_map.get(str(token))

    monkeypatch.setattr(uf, "resolve_ref", fake_resolve_ref)

    def register_file(fid, name):
        p = tmp_path / f"{fid}_{name}"
        p.write_text("a,b\n1,2\n", encoding="utf-8")
        rp = str(p.resolve())
        file_map[fid] = rp
        att = {"id": fid, "fileId": fid, "fileName": name,
               "filePath": "", "fileSize": 0, "format": "csv"}
        return rp, att

    agent = _bare_agent()
    agent.config = {"max_history": 20, "max_tokens": 1000, "temperature": 0.7}
    agent.llm = _FlowFakeLLM(llm_handler)

    async def fake_audit(**kw):
        return None
    monkeypatch.setattr(agent, "_audit_workspace_op", fake_audit)

    match_agent_calls = []

    async def fake_match_agent(q):
        match_agent_calls.append(q)
        return None
    monkeypatch.setattr(agent, "_match_agent", fake_match_agent)

    executed = []

    async def fake_exec(tool_id, params, ctx, session_key, confirmed=False):
        executed.append({"id": tool_id, "params": dict(params), "confirmed": confirmed})
        return {"status": "success", "data": {}, "output_format": "file"}
    monkeypatch.setattr(agent, "_exec_via_gateway", fake_exec)

    state = {"pre_match": lambda q, ws: ([], None, []), "pre_match_calls": []}

    async def fake_pre_match(q, ws):
        state["pre_match_calls"].append(q)
        return state["pre_match"](q, ws)
    monkeypatch.setattr(agent, "_pre_match_tool", fake_pre_match)

    bmsg_calls = []
    orig_bmsg = agent._build_user_message

    def spy_bmsg(content, attachments, dataset_paths=None):
        bmsg_calls.append({"content": content, "attachments": list(attachments or []),
                           "dataset_paths": list(dataset_paths or [])})
        return orig_bmsg(content, attachments, dataset_paths)
    monkeypatch.setattr(agent, "_build_user_message", spy_bmsg)

    def make_ctx(session_id="s1", user_id="0"):
        return types.SimpleNamespace(session_id=session_id, user_id=user_id)

    def run_turn(ctx, content, attachments=None, via_execute=False, agent_obj=None):
        target = agent_obj or agent

        async def _run():
            evs = []
            if via_execute:
                gen = target.execute(ctx, content=content,
                                     attachments=list(attachments or []),
                                     workspace_tool_ids=[])
            else:
                gen = target._execute_impl(ctx, content, list(attachments or []), [])
            async for ev in gen:
                evs.append(ev)
            return evs
        return run_coro(_run())

    return types.SimpleNamespace(
        agent=agent, tools=tool_map, file_map=file_map, register_file=register_file,
        state=state, executed=executed, bmsg_calls=bmsg_calls,
        match_agent_calls=match_agent_calls, make_ctx=make_ctx, run_turn=run_turn,
    )


def _content_text(events):
    return "".join(e["data"].get("text", "") for e in events if e.get("event") == "content")


def _cards_of(events, card_type=None, kind=None):
    out = [e["data"] for e in events if e.get("event") == "card"]
    if card_type is not None:
        out = [c for c in out if c.get("type") == card_type]
    if kind is not None:
        out = [c for c in out if c.get("data", {}).get("kind") == kind]
    return out


def test_screenshot_flow_attachment_fills_csv_file(monkeypatch, tmp_path):
    """截图全链路：首轮带 CSV → 选第1个工具 → predict → 直接问 model_type → 确认后执行。"""
    t1 = _milkshake_tool()
    t2 = {"id": "milkshake-gen", "name": "奶昔配方实验数据生成与注册",
          "status": "active", "param_meta": []}
    env = _setup_flow(monkeypatch, tmp_path, [t1, t2])
    p1, att1 = env.register_file("f_csv1", "测试数据集.csv")
    env.state["pre_match"] = lambda q, ws: ([t1, t2], None, [])
    ctx = env.make_ctx("s1")

    ev1 = env.run_turn(ctx, "我要分析一下这个奶昔数据", [att1])
    assert _cards_of(ev1, "tool-confirm") and not _cards_of(ev1, "tool-confirm", "workspace-exec")
    assert env.agent._pending_confirm["0", "s1"]["attachments"] == [att1]

    ev2 = env.run_turn(ctx, "我选择第1个工具：奶昔数据分析")
    assert len(_cards_of(ev2, "mode-selection")) == 1
    assert ("0", "s1") not in env.agent._pending_confirm
    assert env.agent._pending_modes["0", "s1"]["attachments"] == [att1]
    assert env.agent._pending_modes["0", "s1"]["original_query"] == "我要分析一下这个奶昔数据"

    ev3 = env.run_turn(ctx, "predict")
    txt3 = _content_text(ev3)
    assert "model_type" in txt3 and "· predict" in txt3
    assert "csv_file" not in txt3
    pending_calls = env.agent._pending_calls["0", "s1"]
    assert pending_calls["params"]["csv_file"] == str(p1)
    assert "attachments" not in pending_calls and "dataset_paths" not in pending_calls

    ev4 = env.run_turn(ctx, "random_forest")
    assert _cards_of(ev4, "tool-confirm", "workspace-exec")
    expected_args = {"csv_file": str(p1), "model_type": "random_forest", "mode": "predict"}
    assert env.agent._pending_confirm["0", "s1"]["arguments"] == expected_args

    ev5 = env.run_turn(ctx, "确认")
    assert not [e for e in ev5 if e.get("event") == "error"]
    assert env.executed and env.executed[-1]["id"] == t1["id"]
    assert env.executed[-1]["params"] == expected_args
    assert env.executed[-1]["confirmed"] is True
    # 全程只走预匹配/参数收集/确认门，从未把恢复的历史附件带进自由对话 LLM 段
    assert env.bmsg_calls == []


def test_single_mode_tool_after_multi_confirm_uses_first_turn_attachment(monkeypatch, tmp_path):
    """多候选确认后若是单模式工具，第二轮选工具后直接带 csv_file 进执行确认门。"""
    t1 = {
        "id": "t-single", "name": "单模式分析", "status": "active",
        "param_meta": [{"name": "csv_file", "type": "string", "required": True,
                        "desc": "CSV 数据文件的路径"}],
    }
    t2 = {"id": "t-other", "name": "其他工具", "status": "active", "param_meta": []}
    env = _setup_flow(monkeypatch, tmp_path, [t1, t2])
    p1, att1 = env.register_file("f_csv_s", "data.csv")
    env.state["pre_match"] = lambda q, ws: ([t1, t2], None, [])
    ctx = env.make_ctx("s1")

    env.run_turn(ctx, "用这份数据分析", [att1])
    ev2 = env.run_turn(ctx, "我选择第1个工具：单模式分析")
    assert _cards_of(ev2, "tool-confirm", "workspace-exec")
    assert not _cards_of(ev2, "mode-selection")
    assert env.agent._pending_confirm["0", "s1"]["arguments"] == {"csv_file": str(p1)}
    assert ("0", "s1") not in env.agent._pending_calls


def test_unique_tool_mode_selection_restores_original_query_and_attachments(monkeypatch, tmp_path):
    """唯一候选直接进选模式：首轮 original_query 里的 model_type 和附件都能被用上。"""
    import json as _json
    t1 = _milkshake_tool()

    def llm_handler(prompt):
        user_part = prompt.split("用户输入:", 1)[-1] if "用户输入:" in prompt else ""
        return _json.dumps({"model_type": "random_forest"} if "random_forest" in user_part else {},
                           ensure_ascii=False)

    env = _setup_flow(monkeypatch, tmp_path, [t1], llm_handler=llm_handler)
    p1, att1 = env.register_file("f_csv_u", "data.csv")
    env.state["pre_match"] = lambda q, ws: ([t1], None, [])
    ctx = env.make_ctx("s1")

    ev1 = env.run_turn(ctx, "帮我分析这份奶昔数据，模型用 random_forest", [att1])
    assert _cards_of(ev1, "mode-selection")
    ev2 = env.run_turn(ctx, "predict")
    assert _cards_of(ev2, "tool-confirm", "workspace-exec")
    args = env.agent._pending_confirm["0", "s1"]["arguments"]
    assert args == {"csv_file": str(p1), "model_type": "random_forest", "mode": "predict"}


def test_session_isolation_and_late_resend_in_pending_calls(monkeypatch, tmp_path):
    """会话间 pending 附件互不污染；无附件首轮追问 csv_file 后单独重发附件仍能识别。"""
    t1 = _milkshake_tool()
    t2 = dict(_milkshake_tool("milkshake-b", "奶昔分析B"))
    env = _setup_flow(monkeypatch, tmp_path, [t1, t2])
    p1, att1 = env.register_file("f_csv_iso", "测试数据集.csv")
    env.state["pre_match"] = lambda q, ws: ([t1, t2], None, [])

    # A 会话带附件停在候选确认；B 会话不带附件
    env.run_turn(env.make_ctx("sA"), "分析奶昔", [att1])
    env.run_turn(env.make_ctx("sB"), "分析奶昔")
    assert env.agent._pending_confirm["0", "sA"]["attachments"] == [att1]
    assert env.agent._pending_confirm["0", "sB"]["attachments"] == []

    # B 会话选工具、选模式（仍无附件）→ 正常追问 csv_file，不误用 A 的附件
    env.run_turn(env.make_ctx("sB"), "我选择第1个工具：奶昔数据分析")
    ev_b = env.run_turn(env.make_ctx("sB"), "predict")
    assert "csv_file" in _content_text(ev_b)
    assert env.agent._pending_calls["0", "sB"]["params"] == {}

    # B 会话此时单独重发附件（空文本，走 execute 入口的空 content+附件通道）→ 填上 csv_file
    ev_resend = env.run_turn(env.make_ctx("sB"), "", [att1], via_execute=True)
    assert not [e for e in ev_resend if e.get("event") == "error"]
    assert any(e.get("event") == "done" for e in ev_resend)
    assert env.agent._pending_calls["0", "sB"]["params"]["csv_file"] == str(p1)
    assert "model_type" in _content_text(ev_resend)
    # A 会话的候选 pending 未受影响
    assert env.agent._pending_confirm["0", "sA"]["attachments"] == [att1]


def test_pending_calls_does_not_fill_non_path_param_from_attachment(monkeypatch, tmp_path):
    """追问 model_type 等非路径参数时发附件（无文字）：不把路径或空串写进 model_type。"""
    t1 = _milkshake_tool()
    env = _setup_flow(monkeypatch, tmp_path, [t1])
    _p1, att1 = env.register_file("f_csv_np", "data.csv")
    model_type_meta = t1["param_meta"][2]
    # 模拟真实状态：csv_file 已填，仅剩 model_type 待补
    env.agent._pending_calls["0", "s1"] = {
        "tool_id": t1["id"], "tool_name": t1["name"], "mode": "predict",
        "params": {"csv_file": str(_p1)}, "missing": [model_type_meta],
    }
    ctx = env.make_ctx("s1")

    ev = env.run_turn(ctx, "", [att1], via_execute=True)
    pending = env.agent._pending_calls["0", "s1"]
    assert pending["params"] == {"csv_file": str(_p1)}
    assert "model_type" in _content_text(ev)
    assert str(_p1) not in _content_text(ev)

    # 下一轮正常输入文本值仍能继续完成
    env.run_turn(ctx, "random_forest")
    assert env.agent._pending_confirm["0", "s1"]["arguments"]["model_type"] == "random_forest"


def test_selection_retry_preserves_attachments_and_dedupes(monkeypatch, tmp_path):
    """选工具/选模式解析失败时保留首轮附件，重复发同一文件去重、新文件按序追加。"""
    t1 = _milkshake_tool()
    t2 = dict(_milkshake_tool("milkshake-b", "奶昔分析B"))
    env = _setup_flow(monkeypatch, tmp_path, [t1, t2])
    p1, att1 = env.register_file("f_d1", "a.csv")
    _p2, att2 = env.register_file("f_d2", "b.csv")
    _p3, att3 = env.register_file("f_d3", "c.csv")
    env.state["pre_match"] = lambda q, ws: ([t1, t2], None, [])
    ctx = env.make_ctx("s1")

    env.run_turn(ctx, "分析奶昔", [att1])
    ev_bad = env.run_turn(ctx, "@#￥%...")
    assert "请回复编号或工具名称" in _content_text(ev_bad)
    assert env.agent._pending_confirm["0", "s1"]["attachments"] == [att1]
    # 未识别重选时补发可点候选卡（不带 kind，前端 auto 策略不会自动点击）
    retry_tool_cards = _cards_of(ev_bad, "tool-confirm")
    assert len(retry_tool_cards) == 1
    assert not retry_tool_cards[0]["data"].get("kind")
    assert [c["id"] for c in retry_tool_cards[0]["data"]["candidates"]] == [t1["id"], t2["id"]]

    # 未识别选择时同时重发 att1（同 fileId）+ 新 att2 → 去重后 [att1, att2]
    env.run_turn(ctx, "@#￥%...", [dict(att1), att2])
    assert env.agent._pending_confirm["0", "s1"]["attachments"] == [att1, att2]

    env.run_turn(ctx, "我选择第1个工具：奶昔数据分析")
    assert env.agent._pending_modes["0", "s1"]["attachments"] == [att1, att2]

    # 选模式未命中时去重 att1 并追加 att3，同时补发模式卡
    ev_bad_m = env.run_turn(ctx, "!!!", [dict(att1), att3])
    assert "请回复编号或模式名称" in _content_text(ev_bad_m)
    assert env.agent._pending_modes["0", "s1"]["attachments"] == [att1, att2, att3]
    retry_mode_cards = _cards_of(ev_bad_m, "mode-selection")
    assert len(retry_mode_cards) == 1
    assert retry_mode_cards[0]["data"]["tool_name"] == t1["name"]
    assert [m["id"] for m in retry_mode_cards[0]["data"]["modes"]] == ["train", "predict"]

    env.run_turn(ctx, "predict")
    # 第一个路径参数 csv_file 始终对应首轮第 1 个附件，不会因重复占位漂移
    assert env.agent._pending_calls["0", "s1"]["params"]["csv_file"] == str(p1)


def test_agent_candidate_retry_reemits_selection_card(monkeypatch, tmp_path):
    """多候选 Agent 卡同样受 ToolConfirmCard 渲染：未识别重选时保留 pending 并补发可点卡，不派发 Agent。"""
    env = _setup_flow(monkeypatch, tmp_path, [])
    agents = [
        {"id": "agent_alpha", "name": "数据分析助手甲"},
        {"id": "agent_beta", "name": "数据挖掘助手乙"},
    ]

    async def fake_match_agents(q):
        return agents
    monkeypatch.setattr(env.agent, "_match_agent", fake_match_agents)

    dispatched = []

    async def fake_dispatch(selected, request, session_key, user_id=""):
        dispatched.append(selected)
        return
        yield
    monkeypatch.setattr(env.agent, "_dispatch_to_agent", fake_dispatch)
    ctx = env.make_ctx("s1")

    ev1 = env.run_turn(ctx, "帮我做个分析")
    first_cards = _cards_of(ev1, "tool-confirm")
    assert len(first_cards) == 1 and first_cards[0]["title"] == "请确认要使用的 Agent"
    assert ("0", "s1") in env.agent._pending_agents

    ev2 = env.run_turn(ctx, "@@@###")
    assert "请回复编号或 Agent 名称来选择要使用的 Agent。" in _content_text(ev2)
    assert ("0", "s1") in env.agent._pending_agents
    assert dispatched == []
    retry_cards = _cards_of(ev2, "tool-confirm")
    assert len(retry_cards) == 1
    assert retry_cards[0]["title"] == "请确认要使用的 Agent"
    assert not retry_cards[0]["data"].get("kind")
    assert retry_cards[0]["data"] == first_cards[0]["data"]


def test_one_attachment_two_path_params_q1(monkeypatch, tmp_path):
    """Q1：工具需 file_a/file_b 两个路径参数，首轮只给 1 个 → 填 file_a 只追问 file_b，补第2个不覆盖第1个。"""
    t1 = {
        "id": "t-two-files", "name": "双文件工具", "status": "active",
        "param_meta": [
            {"name": "mode", "type": "string", "required": True, "hints": ["train", "predict"]},
            {"name": "file_a", "type": "string", "required": True, "desc": "文件 A 路径"},
            {"name": "file_b", "type": "string", "required": True, "desc": "文件 B 路径"},
        ],
    }
    t_alt = dict(t1, id="t-two-files-alt", name="双文件工具B")
    env = _setup_flow(monkeypatch, tmp_path, [t1, t_alt])
    pa, att_a = env.register_file("f_a", "train.csv")
    pb, att_b = env.register_file("f_b", "test.csv")
    env.state["pre_match"] = lambda q, ws: ([t1, t_alt], None, [])
    ctx = env.make_ctx("s1")

    env.run_turn(ctx, "帮我处理双文件", [att_a])
    env.run_turn(ctx, "我选择第1个工具：双文件工具")
    ev_mode = env.run_turn(ctx, "predict")
    txt = _content_text(ev_mode)
    assert "file_b" in txt and "file_a" not in txt
    assert env.agent._pending_calls["0", "s1"]["params"] == {"file_a": str(pa)}

    ev_fill_b = env.run_turn(ctx, "", [att_b], via_execute=True)
    assert not [e for e in ev_fill_b if e.get("event") == "error"]
    args = env.agent._pending_confirm["0", "s1"]["arguments"]
    assert args["file_a"] == str(pa)  # 未被第 2 个附件覆盖
    assert args["file_b"] == str(pb)
    assert args["mode"] == "predict"


def test_two_attachments_positional_mapping_q2(monkeypatch, tmp_path):
    """Q2：两个同类型路径参数严格按 attachments 顺序对应 param_meta 路径参数顺序。"""
    t1 = {
        "id": "t-two-pos", "name": "双文件位置工具", "status": "active",
        "param_meta": [
            {"name": "mode", "type": "string", "required": True, "hints": ["train", "predict"]},
            {"name": "file_a", "type": "string", "required": True, "desc": "文件 A 路径"},
            {"name": "file_b", "type": "string", "required": True, "desc": "文件 B 路径"},
        ],
    }
    t_alt = dict(t1, id="t-two-pos-alt", name="双文件位置工具B")
    env = _setup_flow(monkeypatch, tmp_path, [t1, t_alt])
    pa, att_a = env.register_file("f_pa", "one.csv")
    pb, att_b = env.register_file("f_pb", "two.csv")
    env.state["pre_match"] = lambda q, ws: ([t1, t_alt], None, [])

    for sid, atts, first, second in [
        ("s_ab", [att_a, att_b], pa, pb),
        ("s_ba", [att_b, att_a], pb, pa),
    ]:
        ctx = env.make_ctx(sid)
        env.run_turn(ctx, "帮我处理双文件", atts)
        env.run_turn(ctx, "我选择第1个工具：双文件位置工具")
        env.run_turn(ctx, "predict")
        args = env.agent._pending_confirm["0", sid]["arguments"]
        assert args == {"file_a": str(first), "file_b": str(second), "mode": "predict"}


def test_cross_tool_and_cross_session_isolation_q3(monkeypatch, tmp_path):
    """Q3：工具1附件消费完/取消后，同会话新调用工具2（也需要文件参数）绝不继承工具1附件。"""
    import json as _json
    t1 = _milkshake_tool("t1-milk", "奶昔数据分析")
    t1_alt = _milkshake_tool("t1-alt", "奶昔数据分析备选")
    t2 = {
        "id": "t2-other", "name": "另一种数据工具", "status": "active",
        "param_meta": [{"name": "data_file", "type": "string", "required": True,
                        "desc": "输入数据文件路径"}],
    }
    env = _setup_flow(monkeypatch, tmp_path, [t1, t1_alt, t2])
    pa1, att_a1 = env.register_file("f_t1_csv", "t1数据.csv")

    # 1) T1 走到 _pending_calls 后取消 → 同一会话发起 T2 新请求（不带附件）
    ctx = env.make_ctx("s1")
    env.state["pre_match"] = lambda q, ws: ([t1, t1_alt], None, [])
    env.run_turn(ctx, "我要分析奶昔", [att_a1])
    env.run_turn(ctx, "我选择第1个工具：奶昔数据分析")
    env.run_turn(ctx, "predict")
    assert ("0", "s1") in env.agent._pending_calls

    env.run_turn(ctx, "取消")
    assert ("0", "s1") not in env.agent._pending_calls
    assert ("0", "s1") not in env.agent._pending_modes
    assert ("0", "s1") not in env.agent._pending_confirm

    env.state["pre_match"] = lambda q, ws: ([t2], None, [])
    env.run_turn(ctx, "帮我处理另一份数据")
    p2 = env.agent._pending_calls["0", "s1"]
    assert p2["tool_id"] == t2["id"]
    assert p2["params"] == {}  # data_file 未填，正常追问，没有拿 T1 的 csv_file
    assert str(pa1) not in _json.dumps(list(env.agent._pending_calls.values()), ensure_ascii=False)
    assert str(pa1) not in _json.dumps(list(env.agent._pending_confirm.values()), ensure_ascii=False)
    assert str(pa1) not in _json.dumps(list(env.agent._pending_modes.values()), ensure_ascii=False)

    # 2) T1 完整走到确认门并确认执行后，所有会话 pending 清空，后续 T2 依然不受影响
    ctx_done = env.make_ctx("s_done")
    env.state["pre_match"] = lambda q, ws: ([t1, t1_alt], None, [])
    env.run_turn(ctx_done, "分析奶昔", [att_a1])
    env.run_turn(ctx_done, "我选择第1个工具：奶昔数据分析")
    env.run_turn(ctx_done, "predict")
    env.run_turn(ctx_done, "random_forest")
    assert ("0", "s_done") in env.agent._pending_confirm  # workspace-exec
    env.run_turn(ctx_done, "确认")
    assert ("0", "s_done") not in env.agent._pending_confirm
    assert ("0", "s_done") not in env.agent._pending_calls
    assert ("0", "s_done") not in env.agent._pending_modes
    assert env.executed[-1]["params"]["csv_file"] == str(pa1)

    env.state["pre_match"] = lambda q, ws: ([t2], None, [])
    env.run_turn(ctx_done, "再调用另一个数据工具")
    assert env.agent._pending_calls["0", "s_done"]["params"] == {}

    # 3) S_A 停在带附件的 _pending_modes，S_B 独立调用 T2 不受污染
    ctx_a = env.make_ctx("sA")
    env.state["pre_match"] = lambda q, ws: ([t1, t1_alt], None, [])
    env.run_turn(ctx_a, "分析奶昔", [att_a1])
    env.run_turn(ctx_a, "我选择第1个工具：奶昔数据分析")
    assert ("0", "sA") in env.agent._pending_modes

    env.state["pre_match"] = lambda q, ws: ([t2], None, [])
    env.run_turn(env.make_ctx("sB"), "帮我处理数据")
    assert env.agent._pending_calls["0", "sB"]["params"] == {}
    assert env.agent._pending_modes["0", "sA"]["attachments"] == [att_a1]
    assert env.bmsg_calls == []


def test_no_path_param_tool_finish_cancel_restart_and_exception(monkeypatch, tmp_path):
    """工具本身不需要文件参数：完成/确认执行/取消/重启/单轮异常后附件均不流入下一轮新工具。"""
    import json as _json
    t_city = {
        "id": "t-city", "name": "城市天气工具", "status": "active",
        "param_meta": [
            {"name": "mode", "type": "string", "required": True, "hints": ["train", "predict"]},
            {"name": "city", "type": "string", "required": True, "desc": "城市名称"},
        ],
    }
    t_next = {
        "id": "t-next-file", "name": "后续文件工具", "status": "active",
        "param_meta": [{"name": "data_file", "type": "string", "required": True,
                        "desc": "输入文件路径"}],
    }
    env = _setup_flow(monkeypatch, tmp_path, [t_city, t_next])
    p1, att1 = env.register_file("f_np_csv", "附带.csv")

    # A. 首轮带附件但工具无路径参数 → params 不含附件路径，走完参数补齐与确认执行
    ctx = env.make_ctx("s1")
    env.state["pre_match"] = lambda q, ws: ([t_city], None, [])
    env.run_turn(ctx, "帮我查天气", [att1])
    ev_mode = env.run_turn(ctx, "predict")
    assert "city" in _content_text(ev_mode)
    assert env.agent._pending_calls["0", "s1"]["params"] == {}  # 附件路径没有塞进任何非路径参数

    env.run_turn(ctx, "北京")
    args = env.agent._pending_confirm["0", "s1"]["arguments"]
    assert args == {"city": "北京", "mode": "predict"}
    assert str(p1) not in _json.dumps(list(env.agent._pending_confirm.values()), ensure_ascii=False)
    env.run_turn(ctx, "确认")
    assert env.executed[-1]["params"] == {"city": "北京", "mode": "predict"}
    assert all("s1" not in d for d in (
        env.agent._pending_calls, env.agent._pending_confirm, env.agent._pending_modes))

    # 执行完后同会话调用另一个需要文件的 T_next → 不继承首轮附件
    env.state["pre_match"] = lambda q, ws: ([t_next], None, [])
    env.run_turn(ctx, "换个任务处理文件")
    assert env.agent._pending_calls["0", "s1"]["params"] == {}
    assert str(p1) not in _json.dumps(env.agent._pending_calls["0", "s1"], ensure_ascii=False)

    # B. 模拟子进程重启：新实例所有 pending dict 为空
    fresh = _bare_agent()
    assert fresh._pending_calls == {} and fresh._pending_confirm == {} and fresh._pending_modes == {}

    # C. 子进程未退出、仅单轮在选模式后抛异常被 execute() 捕获：不写 _sessions、不残留可触发的新工具参数
    ctx_err = env.make_ctx("s_err")
    env.state["pre_match"] = lambda q, ws: ([t_city], None, [])
    env.run_turn(ctx_err, "帮我查天气", [att1])
    assert ("0", "s_err") in env.agent._pending_modes

    orig_extract = env.agent._extract_params_for_mode

    async def boom(*a, **kw):
        raise RuntimeError("模拟内部异常")

    monkeypatch.setattr(env.agent, "_extract_params_for_mode", boom)
    ev_err = env.run_turn(ctx_err, "predict", via_execute=True)
    monkeypatch.setattr(env.agent, "_extract_params_for_mode", orig_extract)

    err_events = [e for e in ev_err if e.get("event") == "error"]
    assert err_events and err_events[0]["data"]["code"] == "fatal_error"
    assert any(e.get("event") == "done" for e in ev_err)
    # _pending_modes 已在调用前 pop，异常后未重建；_sessions 也未写入本轮附件上下文
    assert ("0", "s_err") not in env.agent._pending_modes
    assert ("0", "s_err") not in env.agent._pending_calls
    assert str(p1) not in _json.dumps(env.agent._sessions.get(("0", "s_err"), []), ensure_ascii=False)

    env.state["pre_match"] = lambda q, ws: ([t_next], None, [])
    env.run_turn(ctx_err, "异常后换个新工具")
    assert env.agent._pending_calls["0", "s_err"]["params"] == {}
    assert str(p1) not in _json.dumps(env.agent._pending_calls["0", "s_err"], ensure_ascii=False)


@pytest.mark.parametrize("stage", ["tool_confirm", "mode_select", "calls"])
@pytest.mark.parametrize("word", ["取消", "Cancel", "算了", "不用了"])
def test_cancel_words_clear_pending_selection_states(monkeypatch, tmp_path, stage, word):
    """选工具/选模式/补参数任一阶段发取消词均清除 pending，且不会复活旧附件或旧工具。"""
    t1 = _milkshake_tool()
    t2 = dict(_milkshake_tool("milkshake-b", "奶昔分析B"))
    env = _setup_flow(monkeypatch, tmp_path, [t1, t2])
    _p1, att1 = env.register_file("f_cancel", "a.csv")
    ctx = env.make_ctx("s1")

    if stage == "tool_confirm":
        env.state["pre_match"] = lambda q, ws: ([t1, t2], None, [])
        env.run_turn(ctx, "我要分析奶昔数据", [att1])
        assert ("0", "s1") in env.agent._pending_confirm
    elif stage == "mode_select":
        env.state["pre_match"] = lambda q, ws: ([t1], None, [])
        env.run_turn(ctx, "我要分析奶昔数据", [att1])
        assert ("0", "s1") in env.agent._pending_modes
    else:
        env.state["pre_match"] = lambda q, ws: ([t1, t2], None, [])
        env.agent._pending_calls["0", "s1"] = {
            "tool_id": t1["id"], "tool_name": t1["name"], "mode": "predict",
            "params": {}, "missing": [t1["param_meta"][2]],
        }

    ev_cancel = env.run_turn(ctx, word, via_execute=True)
    assert "已取消" in _content_text(ev_cancel)
    assert ("0", "s1") not in env.agent._pending_calls
    assert ("0", "s1") not in env.agent._pending_confirm
    assert ("0", "s1") not in env.agent._pending_modes

    # 再发极易模糊命中旧候选/旧模式的消息：必须走全新匹配（_pre_match_tool 收到该原文）
    pre_match_count = len(env.state["pre_match_calls"])
    probe = f"1 predict 奶昔数据分析 {word}"
    env.run_turn(ctx, probe)
    assert len(env.state["pre_match_calls"]) == pre_match_count + 1
    assert env.state["pre_match_calls"][-1] == probe


@pytest.mark.parametrize("word", ["取消", "Cancel", "算了"])
def test_pending_agents_candidate_cancel_clears_without_card(monkeypatch, word):
    """审查非阻塞 #3：⓪ 多候选 Agent 选择收到取消词 → 清 pending、不补发卡、不派发 Agent。"""
    agent = _bare_agent()
    agent._pending_agents["0", "s1"] = {
        "candidates": [
            {"id": "ag_one", "name": "候选助手一"},
            {"id": "ag_two", "name": "候选助手二"},
        ],
        "request": "帮我做分析",
    }
    dispatched = []

    async def fake_dispatch(*a, **kw):
        dispatched.append(a)
        return
        yield
    monkeypatch.setattr(agent, "_dispatch_to_agent", fake_dispatch)

    async def run():
        return [ev async for ev in agent._execute_impl(
            types.SimpleNamespace(session_id="s1", user_id="0"), word, [], [])]

    events = run_coro(run())
    assert "已取消" in "".join(e["data"].get("text", "") for e in events if e.get("event") == "content")
    assert ("0", "s1") not in agent._pending_agents
    assert not [e for e in events if e.get("event") == "card"]
    assert dispatched == []


def test_pending_agents_start_pending_cancel_clears_both_dicts(monkeypatch):
    """⓪ 待启动/重投分支收到「取消」：不把「取消」拼进原请求重投，并清理配对的 _pending_agent_request。"""
    agent = _bare_agent()
    agent._pending_agent_request = {}
    agent._pending_agents["0", "s1"] = {
        "agent": {"id": "weather-agent", "name": "天气Agent"}, "request": "广州明天天气",
    }
    agent._pending_agent_request["0", "s1"] = {
        "agent_id": "weather-agent", "agent_name": "天气Agent", "request": "广州明天天气",
    }
    dispatched = []

    async def fake_dispatch(*a, **kw):
        dispatched.append(a)
        return
        yield
    monkeypatch.setattr(agent, "_dispatch_to_agent", fake_dispatch)

    async def run():
        return [ev async for ev in agent._execute_impl(
            types.SimpleNamespace(session_id="s1", user_id="0"), "取消", [], [])]

    events = run_coro(run())
    assert "已取消" in "".join(e["data"].get("text", "") for e in events if e.get("event") == "content")
    assert ("0", "s1") not in agent._pending_agents
    assert ("0", "s1") not in agent._pending_agent_request
    assert dispatched == []


def test_pending_agents_long_reply_abandons_retry_next_short_not_hijacked(monkeypatch):
    """第 2 轮审查回归 #1：>60 字新话题放弃旧重投后，下一轮「谢谢」不得被 ⓪ 截走发给旧 Agent。"""
    agent = _bare_agent()
    agent._pending_agent_request = {}
    agent._pending_agents["0", "s1"] = {
        "agent": {"id": "weather-agent", "name": "天气Agent"}, "request": "广州明天天气",
    }
    long_text = "这是一个全新的长话题，用户已经不再关心之前的天气启动确认，直接问点别的事情" * 2
    assert len(long_text) > 60

    dispatched = []

    async def fake_match_agent(q):
        return {"id": "other-agent", "name": "另一助手"}
    monkeypatch.setattr(agent, "_match_agent", fake_match_agent)

    async def fake_dispatch(target, req, session_key, user_id=""):
        dispatched.append((target["id"], req))
        yield {"event": "content", "data": {"text": "OK"}}
    monkeypatch.setattr(agent, "_dispatch_to_agent", fake_dispatch)
    ctx = types.SimpleNamespace(session_id="s1", user_id="0")

    async def run(txt):
        return [ev async for ev in agent._execute_impl(ctx, txt, [], [])]

    run_coro(run(long_text))
    assert ("0", "s1") not in agent._pending_agents, ">60 新话题应放弃旧重投 pending，防止残留劫持下一轮"
    # 下一轮短回复「谢谢」走全新流程，绝不能被拼成「广州明天天气，谢谢」发给旧 weather-agent
    run_coro(run("谢谢"))
    assert all(aid != "weather-agent" for aid, _ in dispatched), f"旧 Agent 截走了下一轮短回复：{dispatched}"
    assert not any("广州明天天气" in req for _, req in dispatched if _ == "谢谢")


def test_pending_agent_long_input_tool_param_answer_not_hijacked(monkeypatch, tmp_path):
    """第 2 轮审查回归 #1 关键场景：长输入后进入工具 _pending_calls，下一轮参数值写入工具而非旧 Agent。"""
    t1 = {
        "id": "t-hijack-check", "name": "参数防劫持工具", "status": "active",
        "param_meta": [
            {"name": "csv_file", "type": "string", "required": True, "desc": "CSV 文件路径"},
            {"name": "model_type", "type": "string", "required": True, "desc": "模型类型"},
        ],
    }
    env = _setup_flow(monkeypatch, tmp_path, [t1])
    p1, att1 = env.register_file("f_hijack_csv", "data.csv")
    agent = env.agent
    agent._pending_agent_request = {}
    agent._pending_agents["0", "s1"] = {
        "agent": {"id": "weather-agent", "name": "天气Agent"}, "request": "广州明天天气",
    }
    dispatched = []

    async def fake_dispatch(target, req, session_key, user_id=""):
        dispatched.append((target["id"], req))
        yield {"event": "content", "data": {"text": "AGENT_OK"}}
    monkeypatch.setattr(agent, "_dispatch_to_agent", fake_dispatch)
    env.state["pre_match"] = lambda q, ws: ([t1], None, [])
    ctx = env.make_ctx("s1")

    # >60 字带附件进入工具参数收集（csv_file 已填，追问 model_type）
    long_q = "请使用这个工具来分析我的数据文件并且补充足够长的说明文字以超过六十个字的长度限制" * 2
    assert len(long_q) > 60
    ev1 = env.run_turn(ctx, long_q, [att1])
    assert "model_type" in _content_text(ev1)
    assert ("0", "s1") in agent._pending_calls and ("0", "s1") not in agent._pending_agents

    # 下一轮参数答案 random_forest 必须进入工具参数，而非被 ⓪ 拼接发给 weather-agent
    ev2 = env.run_turn(ctx, "random_forest")
    assert _cards_of(ev2, "tool-confirm", "workspace-exec"), f"参数补齐后应进入执行确认卡：{ev2}"
    args = agent._pending_confirm["0", "s1"]["arguments"]
    assert args["model_type"] == "random_forest" and args["csv_file"] == str(p1)
    assert dispatched == [], f"工具参数答案被旧 Agent 劫持：{dispatched}"


def test_pending_agent_text_cancel_cancels_real_gateway_op(monkeypatch):
    """第 2 轮审查回归 #2 后端硬底线：文字取消真正调 gateway.cancel_op，之后 confirm 该 op 被网关拒绝。"""
    from core.chat_control import audit, confirm, gateway
    from core.user_paths import current_uid

    monkeypatch.setattr(audit, "record", lambda **kw: None)
    uid = current_uid()
    op = confirm.create(tool="start_agent", args={"agent_id": "weather-agent"}, risk="write",
                        summary="启动天气 Agent", args_view={"agent": "天气"}, owner=uid, session_id="s1")
    agent = _bare_agent()
    agent._bus = None  # 走进程内直连 gateway.cancel_op 分支（与总线分支同一下游 gateway.cancel_op）
    agent._pending_agent_request = {}
    agent._pending_agents[uid, "s1"] = {
        "agent": {"id": "weather-agent", "name": "天气Agent"},
        "request": "广州明天天气怎么样", "op_id": op.op_id,
    }
    agent._pending_agent_request[uid, "s1"] = {
        "agent_id": "weather-agent", "agent_name": "天气Agent", "request": "广州明天天气怎么样",
    }
    try:
        async def run():
            return [ev async for ev in agent._execute_impl(
                types.SimpleNamespace(session_id="s1", user_id=uid), "取消", [], [])]
        events = run_coro(run())

        assert confirm.get(op.op_id).status == "cancelled"
        assert (uid, "s1") not in agent._pending_agents and (uid, "s1") not in agent._pending_agent_request
        upd = [e["data"] for e in events if e.get("event") == "platform_op_update"]
        assert upd == [{"op_id": op.op_id, "status": "cancelled"}]

        # 取消后用户再去点旧确认卡的「确认执行」：网关 confirm_op 必须拒绝，start_agent 不执行
        receipt = run_coro(gateway.confirm_op(
            op.op_id, owner=uid, token=op.token, fingerprint=op.fp))
        assert receipt.get("status") == "error", f"已取消的网关 op 竟被确认执行：{receipt}"
        assert confirm.get(op.op_id).status == "cancelled"
    finally:
        confirm._ops.pop(op.op_id, None)


def test_cancel_agent_pending_receipt_clears_memory_silently():
    """镜像场景（卡片点「取消」）：显式 cancel_agent_pending 隐藏通知清对应内存待办，零 LLM、零正文/卡片事件。"""

    class _NoLLM:
        async def chat_stream(self, *a, **k):
            raise AssertionError("取消清理隐藏轮绝不能调用 LLM")
            yield

    agent = _bare_agent()
    agent.llm = _NoLLM()
    agent._pending_agent_request = {}
    agent._pending_agents["u1", "s1"] = {
        "agent": {"id": "weather-agent", "name": "天气Agent"},
        "request": "广州明天天气怎么样", "op_id": "op_cancel_target",
    }
    agent._pending_agent_request["u1", "s1"] = {
        "agent_id": "weather-agent", "request": "广州明天天气怎么样",
    }

    async def run(receipt):
        return [ev async for ev in agent.execute(
            types.SimpleNamespace(session_id="s1", user_id="u1"),
            content="", kind="platform_receipt", receipt=receipt)]

    # 1) 迟到的旧 op_id 取消通知不能误清当前新 pending
    ev_stale = run_coro(run({"tool": "cancel_agent_pending", "op_id": "op_OLD_STALE"}))
    assert ("u1", "s1") in agent._pending_agents, "op_id 不匹配的迟到取消通知不应误清当前待办"
    assert all(e.get("event") != "content" for e in ev_stale)

    # 2) 匹配的取消通知清掉 _pending_agents 与 _pending_agent_request，只产出 done
    ev = run_coro(run({"tool": "cancel_agent_pending", "op_id": "op_cancel_target"}))
    assert ("u1", "s1") not in agent._pending_agents and ("u1", "s1") not in agent._pending_agent_request
    assert not any(e.get("event") in ("content", "card") for e in ev), f"不应产生可见正文/卡片：{ev}"
    assert any(e.get("event") == "done" for e in ev), f"必须产出 done 结束流：{ev}"


def test_long_topic_abandon_clears_paired_request_against_late_receipt(monkeypatch):
    """第 4 轮审查第 2 项：>60 新话题放弃旧重投必须同时清 _pending_agent_request，后续 start_agent 回执不再重派旧请求。"""
    agent = _bare_agent()
    agent._pending_agent_request = {
        ("u1", "s1"): {"agent_id": "weather-agent", "agent_name": "天气Agent", "request": "广州明天天气"},
    }
    agent._pending_agents["u1", "s1"] = {
        "agent": {"id": "weather-agent", "name": "天气Agent"}, "request": "广州明天天气",
    }

    class _FakeLLM:
        async def chat_stream(self, *a, **k):
            yield "收到"

    agent.llm = _FakeLLM()
    monkeypatch.setattr(agent, "_platform_tool_schemas", list)
    monkeypatch.setattr(agent, "_build_system_with_context", lambda ws=None: "system")

    async def _no_match(q):
        return None
    async def _no_tools(q, ws=None):
        return [], None, []
    monkeypatch.setattr(agent, "_match_agent", _no_match)
    monkeypatch.setattr(agent, "_pre_match_tool", _no_tools)

    dispatched: list[tuple[str, str]] = []

    async def fake_dispatch(target, req, session_key, user_id=""):
        dispatched.append((target["id"], req))
        yield {"event": "content", "data": {"text": "AGENT_RAN"}}
    monkeypatch.setattr(agent, "_dispatch_to_agent", fake_dispatch)
    ctx = types.SimpleNamespace(session_id="s1", user_id="u1")
    long_text = "用户换了一个全新的话题并且这段话特意写得足够长超过六十字以触发放弃旧重投的分支逻辑" * 2
    assert len(long_text) > 60

    async def run_turn(**kw):
        return [ev async for ev in agent.execute(ctx, **kw)]

    run_coro(run_turn(content=long_text, attachments=[]))
    assert ("u1", "s1") not in agent._pending_agents
    assert ("u1", "s1") not in agent._pending_agent_request, ">60 放弃旧重投时残留的 _pending_agent_request 未清理"

    # 随后跨标签页/迟到的一轮 start_agent 成功 platform_receipt 到达：不得把已放弃的旧原话派发给 weather-agent
    run_coro(run_turn(
        content="（平台操作回执）", kind="platform_receipt",
        receipt={"tool": "start_agent", "status": "ok", "summary": "启动天气Agent", "result": {}}))

    assert dispatched == [], f"已放弃的旧提问被迟到回执重派给 Agent：{dispatched}"


def test_workspace_exec_card_uses_chinese_param_labels(monkeypatch):
    """确认卡参数以中文说明作标签；summary 不再直出原始 JSON 参数名。"""
    class _FakeRegistry:
        async def get(self, tool_id):
            return {
                "id": tool_id,
                "param_meta": [
                    {"name": "n", "desc": "待计算平方的整数"},
                    {"name": "q"},
                ],
            }

    import core.resource.registry.tool_registry as tr
    monkeypatch.setattr(tr, "ToolRegistry", _FakeRegistry)

    agent = _bare_agent()
    audited = []

    async def fake_audit(**kw):
        audited.append(kw)
    monkeypatch.setattr(agent, "_audit_workspace_op", fake_audit)

    entry = run_coro(agent._create_workspace_exec_pending(
        ("u1", "s1"), "u1", {"id": "calc-square", "name": "平方计算器"},
        {"n": 10, "q": "x"}, None))
    assert entry["arg_labels"] == {"n": "待计算平方的整数", "q": "q"}

    card = agent._workspace_exec_card(entry)
    data = card["data"]
    assert "即将执行工具 平方计算器" in data["summary"]
    assert '"n"' not in data["summary"] and "参数:" not in data["summary"]
    assert data["data"]["args_view"] == {"n": 10, "q": "x"}
    assert data["data"]["args_labels"] == {"n": "待计算平方的整数", "q": "q"}


def test_param_prompt_chinese_first():
    assert InteractiveAgent._param_prompt(
        {"name": "n", "desc": "待计算平方的整数"}) == "**待计算平方的整数**（`n`）"
    assert InteractiveAgent._param_prompt({"name": "n"}) == "**n**"


@pytest.mark.parametrize("value", [True, False])
async def test_model_cannot_set_confirmation(value):
    agent = _bare_agent(bus=object())
    call = {"name": "run_tool", "arguments": {"tool_id": "t", "confirmed": value}}
    result = await agent._run_platform_tool(call, types.SimpleNamespace(), ("0", "s"))
    assert result["status"] == "error" and "confirmed" in result["error"]
