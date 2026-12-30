"""PR-A fault injection across real host, service and tool boundaries."""

import asyncio
import json
import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from packaging.requirements import Requirement

from app.onboard import create_ops_app
from core.executor.tool_executor import ToolExecutor
from core.observability.run_audit import RunAuditStore
from core.runtime.file_lock import FileLock
from core.runtime.release import LocalWorkspaceReleaseLoader
from tests.platform_base.mocks.release import AGENT, Workspace, event
from tests.platform_base.test_p0_runtime_closure import complete, running, service_call, until

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def w(tmp_path, monkeypatch):
    return Workspace(tmp_path, monkeypatch)


def authorize(w, *ops):
    w.approve("agent", "listener", *ops)
    w.config["runtime_permissions"] = [
        {"service_id": "svc", "operations": ops, "schemes": ["demo"]}
    ]


def second_scheme(w):
    w.save()
    (w.root / "schemes/other.json").write_text(
        json.dumps(w.scheme | {"scheme_id": "other", "trigger_types": ["other"]})
    )


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX termination signal")
async def test_k01_no_http_sigterm_releases_lock(w):
    w.service()
    w.save()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.onboard",
        "--no-ops-http",
        "--release-root",
        str(w.root),
        "--runtime-dir",
        str(w.runtime.runtime_dir),
        cwd=ROOT,
        start_new_session=True,
    )
    path = w.runtime.runtime_dir / "run.db"
    lock = w.runtime.runtime_dir / "host.lock"
    try:
        await until(lambda: path.exists() or proc.returncode is not None)
        assert proc.returncode is None
        with pytest.raises(RuntimeError), FileLock(lock):
            pytest.fail("second writer")
        proc.terminate()
        assert await asyncio.wait_for(proc.wait(), 12) == 0
        with FileLock(lock):
            pass
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def test_k01_windows_lock_branch(monkeypatch, tmp_path):
    held = set()

    def locking(fd, mode, length):
        assert length == 1 and os.lseek(fd, 0, os.SEEK_CUR) == 0
        if mode == 1:
            if held:
                raise OSError("busy")
            held.add(fd)
        else:
            assert mode == 2
            held.remove(fd)

    monkeypatch.setattr("core.runtime.file_lock.os", SimpleNamespace(name="nt"))
    monkeypatch.setitem(
        sys.modules, "msvcrt", SimpleNamespace(locking=locking, LK_NBLCK=1, LK_UNLCK=2)
    )
    first, second = FileLock(tmp_path / "lock"), FileLock(tmp_path / "lock")
    with first, pytest.raises(RuntimeError, match="already running"):
        second.acquire()
    with second:
        assert held
    assert not held


def test_k01_dependency_marker():
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    marker = next(Requirement(d).marker for d in deps if d.startswith("pysqlite3-binary"))
    for platform, arch, expected in [
        ("linux", "x86_64", True),
        ("linux", "aarch64", False),
        ("win32", "AMD64", False),
    ]:
        assert marker.evaluate({"sys_platform": platform, "platform_machine": arch}) is expected


async def test_k02_service_without_enabled_scheme_backoff(w):
    w.scheme["enabled"] = False
    w.service()
    async with running(w) as h:
        assert h.status()["enabled_scheme_count"] == 0
        assert h.status()["ready"]
        old = h.factory._instances["listener"]
        old.proc.kill()
        await until(lambda: h.audit.query(event_type="supervisor_exit"))
        assert (await h.trigger(event()))["code"] == "NOT_READY"
        await until(lambda: h.audit.query(event_type="supervisor_restarted"))
        exited = h.audit.query(event_type="supervisor_exit")[0]
        restarted = h.audit.query(event_type="supervisor_restarted")[0]
        assert restarted["at_ms"] - exited["at_ms"] >= int(1000 * h.supervisor.backoff[0])
        assert restarted["details"]["generation"] > old.generation and h.status()["ready"]
        assert not h.manager.active_runs


