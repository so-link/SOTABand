"""Wave 1 本地契约。全部使用临时发布目录与 SQLite，禁止真设备访问。"""

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

if sys.platform != "linux":
    pytest.skip("platform_base requires Linux onboard runtime", allow_module_level=True)

from app.onboard import create_ops_app
from config.settings import RuntimeConfig, settings
from core.agent.base import AgentSpec
from core.agent.factory import AgentFactory
from core.agent.tool_runtime import ToolRuntime
from core.executor.gateway import ToolGateway, ToolResult
from core.executor.tool_executor import ToolExecutor
from core.mission.manager import MissionManager
from core.mission.models import ArtifactRef, OutboxRecord
from core.mission.store import MissionStore
from core.observability.mission_audit import MissionAuditStore
from core.policy.cooldown import CooldownTracker
from core.policy.engine import PolicyEngine
from core.resource.governance import AgentGovernanceMeta, ToolGovernanceMeta
from core.resource.registry.agent_registry import AgentRegistry
from core.resource.registry.tool_registry import ToolRegistry
from core.runtime.boundaries.dog_coordinator_base import DogCoordinatorBase
from core.runtime.boundaries.local_trigger import LocalObservationTrigger
from core.runtime.host import DefaultOnboardRuntimeHost
from core.runtime.release import LocalWorkspaceReleaseLoader
from core.runtime.supervisor import RuntimeSupervisor
from core.scheme.matcher import SchemeMatcher
from core.scheme.models import TaskScheme
from core.scheme.store import SchemeStore, resource_whitelist
from core.scheme.validator import SchemeValidator
from core.security.code_scan import scan_code
from core.security.review import gate
from core.security.trusted_boundary import TrustedBoundaryManifest

OBS = {
    "observation_id": "o1",
    "type": "garbage",
    "detections": [{"class": "garbage"}],
    "sn": "unit",
}
AGENTS = {
    "entry": AgentGovernanceMeta(),
    "dog": AgentGovernanceMeta(lifecycle="resident", boundary_role="dog_coordinator"),
}
TOOLS = {
    "sample": ToolGovernanceMeta(
        risk_level="R1",
        allowed_callers=["coordinator"],
        tool_class="hardware_exclusive",
        requires_capabilities=["capture"],
        param_bounds={"power": {"by_model": {"m": [0, 10]}}, "color": {"enum": ["ir", "visible"]}},
    ),
    "stop": ToolGovernanceMeta(risk_level="SAFE", requires_authority=True),
    "read": ToolGovernanceMeta(),
}


def scheme(**kwargs):
    return TaskScheme.model_validate(
        {
            "scheme_id": "s",
            "name": "test",
            "enabled": True,
            "trigger_types": ["garbage"],
            "entry_role": "start",
            "roles": {
                "start": {"agent_id": "entry", "allowed_tools": ["read"]},
                "coordinator": {
                    "agent_id": "dog",
                    "allowed_tools": ["sample", "stop"],
                    "max_risk_level": "R1",
                },
            },
            "edges": [
                {"from_role": "start", "to_role": "coordinator", "methods": ["check"]},
                {
                    "from_role": "coordinator",
                    "to_role": "start",
                    "kind": "publish",
                    "channels": ["event"],
                },
            ],
            "infra_deps": ["dog_coordinator"],
            **kwargs,
        }
    )


@pytest.fixture
def db(tmp_path):
    store = MissionStore(tmp_path / "mission.db")
    yield store
    store.close()


@pytest.fixture
def board(tmp_path, monkeypatch):
    rt = RuntimeConfig(
        mode="onboard",
        release_root=tmp_path / "root",
        runtime_dir=tmp_path / "run",
        ops_token="ops",
    )
    monkeypatch.setattr(settings, "runtime", rt)
    return rt


async def test_metadata(tmp_path, monkeypatch):
    from core.resource import paths

    monkeypatch.setattr(paths, "resource_roots", lambda: [tmp_path])
    monkeypatch.setattr(paths, "private_root", lambda: tmp_path)
    a, t = AgentRegistry(), ToolRegistry()
    await a.register(
        {
            "id": "demo",
            "visibility": "private",
            "raw_md": "---\ngovernance:\n  lifecycle: resident\n---\nbody",
        }
    )
    assert (await a.get("demo"))["governance"]["lifecycle"] == "resident"
    await t.register({"id": "sample", "governance": {"risk_level": "R1"}, "raw_md": "description"})
    assert "governance:" in t.read_def_text("sample")[0]
    assert (await t.get("sample"))["governance"]["requires_authority"]
    await t.update("sample", {"governance": {"risk_level": "SAFE", "requires_authority": True}})
    assert not (await t.get("sample"))["governance"]["requires_authority"]
    assert not ToolGovernanceMeta(risk_level="R2").retryable
    (tmp_path / "tools/registry.json").write_text('[{"id":"legacy"}]')
    assert (await t.get("legacy"))["governance"] == ToolGovernanceMeta().model_dump()


