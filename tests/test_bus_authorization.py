"""Agent 通信总线越权/串号修复回归

覆盖两个审计发现：
1. /api/agent/bus/call、/bus/publish 此前不走 _visible_agent 闸门，
   任何登录用户可按 id RPC 他人正在运行的私有 Agent。
2. 被调侧 RPC 轮曾把帧内自报的 from（agent 名）当 user_id 塞进
   AgentContext，且不覆写 SOTABAND_USER_ID——共享进程里 RPC 触发的
   工具沿用上一个 execute 轮残留身份落盘（串号）。
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from tests.conftest import run_coro  # noqa: F401

pytestmark = pytest.mark.unit

from fastapi.testclient import TestClient

from core import user_paths
from core import auth as auth_mod


REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    """用户目录根、用户表、令牌密钥指向临时位置；总线路由表用后清理。"""
    from core.agent.factory import agent_factory
    from core.chat_control import audit
    from core.cron import store as cron_store
    from core.observability import chat_store, task_history
    from core import user_prefs, user_files

    root = tmp_path / "SB-USER"
    (root / "0").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", root)
    monkeypatch.setattr(auth_mod, "USERS_DIR", tmp_path / "auth")
    monkeypatch.setattr(auth_mod, "USERS_FILE", tmp_path / "auth" / "users.json")
    monkeypatch.setattr(auth_mod, "SECRET_FILE", tmp_path / "auth" / "secret.key")
    monkeypatch.delenv("SOTABAND_AUTH_SECRET", raising=False)
    monkeypatch.delenv("SOTABAND_USER_ID", raising=False)
    monkeypatch.setenv("SOTABAND_ROOT_USERNAME", "root")
    monkeypatch.setenv("SOTABAND_ROOT_PASSWORD", "sup3r-secret-pw")

    pools = [
        user_files._pool, chat_store._pool, task_history._pool,
        audit._pool, cron_store._pool, user_prefs._pool,
    ]
    for p in pools:
        p.reset()
    saved_subs = dict(agent_factory._subscribers)
    agent_factory._subscribers.clear()
    yield
    agent_factory._subscribers.clear()
    agent_factory._subscribers.update(saved_subs)
    for p in pools:
        p.reset()


@pytest.fixture
def client():
    from app.main import app

    return TestClient(app, base_url="http://127.0.0.1")


@pytest.fixture
def tokens():
    from core.auth import authenticate, create_user, issue_token

    root = authenticate("root", "sup3r-secret-pw")
    create_user("alice", "alice-password")
    alice = authenticate("alice", "alice-password")
    return {"root": issue_token(root), "alice": issue_token(alice)}


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _make_bob():
    from core.auth import authenticate, create_user, issue_token

    create_user("bob", "bob-password")
    return issue_token(authenticate("bob", "bob-password"))


def _register_agent(client, token, agent_id):
    return client.post(
        "/api/agent/register", headers=_bearer(token),
        json={
            "specMd": f"---\nid: {agent_id}\nname: {agent_id}\nrole: task\n---\n\n# {agent_id}\n",
            "agentId": agent_id, "agentName": agent_id, "role": "task",
        },
    )


# ── /bus/call 可见性闸门 ──

def test_bus_call_rejects_invisible_agent(client, tokens, monkeypatch):
    """他人私有 Agent：bus/call 一律 404（与详情/启停/删除同一闸门）。"""
    import app.api.routes.agent_routes as ar

    bob = _make_bob()
    assert _register_agent(client, tokens["alice"], "agent-alice").status_code == 200

    called: dict = {}

    async def fake_call_agent(from_agent, to, method, params=None, timeout=60,
                              caller_uid=None):
        called["to"] = to
        return {"ok": True, "result": "should-not-reach"}

    monkeypatch.setattr(ar.agent_factory, "call_agent", fake_call_agent)

    r = client.post("/api/agent/bus/call", headers=_bearer(bob),
                    json={"to": "agent-alice", "method": "execute", "from": "main"})
    assert r.status_code == 404, r.text
    assert "to" not in called  # 闸门在路由之前，RPC 未发出


def test_bus_call_injects_server_side_caller_uid(client, tokens, monkeypatch):
    """执行身份由服务端按登录用户注入；请求体自报的 from 不参与身份。"""
    import app.api.routes.agent_routes as ar

    assert _register_agent(client, tokens["alice"], "agent-alice-uid").status_code == 200

    captured: dict = {}

    async def fake_call_agent(from_agent, to, method, params=None, timeout=60,
                              caller_uid=None):
        captured["from"] = from_agent
        captured["caller_uid"] = caller_uid
        return {"ok": True, "result": {}}

    monkeypatch.setattr(ar.agent_factory, "call_agent", fake_call_agent)

    # 客户端谎称 from 是超管身份"0"——uid 仍必须是登录用户 alice
    r = client.post("/api/agent/bus/call", headers=_bearer(tokens["alice"]),
                    json={"to": "agent-alice-uid", "method": "execute", "from": "0"})
    assert r.status_code == 200, r.text
    assert captured["caller_uid"] == "1000"


# ── /bus/publish 订阅方按可见性过滤 ──

def test_bus_publish_filters_invisible_subscribers(client, tokens, monkeypatch):
    """发布只投递给调用者可见的订阅方，他人私有 Agent 静默过滤。"""
    from core.agent.factory import agent_factory

    bob = _make_bob()
    assert _register_agent(client, tokens["alice"], "agent-pub-alice").status_code == 200
    assert _register_agent(client, bob, "agent-pub-bob").status_code == 200

    agent_factory._subscribers["news"] = {"agent-pub-alice", "agent-pub-bob"}
    sent: list = []

    async def fake_deliver(agent_id, frame):
        sent.append(agent_id)
        return True

    monkeypatch.setattr(agent_factory, "_deliver", fake_deliver)

    r = client.post("/api/agent/bus/publish", headers=_bearer(tokens["alice"]),
                    json={"channel": "news", "message": {"x": 1}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["delivered"] == ["agent-pub-alice"]
    # bob 的私有 Agent 既不在 delivered 也不在 failed——不泄露其存在
    assert "agent-pub-bob" not in body["delivered"] + body["failed"]

    sent.clear()
    r = client.post("/api/agent/bus/publish", headers=_bearer(bob),
                    json={"channel": "news", "message": {"x": 1}})
    assert r.status_code == 200, r.text
    assert r.json()["delivered"] == ["agent-pub-bob"]


# ── 工厂层：caller_uid / user_id 透传 ──

class _StubStdin:
    def __init__(self, sink):
        self.sink = sink

    def write(self, data):
        self.sink.append(json.loads(data.decode("utf-8")))

    async def drain(self):
        pass


class _FakeProc:
    returncode = None

    def __init__(self):
        self.frames: list = []
        self.stdin = _StubStdin(self.frames)


@pytest.mark.asyncio
async def test_factory_call_agent_embeds_trusted_uid():
    """主进程发起的 RPC 把 caller_uid 注入转发帧的 user_id 字段。"""
    from core.agent.factory import AgentFactory

    f = AgentFactory()
    proc = _FakeProc()
    f._processes["target"] = proc

    async def responder():
        while not proc.frames:
            await asyncio.sleep(0.01)
        await f._route_frame("target", {
            "v": 1, "dir": "o", "type": "agent_reply",
            "req": proc.frames[0]["req"], "ok": True, "result": {}})

    result, _ = await asyncio.gather(
        f.call_agent("main", "target", "m", {}, caller_uid="1000"), responder())
    assert result["ok"] is True
    assert proc.frames[0]["type"] == "agent_call"
    assert proc.frames[0]["user_id"] == "1000"


@pytest.mark.asyncio
async def test_proxy_call_forwards_user_id_and_tolerates_legacy_frames():
    """Agent→Agent 转发使用主进程绑定身份，忽略帧内自报值。"""
    from core.agent.factory import AgentFactory

    f = AgentFactory()
    proc = _FakeProc()
    f._processes["b"] = proc

    _bind_round(f)

    async def drive(frame_in, expect_uid):
        frame_in["run"] = {"req_id": "active"}
        task = asyncio.ensure_future(f._proxy_call("a", frame_in, f._instances["a"]))
        while not proc.frames:
            await asyncio.sleep(0.01)
        fwd = proc.frames.pop(0)
        assert fwd["type"] == "agent_call"
        assert fwd.get("user_id") == expect_uid
        await f._route_frame("b", {
            "v": 1, "dir": "o", "type": "agent_reply",
            "req": fwd["req"], "ok": True, "result": {}})
        await asyncio.wait_for(task, timeout=5)

    # 自报身份与登记不符
    await drive({"type": "agent_call", "req": "a#1", "to": "b",
                 "method": "m", "params": {}, "user_id": "1001"}, "1000")
    # 未自报身份也按主进程登记值转发
    await drive({"type": "agent_call", "req": "a#2", "to": "b",
                 "method": "m", "params": {}}, "1000")


# ── 子进程侧：帧 user_id → RPC 处理身份 ──

@pytest.mark.asyncio
async def test_bus_deliver_passes_trusted_uid_to_handler():
    """deliver 把帧内 user_id 作为第 4 参传给 RPC 处理回调（旧帧为 None）。"""
    from core.agent.bus import AgentBusClient

    class _Writer:
        def write(self, data):
            pass

        async def drain(self):
            pass

    c = AgentBusClient("x")
    c.bind(_Writer())
    got: list = []

    async def handler(frm, method, params, uid):
        got.append(uid)
        return {"ok": True, "result": {}}

    c.add_handler("__call__", handler)
    await c.deliver({"v": 1, "dir": "i", "type": "agent_call", "req": "1",
                     "from": "f", "method": "m", "params": {}, "user_id": "42"})
    await c.deliver({"v": 1, "dir": "i", "type": "agent_call", "req": "2",
                     "from": "f", "method": "m", "params": {}})
    assert got == ["42", None]


@pytest.mark.asyncio
async def test_subprocess_call_agent_carries_env_uid(monkeypatch):
    """子进程发起 RPC 时携带进程环境 uid（主进程注入），不是自报值。"""
    from core.agent.bus import AgentBusClient

    monkeypatch.setenv("SOTABAND_USER_ID", "1001")

    written: list = []

    class _Writer:
        def write(self, data):
            written.append(json.loads(data.decode("utf-8")))

        async def drain(self):
            pass

    c = AgentBusClient("caller")
    c.bind(_Writer())
    task = asyncio.ensure_future(c.call_agent("t", "m", {}, timeout=5))
    while not written:
        await asyncio.sleep(0.01)
    assert written[0]["user_id"] == "1001"
    c.resolve({"req": written[0]["req"], "ok": True, "result": {}})
    assert (await asyncio.wait_for(task, timeout=5))["ok"] is True

    monkeypatch.delenv("SOTABAND_USER_ID")
    written.clear()
    task = asyncio.ensure_future(c.call_agent("t", "m", {}, timeout=5))
    while not written:
        await asyncio.sleep(0.01)
    assert written[0]["user_id"] is None
    c.resolve({"req": written[0]["req"], "ok": True, "result": {}})
    await asyncio.wait_for(task, timeout=5)


# ── entrypoint 集成：RPC 轮身份覆写，杜绝残留 ──

_IDENT_AGENT = '''
import os
from core.agent.base import BaseAgent


class IdentAgent(BaseAgent):
    async def execute(self, ctx, **kwargs):
        yield {"event": "content", "data": {"text": "%s|%s" % (
            os.environ.get("SOTABAND_USER_ID"), ctx.user_id)}}
        yield {"event": "done", "data": {}}
'''


async def _read_until(stream, pred, timeout=30):
    while True:
        line = await asyncio.wait_for(stream.readline(), timeout=timeout)
        assert line, "子进程提前退出"
        obj = json.loads(line.decode("utf-8").strip())
        if pred(obj):
            return obj


@pytest.mark.asyncio
async def test_entrypoint_rpc_overrides_residual_identity(tmp_path):
    """execute 轮(1000) 之后到达的 RPC 必须切到调用者 uid，绝不用残留 1000，
    更不把帧内 from（名字不是 uid）当身份；旧帧缺 user_id 回退默认 "0"。"""
    impl = tmp_path / "ident-agent"
    impl.mkdir()
    (impl / "agent.py").write_text(_IDENT_AGENT, encoding="utf-8")

    import os
    env = {k: v for k, v in os.environ.items() if k != "SOTABAND_USER_ID"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "core.agent.entrypoint",
        "--agent-id", "ident-agent", "--impl-path", str(impl),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(REPO_ROOT), env=env,
    )
    try:
        # 第一轮 execute：alice（1000）——把 1000 留在进程环境里
        proc.stdin.write((json.dumps({
            "action": "execute", "context": {"user_id": "1000"},
            "params": {}}) + "\n").encode())
        await proc.stdin.drain()
        first = await _read_until(
            proc.stdout, lambda o: o.get("event") in ("content", "done"))
        assert first["event"] == "content"
        assert first["data"]["text"] == "1000|1000"
        await _read_until(proc.stdout, lambda o: o.get("event") == "done")

        # 新帧 RPC：调用者 uid=2000，from 是名字（不是 uid，绝不可信）
        proc.stdin.write((json.dumps({
            "v": 1, "dir": "i", "type": "agent_call", "req": "r1",
            "from": "alice-agent", "method": "execute", "params": {},
            "user_id": "2000"}) + "\n").encode())
        reply = await _read_until(proc.stdout, lambda o: o.get("type") == "agent_reply")
        assert reply["ok"] is True
        assert reply["result"]["text"] == "2000|2000", \
            f"RPC 轮身份错误（疑似沿用残留）: {reply['result']}"

        # 旧帧（缺 user_id）：不崩，回退默认 "0"，且不取 from
        proc.stdin.write((json.dumps({
            "v": 1, "dir": "i", "type": "agent_call", "req": "r2",
            "from": "alice-agent", "method": "execute", "params": {}}) + "\n").encode())
        reply2 = await _read_until(proc.stdout, lambda o: o.get("type") == "agent_reply")
        assert reply2["ok"] is True
        assert reply2["result"]["text"] == "0|0", reply2["result"]
    finally:
        proc.kill()
        await proc.wait()


# ── 帧身份去信任化（评审 H-1：帧经子进程 stdout 传回，自报 user_id 不可信）──


def _collect_frames(f, agent_id):
    """取 _FakeProc 收到的帧列表。"""
    return f._processes[agent_id].frames


def _bind_round(f):
    from core.agent.factory import AgentInstanceRecord

    rec = AgentInstanceRecord("a", "a", "", 1, f._processes.setdefault("a", _FakeProc()), "")
    rec.state, rec.execute_req, rec.execute_session = "ready", "active", "s1"
    f._instances["a"] = rec
    f._exec_uid["a"] = "1000"


@pytest.mark.asyncio
async def test_platform_call_forged_uid_rejected():
    """execute 登记 uid=1000 后，子进程发 user_id=0 的帧必须被拒。"""
    from core.agent.factory import AgentFactory

    f = AgentFactory()
    proc = _FakeProc()
    f._processes["a"] = proc
    _bind_round(f)

    async def drive():
        await f._handle_platform_call("a", {
            "v": 1, "dir": "o", "type": "platform_call", "run": {"req_id": "active"}, "req": "r1",
            "tool": "list_datasets", "args": {}, "user_id": "0"})

    await asyncio.wait_for(drive(), timeout=10)
    frame = _collect_frames(f, "a")[0]
    result = frame["result"]
    assert result["status"] == "error" and "不符" in result["error"]


@pytest.mark.asyncio
async def test_platform_call_bound_uid_authoritative():
    """登记表 uid 是执行身份：帧内占位/缺省时以登记表为准进网关。"""
    from core.agent.factory import AgentFactory
    from core.chat_control import gateway

    seen: dict = {}

    async def fake_platform_call(name, args, *, owner, session_id="default", **kw):
        seen["owner"] = owner
        seen["allow_pre_confirmed"] = kw.get("allow_pre_confirmed")
        return {"status": "ok", "tool": name, "result": {}}

    orig = gateway.platform_call
    gateway.platform_call = fake_platform_call
    try:
        f = AgentFactory()
        proc = _FakeProc()
        f._processes["a"] = proc
        _bind_round(f)
        await f._handle_platform_call("a", {
            "v": 1, "dir": "o", "type": "platform_call", "run": {"req_id": "active"}, "req": "r1",
            "tool": "list_datasets", "args": {}, "user_id": "default"})
        assert seen.get("owner") == "1000"
        assert seen.get("allow_pre_confirmed") is False
    finally:
        gateway.platform_call = orig


def test_workspace_audit_owner_rebound_to_registered_uid():
    """workspace_audit 帧伪造 owner：归属改判为登记表 uid，事件不丢且标注告警。"""
    from core.agent.factory import AgentFactory
    from core.chat_control import audit

    recorded: dict = {}

    def fake_record(**kw):
        recorded.update(kw)

    orig = audit.record
    audit.record = fake_record
    try:
        f = AgentFactory()
        _bind_round(f)
        f._handle_workspace_audit({
            "type": "workspace_audit", "run": {"req_id": "active"}, "op_id": "op1", "session_id": "s1",
            "owner": "0", "tool": "t", "args": {}, "risk": "write",
            "status": "executed"}, src="a")
        assert recorded["owner"] == "1000" and recorded["uid"] == "1000"
        assert "owner=0" in recorded["error"]
    finally:
        audit.record = orig


@pytest.mark.asyncio
async def test_platform_call_cancel_op_uses_bound_owner():
    """cancel_op 帧：owner 取主进程登记 uid，可真正取消网关 pending 且取消后 confirm 被拒。"""
    from core.agent.factory import AgentFactory
    from core.chat_control import confirm, gateway

    op = confirm.create(tool="start_agent", args={"agent_id": "a"}, risk="write",
                        summary="启动", args_view={}, owner="1000", session_id="s1")
    try:
        f = AgentFactory()
        proc = _FakeProc()
        f._processes["a"] = proc
        _bind_round(f)
        await f._handle_platform_call("a", {
            "v": 1, "dir": "o", "type": "platform_call", "run": {"req_id": "active"}, "req": "r1",
            "tool": "cancel_platform_op", "action": "cancel_op", "op_id": op.op_id,
            "user_id": "default"})
        frame = _collect_frames(f, "a")[0]
        assert frame["result"]["status"] == "ok", frame
        assert confirm.get(op.op_id).status == "cancelled"
        receipt = await gateway.confirm_op(op.op_id, owner="1000", token=op.token)
        assert receipt["status"] == "error"
    finally:
        confirm._ops.pop(op.op_id, None)


@pytest.mark.asyncio
async def test_bus_client_cancel_platform_op_roundtrip():
    """验证 AgentBusClient.cancel_platform_op 发出的帧能被 factory._handle_platform_call 路由并被 resolve_platform 解包。"""
    from core.agent.bus import AgentBusClient
    from core.agent.factory import AgentFactory
    from core.chat_control import confirm

    op = confirm.create(tool="start_agent", args={"agent_id": "a"}, risk="write",
                        summary="启动", args_view={}, owner="1000", session_id="s1")
    try:
        f = AgentFactory()
        proc = _FakeProc()
        f._processes["a"] = proc
        _bind_round(f)

        bus = AgentBusClient("a")

        async def fake_send(frame: dict) -> bool:
            # 模拟主进程收到子进程 stdout 帧并回写 platform_call_response 到子进程
            assert frame["type"] == "platform_call" and frame.get("action") == "cancel_op"
            await f._handle_platform_call("a", {**frame, "run": {"req_id": "active"}})
            resp = proc.frames[-1]
            assert resp["type"] == "platform_call_response" and resp.get("req") == frame.get("req")
            bus.resolve_platform(resp)
            return True

        bus._writer = object()  # 非 None 即可；_send 被覆盖
        bus._send = fake_send  # type: ignore[method-assign]
        result = await bus.cancel_platform_op(op.op_id)
        assert result.get("status") == "ok", result
        assert confirm.get(op.op_id).status == "cancelled"
    finally:
        confirm._ops.pop(op.op_id, None)


@pytest.mark.asyncio
async def test_platform_call_cancel_op_rejects_forged_and_cross_user():
    """cancel_op 帧：伪造 uid 或跨用户 op_id 都不能取消他人的 pending op。"""
    from core.agent.factory import AgentFactory
    from core.chat_control import confirm

    op_mine = confirm.create(tool="start_agent", args={"agent_id": "a"}, risk="write",
                             summary="启动", args_view={}, owner="1000", session_id="s1")
    op_other = confirm.create(tool="start_agent", args={"agent_id": "b"}, risk="write",
                              summary="启动", args_view={}, owner="2000", session_id="s2")
    try:
        f = AgentFactory()
        proc = _FakeProc()
        f._processes["a"] = proc
        _bind_round(f)

        # 1) 自报 uid=0 与登记 uid=1000 不符 → 拒绝，op 保持 pending
        await f._handle_platform_call("a", {
            "v": 1, "dir": "o", "type": "platform_call", "run": {"req_id": "active"}, "req": "r1",
            "tool": "cancel_platform_op", "action": "cancel_op", "op_id": op_mine.op_id,
            "user_id": "0"})
        r1 = _collect_frames(f, "a")[-1]["result"]
        assert r1["status"] == "error" and "不符" in r1["error"]
        assert confirm.get(op_mine.op_id).status == "pending"

        # 2) 身份正常但试图取消 owner=2000 的 op → gateway.cancel_op 拒绝
        await f._handle_platform_call("a", {
            "v": 1, "dir": "o", "type": "platform_call", "run": {"req_id": "active"}, "req": "r2",
            "tool": "cancel_platform_op", "action": "cancel_op", "op_id": op_other.op_id,
            "user_id": "1000"})
        r2 = _collect_frames(f, "a")[-1]["result"]
        assert r2["status"] == "error"
        assert confirm.get(op_other.op_id).status == "pending"
    finally:
        confirm._ops.pop(op_mine.op_id, None)
        confirm._ops.pop(op_other.op_id, None)


@pytest.mark.asyncio
async def test_chat_platform_round_and_instance_lifetime(monkeypatch):
    from core.agent.factory import AgentFactory, AgentInstanceRecord
    from core.chat_control import gateway

    f = AgentFactory()
    aid = "interactive-agent"
    proc = _FakeProc()
    path = "resources/agents/implementations/interactive_agent"
    rec = AgentInstanceRecord(aid, aid, "", 1, proc, path, state="ready")
    f._instances[aid], f._processes[aid], f._outputs[aid] = rec, proc, rec.output_queue
    calls = []

    async def invoke(name, args, **kwargs):
        calls.append(kwargs)
        return {"status": "ok"}

    monkeypatch.setattr(gateway, "platform_call", invoke)
    old_frame = None
    for uid in ("1001", "1002"):
        stream = f.execute_stream(aid, context={"user_id": uid, "session_id": "s"}, chat_entry=True)
        waiting = asyncio.create_task(anext(stream))
        async with asyncio.timeout(2):
            while not rec.execute_req:
                await asyncio.sleep(0)
        frame = {"type": "platform_call", "req": "local", "run": {"req_id": rec.execute_req},
                 "tool": "run_tool", "args": {"confirmed": True}}
        if old_frame:
            await f._handle_platform_call(aid, old_frame, rec)
            assert proc.frames[-1]["result"]["status"] == "error"
        await f._handle_platform_call(aid, frame, rec)
        assert calls[-1] == {"owner": uid, "session_id": "s", "allow_pre_confirmed": True}
        rec.emit({"event": "done"})
        assert (await waiting)["event"] == "done"
        await stream.aclose()
        assert aid not in f._exec_uid and rec.execute_req is None
        await f._handle_platform_call(aid, frame, rec)
        assert proc.frames[-1]["result"]["status"] == "error"
        old_frame = frame
    f._instances[aid] = AgentInstanceRecord(aid, aid, "", 2, _FakeProc(), path, state="ready")
    await f._handle_platform_call(aid, old_frame, rec)
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("resident", [False, True])
async def test_graph_rejects_platform_and_audit(monkeypatch, resident):
    from core.agent.factory import AgentFactory
    from core.chat_control import audit

    f = AgentFactory()
    _bind_round(f)
    rec = f._instances["a"]
    rec.graph_node = not resident
    if resident:
        rec.node_handlers["node"] = object()
    monkeypatch.setattr(audit, "record", lambda **kw: pytest.fail("不应写入审计"))
    frame = {"type": "platform_call", "tool": "run_tool", "req": "r", "run": {"req_id": "active"}}
    await f._route_frame("a", frame)
    reply = rec.proc.frames[-1]
    assert reply["req"] == "r" and reply["type"] == "platform_call_response"
    assert reply["result"] == {"status": "error", "error": "V2_BUS_DISABLED"}
    await f._route_frame("a", {**frame, "type": "workspace_audit"})


@pytest.mark.asyncio
async def test_delegated_tool_uses_parent_session_without_preconfirmation(monkeypatch):
    from core.agent.factory import AgentFactory, AgentInstanceRecord
    from core.chat_control import confirm, gateway

    f = AgentFactory()
    _bind_round(f)
    parent = f._instances["a"]
    parent.chat_entry = True
    child = AgentInstanceRecord("b", "b", "", 1, _FakeProc(), "", state="ready")
    f._instances["b"], f._processes["b"] = child, child.proc
    op = confirm.create(tool="run_tool", args={}, risk="write", summary="检查",
                        args_view={}, owner="1000", session_id="s1")
    seen = []

    async def invoke(name, args, **kw):
        seen.append(kw)
        return {"status": "pending", "confirm": op.public()}

    monkeypatch.setattr(gateway, "platform_call", invoke)
    task = asyncio.create_task(f._proxy_call("a", {
        "req": "a#1", "run": {"req_id": "active"}, "to": "b", "method": "execute",
    }, parent))
    async with asyncio.timeout(2):
        while not child.proc.frames:
            await asyncio.sleep(0)
    rpc = child.proc.frames[0]
    frame = {"type": "platform_call", "req": "b#1", "run": rpc["run"], "tool": "run_tool"}
    await f._handle_platform_call("b", frame, child)
    assert seen == [{"owner": "1000", "session_id": "s1", "allow_pre_confirmed": False}]
    await f._route_frame("b", {"type": "agent_reply", "req": rpc["req"], "ok": True,
                               "result": {"pending_op_id": op.op_id}})
    await task
    assert parent.proc.frames[-1]["confirm"]["token"] == op.token
    confirm.cancel(op.op_id, op.owner)
    assert not child.caller_uids and not child.caller_sessions
    await f._handle_platform_call("b", frame, child)
    assert child.proc.frames[-1]["result"]["status"] == "error"


@pytest.mark.asyncio
async def test_disconnected_round_revokes_identity_before_async_cancel(monkeypatch):
    from core.agent.factory import AgentFactory

    f = AgentFactory()
    _bind_round(f)
    rec = f._instances["a"]
    f._outputs["a"] = rec.output_queue
    cancellations = []

    async def cancel(aid, *, req_id, expected, timeout):
        cancellations.append((aid, req_id, expected))
        return {"stage": "stopped"}

    monkeypatch.setattr(f, "cancel_scope", cancel)
    stream = f.execute_stream("a", context={"user_id": "1002"})
    waiting = asyncio.create_task(anext(stream))
    async with asyncio.timeout(2):
        while not rec.proc.frames:
            await asyncio.sleep(0)
    req = rec.execute_req
    rec.emit({"event": "content", "data": {"text": "x"}})
    await waiting
    await stream.aclose()
    assert req and rec.execute_req is None and "a" not in f._exec_uid
    await f._await_interrupt_idle("a")
    assert cancellations == [("a", req, rec)]