@pytest.mark.parametrize(
    ("patch", "error"),
    [
        ({"entry_role": "missing"}, "入口缺失"),
        (
            {"edges": [{"from_role": "start", "to_role": "missing", "methods": ["send"]}]},
            "未知角色",
        ),
        (
            {"edges": [{"from_role": "start", "to_role": "start", "kind": "publish"}]},
            "缺少方法或频道",
        ),
        ({"trigger_types": ["other"]}, "触发类型冲突"),
    ],
)
def test_k03_invalid_topology(w, patch, error):
    second_scheme(w)
    w.scheme.update(patch)
    w.save()
    with pytest.raises(ValueError, match=error):
        LocalWorkspaceReleaseLoader(w.root).load()


@pytest.mark.parametrize("first", ["ops", "service:svc"])
async def test_k04_http_ipc_single_slot(w, first, tmp_path, monkeypatch):
    # Make a real child initiate the IPC request after the host is ready.
    signal = tmp_path / "start"
    w.service(
        AGENT
        + f"""
    async def on_start(self):
        self.spawn_task(self.listen())

    async def listen(self):
        from pathlib import Path
        while not Path({str(signal)!r}).exists():
            await asyncio.sleep(.01)
        reply = await self.start_run("one", "test", {{"wait": True}})
        await self._bus.subscribe(["reply-" + reply["result"]["code"]])
"""
    )
    authorize(w, "run.start")
    w.runtime.ops_token = "local"
    async with (
        running(w) as h,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_ops_app(h)),
            base_url="http://local",
            headers={"X-Onboard-Ops-Token": "local"},
        ) as client,
    ):
        # Both transports must reach admission before either is released.
        original = h.trigger
        ready = asyncio.Barrier(2)
        admitted = asyncio.Event()

        async def simultaneous(data, *, source="ops"):
            await ready.wait()
            if source != first:
                await admitted.wait()
            reply = await original(data, source=source)
            admitted.set()
            return reply

        data = event(wait=True)
        with monkeypatch.context() as patch:
            patch.setattr(h, "trigger", simultaneous)
            signal.touch()
            async with asyncio.timeout(6):
                http = await client.post("/onboard/trigger", json=data)
                expected = "RUN_BUSY" if first == "ops" else "CREATED"
                await until(lambda: "reply-" + expected in h.factory.bus_status()["channels"])
        assert http.status_code == (200 if first == "ops" else 409)
        assert http.json()["code"] == ("CREATED" if first == "ops" else "RUN_BUSY")
        (run,) = h.status()["active_runs"]
        assert run["trigger_source"] == first

        async def resubmit(payload):
            if first == "ops":
                return (await client.post("/onboard/trigger", json=payload)).json()
            return (await service_call(h, "run.start", payload))["result"]

        duplicate = await resubmit(data)
        assert duplicate["code"] == "DUPLICATE" and duplicate["run_id"] == run["run_id"]
        assert (await resubmit(event(wait=False)))["code"] == "EVENT_CONFLICT"
        assert len(h.audit.query(event_type="run_created")) == 1