def test_scheme(tmp_path):
    store = SchemeStore(tmp_path)
    store.save(scheme(), "yaml")
    store.save(scheme(scheme_id="old", enabled=False), "json")
    loaded = store.load()
    assert len(loaded) == 2
    validator = SchemeValidator(AGENTS, TOOLS, ["capture"])
    validator.validate(loaded)
    assert resource_whitelist(loaded) == (set(AGENTS), set(TOOLS))
    assert SchemeMatcher(loaded).match("garbage").allowed
    assert SchemeMatcher(loaded).match("other").code == "NO_MATCHING_SCHEME"
    dup = loaded + [scheme(scheme_id="dup")]
    assert SchemeMatcher(dup).match("garbage").code == "AMBIGUOUS_SCHEME"
    for invalid in [
        dup,
        [scheme(edges=[{"from_role": "start", "to_role": "x"}])],
        [scheme(policy_ceiling={"max_risk_level": "R0"})],
    ]:
        with pytest.raises(ValueError):
            validator.validate(invalid)
    for agents, tools, caps in [
        ({}, TOOLS, []),
        (AGENTS, {}, []),
        (AGENTS, TOOLS, []),
        ({"entry": AGENTS["entry"], "dog": AgentGovernanceMeta()}, TOOLS, ["capture"]),
    ]:
        with pytest.raises(ValueError):
            SchemeValidator(agents, tools, caps).validate(loaded)


async def test_watchdog(db):
    cancel = AsyncMock()
    manager = MissionManager(db, cancel=cancel)
    manager.startup()
    with pytest.raises(RuntimeError):
        manager.create(scheme(), "garbage")
    manager.local_ready()
    m = manager.create(scheme(policy_ceiling={"mission_timeout_ms": 20}), "garbage")
    with pytest.raises(RuntimeError):
        manager.create(scheme(), "garbage")
    await asyncio.sleep(0.08)
    assert db.get(m.mission_id).phase == "TIMED_OUT"
    assert manager.authority.authority_epoch > m.authority_epoch
    cancel.assert_awaited_once_with(m.mission_id)
    assert manager.outbox.pending()[0].kind == "human_review"


async def test_recovery(db):
    a = MissionManager(db)
    a.startup(dog_ready=True)
    m = a.create(scheme(), "garbage")
    a.watchdog.cancel()
    b = MissionManager(db)
    b.startup(dog_ready=True)
    assert b.authority.authority_epoch > m.authority_epoch and b.authority.holder_mission_id is None
    assert db.get(m.mission_id).phase == "INTERRUPTED_AFTER_RESTART"
    assert b.outbox.pending()[0].payload_json["mission_id"] == m.mission_id
    assert db.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


@pytest.mark.parametrize("signal", ["CONTROL_OCCUPIED", "LOCAL_PRIORITY", "ESTOP", "OPS_ABORT"])
async def test_disk_failure(db, signal, monkeypatch):
    cancel = AsyncMock()
    manager = MissionManager(db, cancel=cancel)
    manager.startup(dog_ready=True)
    m = manager.create(scheme(), "garbage")

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(db, "save", fail)
    await manager.revoke(signal)
    cancel.assert_awaited_once_with(m.mission_id)
    assert manager.authority.authority_epoch > m.authority_epoch and not manager.healthy
    with pytest.raises(RuntimeError, match="NOT_READY"):
        manager.create(scheme(), "garbage")


def test_facts(db, tmp_path):
    audit = MissionAuditStore(tmp_path / "audit.db")
    manager = MissionManager(db, audit=audit)
    outbox = manager.outbox
    with pytest.raises(ValidationError):
        OutboxRecord(idempotency_key="a:0", kind="command", payload_json={})
    with pytest.raises(ValueError):
        outbox.enqueue(
            OutboxRecord(
                idempotency_key="a:0",
                kind="intent_fact",
                payload_json={"nested": [{"tool": "move"}]},
            )
        )
    record = OutboxRecord(
        idempotency_key="a:1", kind="progress", payload_json={"mission_id": "m", "alert_id": "a"}
    )
    assert outbox.enqueue(record) == outbox.enqueue(record)
    assert outbox.acknowledge(record.outbox_id, False).attempt_count == 1
    assert outbox.acknowledge(record.outbox_id, True).status == "DELIVERED"
    assert len(audit.query(mission_id="m", alert_id="a", offset=1, limit=1)) == 1
    assert audit.query(event_type="outbox_delivered", start_ms=0)[0]["mission_id"] == "m"
    expired = outbox.enqueue(
        OutboxRecord(idempotency_key="a:2", kind="evidence", ttl_ms=0, payload_json={})
    )
    assert not outbox.pending()
    assert outbox.acknowledge(expired.outbox_id, True).status == "EXPIRED_HUMAN_REVIEW"
    ref = ArtifactRef(
        file_id="f",
        file_name="f.jpg",
        media_type="ir",
        upload_state="LOCAL_ONLY",
        quality={"status": "LIVE"},
        sha256="a" * 64,
        mission_id="m",
        alert_id="a",
    )
    manager.artifacts.register(ref)
    assert manager.artifacts.list_for("m") == [ref]
    audit.close()


def test_cooldown(tmp_path):
    path = tmp_path / "mission.db"
    store = MissionStore(path)
    assert CooldownTracker(store).consume("capture", 5000, 0)
    assert CooldownTracker(store).consume("read", 0, 1)
    store.close()
    store = MissionStore(path)
    assert not CooldownTracker(store).consume("capture", 5000, 0)
    assert not CooldownTracker(store).consume("read", 0, 1)
    store.close()


def active(db):
    manager = MissionManager(db)
    manager.startup(dog_ready=True)
    manager.provider.acquire("mid")
    env = {
        "mission_id": "mid",
        "authority_epoch": manager.authority.authority_epoch,
        "step_id": "1",
        "request_id": "r",
    }
    return (
        manager,
        PolicyEngine(scheme(), TOOLS, manager.provider, CooldownTracker(db), device_model="m"),
        env,
    )


def test_policy(db):
    manager, p, env = active(db)
    assert p.authorize_bus_call("entry", "start", "dog", "coordinator", "check", "rpc", env).allowed
    assert not p.authorize_bus_call(
        "dog", "start", "dog", "coordinator", "check", "rpc", env
    ).allowed
    assert p.authorize_bus_call(
        "dog", "coordinator", "entry", "start", "event", "publish", env
    ).allowed
    assert not p.authorize_bus_call(
        "dog", "coordinator", "entry", "start", "other", "publish", env
    ).allowed

    def check(params, caller="dog", caps=("capture",), e=env):
        return p.authorize_tool_call(caller, "coordinator", "sample", params, e, caps)

    assert check({"power": 5}).allowed
    assert not check({}, caller="entry").allowed
    assert not check({}, e={**env, "mission_id": "other"}).allowed
    assert not check({}, e={**env, "authority_epoch": -1}).allowed
    assert check({}, caps=[]).code == "ACTION_UNSUPPORTED"
    assert check({"action": "move_body"}).code == "POLICY_FORBIDDEN"
    for invalid in [{"power": 11}, {"power": True}, {"power": float("nan")}, {"color": "x"}]:
        assert check(invalid).code == "INVALID_PARAMS"
    manager.revoke("ESTOP")
    assert not check({}).allowed
    assert p.authorize_tool_call("entry", "start", "stop", {}, {}, []).allowed


@pytest.mark.parametrize(
    ("tid", "params", "ok"),
    [
        ("ptz_move", {"channel": 1, "direction": "up", "duration_ms": 500}, True),
        ("ptz_move", {"channel": 1, "direction": "up", "duration_ms": 501}, False),
        ("ptz_position_set", {"channel": 1, "t": 31}, False),
        ("ptz_position_set", {"channel": 1, "p": -180, "z": 160}, True),
    ],
)
def test_ranges(db, tid, params, ok):
    _manager, p, env = active(db)
    data = scheme().model_dump()
    data["roles"]["coordinator"]["allowed_tools"] = [tid]
    p.scheme = TaskScheme.model_validate(data)
    p.tools = {tid: ToolGovernanceMeta(risk_level="R1", allowed_callers=["dog"])}
    p.device_model = "K40T"
    assert p.authorize_tool_call("dog", "coordinator", tid, params, env, []).allowed == ok