async def test_k04_reused_service_subscriptions_and_artifacts(w):
    w.service(
        AGENT.replace(
            "data=kwargs.get('payload',{})",
            """data=kwargs.get('payload',{})
        if data.get('subscribe'):
            await self._bus.subscribe(['temporary'])""",
        )
        + """
    async def on_start(self):
        await self._bus.subscribe(['always'])
"""
    )
    w.scheme["roles"]["start"]["agent_id"] = "listener"
    w.add(
        "tool",
        "compute",
        """def execute(x):
    return {"status":"success","artifacts":[{"artifact_id":"item","name":"a","media_type":"text/plain","sha256":"a"*64}]}
""",
    )
    async with running(w) as h:
        old = h.factory._instances["listener"]
        rid = (await h.trigger(event(subscribe=True, wait=True)))["run_id"]
        await until(lambda: "temporary" in h.factory.bus_status()["channels"])
        await h.cancel(rid)
        assert await h.manager.wait_stopped(rid)
        assert h.factory.bus_status()["channels"] == {"always": ["listener"]}
        await complete(h, key="with", tool="compute")
        produced = h.audit.query(event_type="tool_result")[0]["run_id"]
        assert [a.artifact_id for a in h.manager.artifacts.list_for(produced)] == ["item"]
        other = (await h.trigger(event("without", wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(other))
        assert h.factory._instances["listener"] is old
        assert h.factory.bus_status()["channels"] == {"always": ["listener"]}
        assert not h.manager.artifacts.list_for(other)


async def test_k05_cross_scheme_control_denied_and_audited(w):
    w.service()
    authorize(w, "run.cancel", "run.status")
    second_scheme(w)
    async with running(w) as h:
        rid = (await h.trigger(event(wait=True) | {"event_type": "other"}))["run_id"]
        for op in ("run.cancel", "run.status"):
            assert (await service_call(h, op, {"run_id": rid}))["error"] == "ACCESS_DENIED"
        assert len(h.audit.query(event_type="runtime_denied", actor="svc")) == 2
        await until(lambda: h.manager.can_dispatch(rid))


async def test_k05_run_call_cannot_be_relabelled_as_service(w):
    w.service()
    w.scheme["roles"]["start"]["agent_id"] = "listener"
    w.config["tool_acl"] = [{"tool_id": "compute", "scope": "run", "allowed_services": ["svc"]}]
    w.approve("agent", "listener", "tool:compute")
    w.approve("tool", "compute", "restricted")
    async with running(w) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        rec = h.factory._instances["listener"]
        parent = next(iter(h.participants[rid].requests))
        assert (await h.cancel(rid))["dispatch_blocked"]
        for ctx in ({"req_id": parent, "run_id": rid}, {"req_id": parent}, {}):
            await h.factory._gateway_call(
                rec, {"req": "x", "run": ctx, "tool_id": "compute", "params": {"x": 2}}
            )
        rejected = h.audit.query(event_type="tool_rejected", actor="listener")
        assert len(rejected) == 3 and all(r["details"]["code"] == "ACCESS_DENIED" for r in rejected)
        assert not h.audit.query(event_type="tool_result")


async def test_k05_rejected_rpc_and_non_service_control_audited(w):
    w.service()
    w.scheme["roles"]["other"] = {"agent_id": "listener"}
    async with running(w) as h:
        assert not (await complete(h, to="listener", method="unbound", args={}))["ok"]
        assert not (await complete(h, key="control", op="run.status", params={"run_id": "other"}))[
            "ok"
        ]
        assert h.audit.query(event_type="rpc_denied", actor="entry")
        assert h.audit.query(event_type="runtime_denied", actor="entry")


async def test_k05_http_approval_required_before_start(w):
    w.service()
    w.rows["agent"]["listener"]["governance"]["allowed_http"] = True
    w.config["services"][0]["allowed_http"] = True
    h = w.host()
    with pytest.raises(PermissionError):
        await h.start()
    assert not h.factory.is_running("listener")
    audit = RunAuditStore(w.runtime.runtime_dir / "run_audit.db", readonly=True)
    try:
        assert audit.query(event_type="release_denied", source="host")
    finally:
        audit.close()


async def test_k06_expired_in_queue_and_late_reply(w, monkeypatch):
    execute = AsyncMock()
    monkeypatch.setattr(ToolExecutor, "_execute_approved", execute)
    async with running(w) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        b = h.participants[rid].bindings["entry"]
        req = next(iter(h.factory._bus_pending))
        async with h.gateway.slots["compute"]:
            pending = asyncio.create_task(
                h.gateway.call(
                    b.principal, "compute", {}, {"run_id": rid, "operation_id": "late"}, b
                )
            )
            await asyncio.sleep(0)
            assert not pending.done()
            run = h.manager.active_runs[rid]
            h.manager.active_runs[rid] = run.model_copy(update={"deadline_ms": 0})
        assert (await pending).code == "ACCESS_DENIED"
        execute.assert_not_awaited()
        assert h.store.operation("late") is None
        h.manager.expire_due()
        assert await h.manager.wait_stopped(rid)
        new = (await h.trigger(event("next", wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(new))
        await h.factory._route_frame(
            "entry", {"type": "agent_reply", "req": req, "ok": True, "result": "late"}
        )
        assert h.store.get(rid).phase == "TIMED_OUT"
        assert all(not fut.done() for _, fut in h.factory._bus_pending.values())
        assert h.manager.can_dispatch(new)


@pytest.mark.parametrize("fault", ["exit", "deadline"])
async def test_k07_nested_cancellation_and_listener_survival(w, monkeypatch, fault):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        try:
            await asyncio.sleep(100)
        finally:
            stopped.set()

    monkeypatch.setattr(ToolExecutor, "_execute_approved", slow)
    w.service()
    w.add(
        "agent",
        "worker",
        AGENT.replace(
            "data=kwargs.get('payload',{})",
            """data=kwargs.get('payload',{})
        if data.get('check'):
            data={'cleanup':self.cleaned,'listening':not self.listen.done()}
        else:
            self.spawn_task(self.background())
            await self.active.wait()""",
        )
        + """
    async def on_start(self):
        self.cleaned=False
        self.active=asyncio.Event()
        self.listen=self.spawn_task(asyncio.sleep(100))
    async def background(self):
        try:
            self.active.set()
            await asyncio.sleep(100)
        finally:
            self.cleaned=True
""",
        lifecycle="resident",
    )
    w.config["services"].append({"agent_id": "worker", "service_id": "processing"})
    w.scheme["roles"]["handler"] = {"agent_id": "worker", "allowed_tools": ["compute"]}
    w.scheme["edges"] = [{"from_role": "start", "to_role": "handler", "methods": ["work"]}]
    async with running(w) as h:
        worker = h.factory._instances["worker"]
        dest = {"to": "worker", "method": "work"}
        rid = (await h.trigger(event(**dest, args={"tool": "compute", "key": "nested"})))["run_id"]
        await asyncio.wait_for(started.wait(), 8)
        assert len(h.factory._bus_pending) == 2
        if fault == "exit":
            h.factory._instances["listener"].proc.kill()
        else:
            h.manager.active_runs[rid] = h.manager.active_runs[rid].model_copy(
                update={"deadline_ms": 0}
            )
        async with asyncio.timeout(6):
            await until(lambda: rid not in h.manager.active_runs)
            await stopped.wait()
        assert h.store.get(rid).termination_reason == (
            "PROCESS_EXIT" if fault == "exit" else "DEADLINE"
        )
        assert not h.factory._bus_pending and not worker.routes
        assert h.store.operation("nested").code == "UNKNOWN"
        await until(lambda: h.status()["ready"])
        assert h.factory._instances["worker"] is worker
        response = await complete(h, key="probe", **dest, args={"check": True})
        assert response["result"] == {"cleanup": True, "listening": True}


async def test_k08_lost_reply_durable_dedup(w, tmp_path):
    count = tmp_path / "executions"
    w.add(
        "tool",
        "compute",
        f"""def execute(x):
    with open({str(count)!r},"a") as stream:
        stream.write(str(x))
    raise SystemExit(7)
""",
    )
    async with running(w) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        b = h.participants[rid].bindings["entry"]

        async def invoke(x):
            return await h.gateway.call(
                b.principal, "compute", {"x": x}, {"run_id": rid, "operation_id": "fixed"}, b
            )

        first = await invoke(1)
        assert first.status == first.dispatch_state == "unknown", first
        assert (await invoke(1)).code == "DUPLICATE_OPERATION"
        assert (await invoke(2)).code == "IDEMPOTENCY_CONFLICT"
        assert count.read_text() == "1"
        assert h.store.operation("fixed").code == "UNKNOWN"


async def test_k09_unconfirmed_reset_and_old_request_isolation(w, monkeypatch):
    w.service()
    w.scheme["roles"]["start"]["agent_id"] = "listener"
    async with running(w) as h:
        old = h.factory._instances["listener"]
        original = h.factory._control

        async def lost_ack(rec, kind, *args, **kwargs):
            if rec is old and kind == "run_reset":
                return {"stage": "accepted"}
            return await original(rec, kind, *args, **kwargs)

        monkeypatch.setattr(h.factory, "_control", lost_ack)
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        req = next(iter(h.participants[rid].requests))
        await h.cancel(rid)
        assert await h.manager.wait_stopped(rid)
        await until(lambda: h.status()["ready"])
        current = h.factory._instances["listener"]
        assert old.proc.returncode is not None and current.generation > old.generation
        assert h.audit.query(event_type="instance_isolated", run_id=rid)
        new = (await h.trigger(event("next", wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(new))
        for gen, parent in [
            (old.generation, next(iter(h.participants[new].requests))),
            (current.generation, req),
        ]:
            frame = {
                "from": "listener",
                "tool_id": "compute",
                "params": {"x": 1},
                "run": {
                    "caller_agent_id": "listener",
                    "caller_instance_id": current.instance_id,
                    "instance_generation": gen,
                    "run_id": new,
                    "parent_call_id": parent,
                },
            }
            assert (await h._tool(frame))["code"] == "ACCESS_DENIED"
        assert not h.audit.query(event_type="tool_result")


@pytest.mark.parametrize("missing", ["acl", "agent", "tool", "kind", "digest", "grant"])
def test_k10_release_permissions_are_intersected(w, missing):
    w.service()
    w.scheme["roles"]["start"]["agent_id"] = "listener"
    w.config["tool_acl"] = [{"tool_id": "compute", "allowed_services": ["svc"]}]
    w.approve("agent", "listener", "tool:compute")
    w.approve("tool", "compute", "restricted")
    w.save()
    loader = LocalWorkspaceReleaseLoader(w.root)
    assert loader.load().tools["compute"]
    if missing == "acl":
        w.config.pop("tool_acl")
    elif missing in ("agent", "tool"):
        w.approvals = [a for a in w.approvals if a["resource_kind"] != missing]
    elif missing == "kind":
        w.approvals[1]["resource_kind"] = "agent"
    elif missing == "digest":
        w.approvals[1]["sha256"] = "0" * 64
    else:
        w.approvals[0]["approved_permissions"] = []
    w.save()
    with pytest.raises((ValueError, PermissionError)):
        loader.load()


async def test_k11_sqlite_readonly_fences_dispatch_but_not_cancel(w, monkeypatch):
    execute = AsyncMock()
    monkeypatch.setattr(ToolExecutor, "_execute_approved", execute)
    async with running(w) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        b = h.participants[rid].bindings["entry"]
        h.store.db.execute("PRAGMA query_only=1")
        result = await h.gateway.call(b.principal, "compute", {}, {"run_id": rid}, b)
        assert result.code == "STORAGE_FAILURE"
        assert not h.manager.healthy and not h.manager.can_dispatch(rid)
        assert not (await h.trigger(event("other")))["accepted"]
        assert (
            await h.gateway.call(b.principal, "compute", {}, {"run_id": rid}, b)
        ).code == "ACCESS_DENIED"
        assert (await h.cancel(rid))["dispatch_blocked"]
        assert await h.manager.wait_stopped(rid)
        assert not h.factory.is_running("entry")
        execute.assert_not_awaited()
    async with running(w) as restarted:
        assert restarted.store.get(rid).phase == "INTERRUPTED"
        assert not restarted.manager.active_runs


async def test_k11_reopen_interrupted_without_replaying(w, tmp_path):
    from core.run.manager import RunManager
    from core.run.store import RunStore

    count = tmp_path / "external"
    store = RunStore(w.runtime.runtime_dir / "run.db")
    try:
        m = RunManager(store)
        rid = m.start_run(
            **event(),
            trigger_source="ops",
            initiator="ops",
            release_id="old",
            scheme_id="demo",
            scheme_version="1",
            timeout_ms=30000,
        )["run_id"]
        assert m.mark_running(rid)

        def send(_):
            with count.open("a") as out:
                out.write("1")

        m.dispatch(rid, "unanswered", "compute", "entry", {"x": 1}, send)
    finally:
        store.close()
    w.add(
        "tool",
        "compute",
        f"""def execute(x):
    with open({str(count)!r},"a") as out:
        out.write("2")
    return {{"status":"success"}}
""",
    )
    async with running(w) as h:
        assert h.store.get(rid).phase == "INTERRUPTED"
        assert h.store.operation("unanswered").code == "UNKNOWN"
        assert (await h.trigger(event()))["code"] == "DUPLICATE"
        assert not h.manager.active_runs
        assert not h.factory.is_running("entry")
        assert {p.name for p in w.runtime.runtime_dir.glob("*.db")} == {"run.db", "run_audit.db"}
        assert count.read_text() == "1"


async def test_k05_forged_identity_and_parent_do_not_grant_permissions(w):
    w.service()
    w.scheme["roles"]["start"]["allowed_tools"] = []
    w.scheme["roles"]["target"] = {"agent_id": "listener", "allowed_tools": ["compute"]}
    w.approve("agent", "listener", "tool:compute")
    w.approve("tool", "compute", "restricted")
    w.config["tool_acl"] = [{"tool_id": "compute", "allowed_services": ["svc"]}]
    async with running(w) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        sender = h.factory._instances["entry"]
        for request_id in (next(iter(h.participants[rid].requests)), "unissued"):
            frame = {
                "req": "attempt",
                "from": "listener",
                "tool_id": "compute",
                "params": {"x": 4},
                "run": {
                    "caller_agent_id": "listener",
                    "caller_instance_id": "listener",
                    "role_id": "target",
                    "service_id": "svc",
                    "run_id": rid,
                    "req_id": request_id,
                },
            }
            await h.factory._gateway_call(sender, frame)
        denied = h.audit.query(run_id=rid, event_type="tool_rejected")
        assert [r["actor"] for r in denied] == ["entry", "entry"]
        assert not h.audit.query(run_id=rid, event_type="tool_result")
        assert h.store.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 0


async def test_k07_cleanup_timeout_keeps_slot_unavailable(w):
    from core.run.manager import RunManager
    from core.run.store import RunStore

    store = RunStore(w.runtime.runtime_dir / "run.db")
    cancelled = asyncio.Event()

    async def stalled(_):
        try:
            await asyncio.sleep(100)
        finally:
            cancelled.set()

    try:
        manager = RunManager(store, cleanup=stalled, cleanup_timeout=0.05)
        opts = {
            "trigger_source": "ops",
            "initiator": "ops",
            "release_id": "r",
            "scheme_id": "demo",
            "scheme_version": "1",
            "timeout_ms": 30000,
        }
        rid = manager.start_run(**event(), **opts)["run_id"]
        assert manager.mark_running(rid)
        assert manager.cancel_run(rid)["dispatch_blocked"]
        assert not await asyncio.wait_for(manager.wait_stopped(rid), 2)
        assert cancelled.is_set() and not manager.healthy
        assert rid in manager.active_runs and not manager.can_dispatch(rid)
        assert not manager.start_run(**event("next"), **opts)["accepted"]
    finally:
        store.close()


async def test_k05_undeclared_publish_denied_and_audited(w):
    w.service(
        AGENT
        + """
    async def on_start(self):
        await self._bus.subscribe(["updates"])
"""
    )
    w.scheme["roles"]["recipient"] = {"agent_id": "listener"}
    async with running(w) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        rec = h.factory._instances["entry"]
        result = await h.factory.bus_publish(
            "updates",
            {},
            src="entry",
            source=rec,
            run={"run_id": rid, "req_id": next(iter(h.participants[rid].requests))},
        )
        assert result["failed"] == ["listener"] and not result["delivered"]
        assert h.audit.query(event_type="publish_denied", actor="entry", run_id=rid)