async def test_fifo(db):
    manager, p, env = active(db)
    dog = DogCoordinatorBase(policy=p, revoke=manager.revoke)
    await dog.on_start()
    try:
        with pytest.raises(RuntimeError):
            await DogCoordinatorBase().on_start()
        entered, done = asyncio.Event(), asyncio.Event()

        async def send():
            entered.set()
            await done.wait()
            return {"phase": "SUCCEEDED", "final": True, "code": "OK", "evidence": "telemetry"}

        first = asyncio.create_task(dog.dispatch("sample", {}, env, send))
        await entered.wait()
        second = AsyncMock()
        task = asyncio.create_task(
            dog.dispatch("sample", {}, {**env, "request_id": "r2", "step_id": "2"}, second)
        )
        await asyncio.sleep(0)
        assert not task.done()
        manager.revoke("LOCAL_PRIORITY")
        done.set()
        assert (await first).final
        assert (await task).code == "CONTROL_REQUIRED"
        second.assert_not_awaited()
    finally:
        await dog.on_stop()


@pytest.mark.parametrize("code", ["TIMEOUT", "DUPLICATE_REQUEST", "ESTOP"])
async def test_reconcile(db, code):
    manager, p, env = active(db)
    dog = DogCoordinatorBase(policy=p, revoke=manager.revoke)
    await dog.on_start()
    dog.query_status = AsyncMock(return_value=None)
    send = AsyncMock(return_value={"code": code, "retryable": True})
    try:
        result = await dog.dispatch("sample", {}, env, send)
        assert result.code == code and not result.retryable
        assert await dog.dispatch("sample", {}, env, send) == result
        send.assert_awaited_once()
        if code == "ESTOP":
            assert manager.authority.status == "REVOKED"
        else:
            dog.query_status.assert_awaited_once_with("r")
    finally:
        await dog.on_stop()


def test_evidence():
    raw = {"phase": "SUCCEEDED", "final": True, "code": "OK", "evidence": "sdk"}
    assert not ToolResult.normalize("sample", {}, raw, controlled=True).final
    stale = ToolResult.normalize(
        "thermal_measure_once", {}, dict(raw, quality={"status": "STALE"}, data=12)
    )
    assert not stale.final and stale.data is None


async def test_r0_concurrent(db):
    _, p, env = active(db)
    barrier = asyncio.Barrier(2)

    async def execute(tool, params, env):
        await asyncio.wait_for(barrier.wait(), 1)
        return {"status": "success", "data": params}

    gateway = ToolGateway(p, executor=execute)
    result = await asyncio.gather(
        *(gateway.call("entry", "start", "read", {"x": i}, env, []) for i in range(2))
    )
    assert [r.data["x"] for r in result] == [0, 1]


async def test_worker_stream(tmp_path, monkeypatch):
    runtime = ToolRuntime(Path.cwd())
    (tmp_path / "tool.py").write_text("def execute(x): return {'status':'success','data':x}")
    monkeypatch.setattr(runtime, "_tool_dir", lambda tid: tmp_path)
    monkeypatch.setattr(runtime, "_python_exe", lambda tid: sys.executable)
    try:
        results = await asyncio.gather(*(runtime.call("read", {"x": i}) for i in range(12)))
        assert [r["data"] for r in results] == list(range(12))
    finally:
        await runtime.stop_all()


async def test_no_fallback(monkeypatch):
    from core.resource.registry import tool_registry

    agent = DogCoordinatorBase(AgentSpec("agent", "agent"))
    agent._tool_runtime = AsyncMock()
    agent._tool_runtime.call.return_value = {"status": "failed", "_runtime_error": True}
    run = AsyncMock(return_value={"status": "failed", "message": "once"})
    monkeypatch.setattr(ToolExecutor, "execute", run)
    for meta in ({"risk_level": "R1"}, {"tool_class": "hardware_exclusive"}, {"retryable": False}):
        monkeypatch.setattr(tool_registry, "find_tool_entry", lambda tid, m=meta: {"governance": m})
        result = await agent.call_tool("action")
        assert result["status"] == "failed"
        if meta.get("retryable") is False:
            agent._tool_runtime.call.assert_awaited_once()
            assert result["retryable"] is False
            run.assert_not_awaited()
        else:
            agent._tool_runtime.call.assert_not_awaited()
            run.assert_awaited_once_with("action", {})
            run.reset_mock()


async def test_no_bypass(board):
    assert (await ToolExecutor.execute("sample", {}, code="pass"))["code"] == "POLICY_FORBIDDEN"
    assert ToolExecutor.execute_sync("sample", {})["code"] == "POLICY_FORBIDDEN"
    assert (await ToolRuntime(Path.cwd())._start_one("sample"))["status"] == "blocked"


def test_boundary():
    code = "import socket\n"
    manifest = TrustedBoundaryManifest(
        resource_id="sample",
        sha256=hashlib.sha256(code.encode()).hexdigest(),
        allowed_imports=["socket"],
    )
    kw = {"trust_level": "trusted_boundary", "manifest": manifest}
    assert not scan_code(code).ok
    assert ToolExecutor._security_gate(code, resource_id="sample", **kw) is None
    assert ToolExecutor._security_gate(code + " ", resource_id="sample", **kw)
    assert gate(code + " ", "sample", **kw)[0]
    assert not scan_code(code, resource_id="other", **kw).ok
    assert not scan_code(
        code,
        resource_id="sample",
        trust_level="trusted_boundary",
        manifest=manifest.model_copy(update={"allowed_imports": ()}),
    ).ok


def test_lock(tmp_path):
    a, b = RuntimeSupervisor(tmp_path, None), RuntimeSupervisor(tmp_path, None)
    a.acquire()
    try:
        assert a.alive and not a.ready
        with pytest.raises(RuntimeError):
            b.acquire()
    finally:
        a.release()
    b.acquire()
    b.release()


def test_trigger(board, db):
    trigger = LocalObservationTrigger(MissionManager(db), [scheme()])
    for key in ("observation_id", "type", "detections"):
        assert (
            trigger.submit({k: v for k, v in OBS.items() if k != key})["code"]
            == "INVALID_OBSERVATION"
        )
    with TestClient(create_ops_app()) as client:
        assert client.post("/onboard/trigger", json=OBS).status_code == 403
        assert (
            client.post(
                "/onboard/trigger", json=OBS, headers={"X-Onboard-Ops-Token": "ops"}
            ).status_code
            == 503
        )


@pytest.fixture
def release(board):
    root = board.release_root
    SchemeStore(root / "schemes").save(scheme())
    (root / "device.json").write_text('{"model":"m","capabilities":["capture"]}')
    sources = {
        "entry": """from core.agent.base import BaseAgent
class Entry(BaseAgent):
    async def execute(self,ctx,**kw):
        import asyncio
        if kw['observation'].get('wait'):
            await asyncio.sleep(60)
        denied=await self.call_tool('sample',{})
        assert denied['code']=='POLICY_FORBIDDEN'
        read=await self.call_tool('read',{})
        assert read['data']==12
        resp=await self._bus.call_agent('dog','check')
        assert resp['ok'] and resp['result']['phase']=='SUCCEEDED',resp
        yield {'event':'result','data':{'disposition':'DONE'}}
""",
        "dog": """from core.runtime.boundaries.dog_coordinator_base import DogCoordinatorBase
class RealCoordinator(DogCoordinatorBase):
    async def on_start(self):
        await super().on_start()
        await self._bus.subscribe(['health'])
    async def execute(self,ctx,**kw):
        assert ctx.mission['authority_epoch']>0 and ctx.caller_agent_id=='entry'
        result=await self.call_tool('sample',{'power':5},step_id='capture')
        assert result['data']==result['request_id'] and result['step_id']=='capture'
        yield {'event':'result','data':result}
""",
        "sample": """def execute(power):
    import os,json
    ctx=json.loads(os.environ['SOTABAND_TOOL_CONTEXT'])
    assert ctx['step_id']=='capture' and ctx['authority_epoch']>0
    return {'data':ctx['request_id'],'phase':'SUCCEEDED','code':'OK','evidence':'telemetry','final':True}
""",
        "stop": "def execute(): return {'status':'success'}",
        "read": "def execute(): return {'status':'success','data':12}",
    }
    for kind, items in [("agent", AGENTS), ("tool", TOOLS)]:
        directory = root / (kind + "s")
        rows = [{"id": "unused", "governance": {"invalid": True}}]
        for rid, meta in items.items():
            rows.append({"id": rid, "governance": meta.model_dump()})
            folder = directory / "implementations" / rid
            folder.mkdir(parents=True)
            (folder / (kind + ".py")).write_text(sources[rid])
        (directory / "registry.json").write_text(json.dumps(rows))
    return board


def test_release(release):
    loader = LocalWorkspaceReleaseLoader(release.release_root)
    r = loader.load()
    assert r.release_id == loader.load().release_id
    assert r.allowed_agent_ids == set(AGENTS)
    assert r.allowed_tool_ids == set(TOOLS)
    file = r.code_path("tool", "sample")
    file.write_text(file.read_text() + "\n")
    with pytest.raises(PermissionError):
        r.read_code("tool", "sample")
    assert loader.load().release_id != r.release_id
    file.unlink()
    with pytest.raises(ValueError):
        loader.load()


async def wait_until(predicate):
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.02)


async def test_real_host(release):
    f = AgentFactory()
    host = DefaultOnboardRuntimeHost(release, factory=f)
    host.supervisor.backoff = (0.05,)
    await host.start()
    try:
        assert host.status()["ready"] and f.bus_status()["channels"]["health"] == ["dog"]
        assert {e["id"] for e in await ToolRegistry().list_all()} == set(TOOLS)
        assert {e["id"] for e in await AgentRegistry().list_all()} == set(AGENTS)
        result = await host.trigger(OBS)
        assert result["accepted"]
        await wait_until(lambda: host.manager.active is None and not host.manager.draining)
        mid = result["mission_id"]
        events = host.audit.query(mission_id=mid)
        assert host.store.get(mid).disposition == "DONE", events
        assert {
            "mission_created",
            "scheme_matched",
            "authority_changed",
            "policy_allowed",
            "policy_denied",
            "tool_executed",
            "rpc_dispatched",
            "mission_finished",
            "outbox_enqueued",
        } <= {e["event_type"] for e in events}
        old = f._instances["dog"]
        old.proc.kill()
        await old.proc.wait()
        await wait_until(
            lambda: (
                bool(host.audit.query(event_type="supervisor_restarted")) and host.status()["ready"]
            )
        )
        assert f._instances["dog"].generation > old.generation
        assert f.bus_status()["channels"]["health"] == ["dog"]
        second = await host.trigger({**OBS, "observation_id": "o2", "wait": True})
        await wait_until(lambda: f.is_running("entry"))
        assert not (await host.abort(second["mission_id"], 0))["ok"]
        assert (await host.abort(second["mission_id"], second["authority_epoch"]))["ok"]
        assert not host.manager.active and not f.is_running("entry")
    finally:
        await host.stop()
    assert not f._instances


async def test_signed_release(release):
    root = release.release_root
    registry = root / "tools/registry.json"
    rows = json.loads(registry.read_bytes())
    item = next(t for t in rows if t["id"] == "read")
    item["governance"]["trust_level"] = "trusted_boundary"
    registry.write_text(json.dumps(rows))
    path = root / "tools/implementations/read/tool.py"
    path.write_text("import socket\n" + path.read_text())
    loader = LocalWorkspaceReleaseLoader(root)
    with pytest.raises(PermissionError):
        loader.load()
    record = {
        "resource_id": "read",
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "allowed_imports": ["socket"],
    }
    (root / "trusted_boundaries.json").write_text(json.dumps([record]))
    host = DefaultOnboardRuntimeHost(release, factory=AgentFactory())
    await host.start()
    try:
        result = await host.trigger(OBS)
        await wait_until(lambda: not host.manager.active and not host.manager.draining)
        assert host.store.get(result["mission_id"]).disposition == "DONE"
        assert host.audit.query(event_type="boundary_verified")
        path.write_text("def execute(): return {}")
        with pytest.raises(PermissionError):
            loader.load()
        with pytest.raises(PermissionError):
            host.release.read_code("tool", "read")
    finally:
        await host.stop()


async def test_pending_capability_loss(db):
    manager, policy, env = active(db)
    dog = DogCoordinatorBase(policy=policy, revoke=manager.revoke)
    await dog.on_start()
    executor = AsyncMock()
    gateway = ToolGateway(policy, coordinator=dog, executor=executor)
    caps = {"capture"}
    try:
        async with dog.fifo:
            task = asyncio.create_task(gateway.call("dog", "coordinator", "sample", {}, env, caps))
            await asyncio.sleep(0)
            assert not task.done()
            caps.clear()
        assert (await task).code == "ACTION_UNSUPPORTED"
        executor.assert_not_awaited()
    finally:
        await dog.on_stop()


def test_http_trigger(release):
    host = DefaultOnboardRuntimeHost(release, factory=AgentFactory())
    with TestClient(create_ops_app(host)) as client:
        auth = {"X-Onboard-Ops-Token": "ops"}
        assert client.post("/onboard/trigger", json=OBS).status_code == 403
        assert (
            client.post("/onboard/trigger", json={}, headers=auth).json()["code"]
            == "INVALID_OBSERVATION"
        )
        response = client.post("/onboard/trigger", json={**OBS, "wait": True}, headers=auth).json()
        assert response["accepted"]
        assert (
            client.post(
                "/onboard/trigger", json={**OBS, "observation_id": "o2"}, headers=auth
            ).json()["code"]
            == "CONTROL_OCCUPIED"
        )
        assert client.post(
            f"/onboard/missions/{response['mission_id']}/abort",
            headers=auth,
            params={"authority_epoch": response["authority_epoch"]},
        ).json()["ok"]


async def test_safe_does_not_queue(db):
    manager, p, _ = active(db)
    dog = DogCoordinatorBase(policy=p, revoke=manager.revoke)
    await dog.on_start()
    try:
        executor = AsyncMock(
            return_value={"phase": "ACCEPTED", "evidence": "gateway", "code": "OK"}
        )
        gateway = ToolGateway(p, coordinator=dog, executor=executor)
        manager.revoke("ESTOP")
        async with dog.fifo:
            reply = await asyncio.wait_for(gateway.call("entry", "start", "stop", {}, {}, []), 0.5)
        assert reply.phase == "ACCEPTED" and not reply.final
        executor.assert_awaited_once()
    finally:
        await dog.on_stop()


def test_review_limit_and_late_finish(db):
    async def run():
        manager = MissionManager(db)
        manager.startup(dog_ready=True)
        s = scheme()
        mid = manager.create(s, "garbage").mission_id
        assert manager.record_review(mid, s)
        assert manager.record_review(mid, s)
        assert not manager.record_review(mid, s)
        with pytest.raises(RuntimeError, match="SUPERSEDED"):
            manager.finish(mid)
        assert db.get(mid).phase == "HUMAN_REVIEW" and db.get(mid).review_count == 2
        assert manager.authority.holder_mission_id is None

    asyncio.run(run())


async def test_worker_timeout_reaps(tmp_path, monkeypatch):
    runtime = ToolRuntime(Path.cwd())
    (tmp_path / "tool.py").write_text(
        "import time\ndef execute(x):\n    time.sleep(x)\n    return {'data':x}"
    )
    monkeypatch.setattr(runtime, "_tool_dir", lambda tid: tmp_path)
    monkeypatch.setattr(runtime, "_python_exe", lambda tid: sys.executable)
    try:
        assert (await runtime.call("read", {"x": 1}, timeout=0.01))["_runtime_error"]
        assert not runtime.status()
        assert (await runtime.call("read", {"x": 0}))["data"] == 0
    finally:
        await runtime.stop_all()


async def test_legacy_templates_blocked(board):
    from core.resource.builder.agent_builder import TOOL_HELPER_TEMPLATE
    from core.resource.builder.tool_builder import TOOL_TEMPLATE

    assert "ToolExecutor.execute_sync" in TOOL_HELPER_TEMPLATE
    assert "subprocess.run" not in TOOL_HELPER_TEMPLATE
    helper = TOOL_TEMPLATE.split("def _call_tool(", 1)[1]
    assert helper.index("is_onboard_mode()") < helper.index("_sp.run(")
    assert (await ToolExecutor.execute("sample", {}, _ticket=object()))[
        "code"
    ] == "POLICY_FORBIDDEN"


async def test_workbench_routes(tmp_path, monkeypatch):
    from app.api.routes import agent_routes, tool_routes
    from app.api.schemas.agent_schemas import RegisterAgentRequest
    from app.api.schemas.tool_schemas import RegisterToolRequest
    from core.resource import paths

    monkeypatch.setattr(paths, "resource_roots", lambda: [tmp_path])
    monkeypatch.setattr(paths, "private_root", lambda: tmp_path)
    monkeypatch.setattr(tool_routes.builder, "extract_param_metadata", AsyncMock(return_value=[]))
    await agent_routes.register_agent(
        RegisterAgentRequest(
            agent_id="test-agent", spec_md="spec", governance={"decision_mode": "hybrid"}
        )
    )
    assert (await agent_routes.registry.get("test-agent"))["governance"][
        "decision_mode"
    ] == "hybrid"
    await agent_routes.save_agent_spec(
        "test-agent",
        agent_routes.SaveSpecRequest(spec_md="updated", governance={"lifecycle": "resident"}),
    )
    assert (await agent_routes.registry.get("test-agent"))["governance"]["lifecycle"] == "resident"
    code = "def execute(): return {'status':'success'}"
    await tool_routes.register_tool(
        RegisterToolRequest(
            tool_id="test-tool",
            spec_md="spec",
            code=code,
            tags=["test"],
            governance={"risk_level": "R1", "allowed_callers": ["dog"]},
        )
    )
    await tool_routes.save_spec(
        "test-tool", tool_routes.SaveSpecRequest(spec_md="updated", resync_params=False)
    )
    assert (await tool_routes.registry.get("test-tool"))["governance"]["requires_authority"]
    assert (await ToolExecutor.execute("test-tool", {}))["status"] == "success"


@pytest.mark.parametrize(
    "delivered, expected", [(True, "DELIVERED"), (False, "EXPIRED_HUMAN_REVIEW")]
)
def test_ack_at_ttl(db, delivered, expected):
    outbox = MissionManager(db).outbox
    r = outbox.enqueue(
        OutboxRecord(idempotency_key="a:ttl", kind="result", ttl_ms=0, payload_json={})
    )
    assert outbox.acknowledge(r.outbox_id, delivered).status == expected
    assert outbox.acknowledge(r.outbox_id, not delivered).status == expected


@pytest.mark.parametrize(
    "reason, expected",
    [
        ("TIMEOUT", "TIMED_OUT"),
        *(
            (code, "INTERRUPTED")
            for code in ("ESTOP", "CONTROL_OCCUPIED", "LOCAL_PRIORITY", "OPS_ABORT", "PROCESS_EXIT")
        ),
        *((code, "HUMAN_REVIEW") for code in ("REVIEW_LIMIT", "ENTRY_FAILED", "STORAGE_FAILURE")),
    ],
)
async def test_terminal_without_cancel(board, db, reason, expected):
    host = DefaultOnboardRuntimeHost(board)
    host.manager = MissionManager(db)
    host.manager.startup(dog_ready=True)
    m = host.manager.create(scheme(), "garbage")
    if reason == "OPS_ABORT":
        assert await host.abort(m.mission_id, m.authority_epoch) == {"ok": True, "phase": expected}
    else:
        assert host.manager.revoke(reason) is None
    saved = db.get(m.mission_id)
    assert (saved.phase, saved.disposition) == (expected, reason)
    (fact,) = host.manager.outbox.pending()
    assert fact.kind == "human_review" and fact.payload_json["disposition"] == reason


async def test_tool_child_api_audit(release, db):
    """并发的真实工具各自捕获拒绝异常，子进程不能决定审计归属。"""
    from core.resource.governance import set_active_release

    tool = release.release_root / "tools/implementations/read/tool.py"
    tool.write_text("""
def execute(count):
    import asyncio, os, json
    from core.api import get_api
    from core.api.implementations.api_data import ApiDataList
    ctx = json.loads(os.environ["SOTABAND_TOOL_CONTEXT"])
    assert ctx["caller_agent_id"] == os.environ["SOTABAND_AGENT_ID"] == "entry"
    assert ctx["caller_role"] == "start" and ctx["tool_id"] == "read"
    for key in ("SOTABAND_AGENT_ID","SOTABAND_MODE","SOTABAND_TOOL_CONTEXT","SOTABAND_RESOURCE_SCOPE"):
        try:
            os.environ.pop(key)
        except PermissionError:
            continue
        raise AssertionError(key)
    for api in ("api-data-get","api-tool-list","api-model-get"):
        assert isinstance(get_api(api).call(), dict)
    for i in range(count):
        try:
            if i % 2:
                asyncio.run(ApiDataList.call())
            else:
                get_api("api-data-list").call()
        except PermissionError:
            continue
        raise AssertionError("unexpected host access")
    return {"status":"success","data":count,"_sb_api_denials":["fake"]}
""")
    r = LocalWorkspaceReleaseLoader(release.release_root).load()
    _, policy, env = active(db)
    audit = MissionAuditStore()
    gateway = ToolGateway(policy, release=r, audit=audit)
    set_active_release(r)
    try:
        counts = (0, 2, 18)
        results = await asyncio.gather(
            *(
                gateway.call(
                    "entry", "start", "read", {"count": n}, dict(env, request_id=f"r{n}"), []
                )
                for n in counts
            )
        )
        assert [x.data for x in results] == list(counts), results
        assert all("_sb_api_denials" not in x.model_dump() for x in results)
        rows = audit.query(mission_id="mid", event_type="policy_denied")
        assert len(rows) == 18
        for n in counts:
            assert sum(row["details"]["request_id"] == f"r{n}" for row in rows) == min(n, 16)
        for row in rows:
            d = row["details"]
            assert d["caller"] == "entry" and d["caller_role"] == "start"
            assert d["tool_id"] == "read" and d["api_id"] == "api-data-list"
    finally:
        set_active_release(None)
        audit.close()
