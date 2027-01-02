"""Real subprocess and SQLite integration, including the service control channel."""

import ast
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.onboard import create_ops_app
from core.executor.tool_executor import ToolExecutor
from core.run.models import now_ms
from core.user_db import sqlite3
from tests.platform_base.mocks.release import AGENT, Workspace, event

pytestmark = pytest.mark.unit


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    return Workspace(tmp_path, monkeypatch)


@asynccontextmanager
async def running(w):
    host = w.host()
    await host.start()
    try:
        yield host
    finally:
        await host.stop()


async def until(check):
    async with asyncio.timeout(12):
        while not check():
            await asyncio.sleep(0.02)


async def complete(host, **data):
    rid = (await host.trigger(event(**data)))["run_id"]
    await until(lambda: rid not in host.manager.active_runs)
    run = host.store.get(rid)
    assert run.phase == "COMPLETED", run
    return ast.literal_eval(run.result_summary)


async def test_zero_services_and_real_execution(workspace):
    async with running(workspace) as h:
        assert h.status()["ready"] and not h.status()["services"]
        outcome = await complete(h, tool="compute")
        assert outcome["status"] == "succeeded" and outcome["data"] == 3
        assert h.store.operation(outcome["operation_id"]).dispatch_state == "completed"
        assert h.audit.query(event_type="tool_result")[0]["actor"] == "entry"


async def test_stale_caller_rejected_with_audit(workspace):
    async with running(workspace) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        group = h.participants[rid]
        principal = group.bindings["entry"].principal
        ctx = {
            "run_id": rid,
            "operation_id": "stale",
            "caller_agent_id": "entry",
            "caller_instance_id": principal.instance_id,
            "instance_generation": principal.generation + 1,
            "parent_call_id": next(iter(group.requests)),
        }
        reply = await h._tool({"from": "entry", "tool_id": "compute", "run": ctx, "params": {}})
        assert reply["code"] == "ACCESS_DENIED" and reply["dispatch_state"] == "not_dispatched"
        assert h.store.operation("stale") is None
        (row,) = h.audit.query(run_id=rid, actor="entry", event_type="tool_rejected")
        assert row["source"] == "host"
        assert row["details"] == {"tool_id": "compute", "code": "ACCESS_DENIED"}


@pytest.mark.parametrize("failure", ["invalid", "result", "artifact"])
async def test_confirmed_outcome_survives_recording_errors(workspace, monkeypatch, caplog, failure):
    async with running(workspace) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        binding = h.participants[rid].bindings["entry"]
        ref = {"artifact_id": "ok", "name": "a", "media_type": "text/plain", "sha256": "a" * 64}
        execute = AsyncMock(
            return_value={"status": "success", "data": 7, "artifacts": [None, {}, ref]}
        )
        monkeypatch.setattr(ToolExecutor, "_execute_approved", execute)
        if failure == "result":
            monkeypatch.setattr(
                h.manager, "record_result", Mock(side_effect=sqlite3.OperationalError("disk"))
            )
        if failure == "artifact":
            monkeypatch.setattr(h.manager.artifacts, "register", Mock(side_effect=OSError("disk")))
        result = await h.gateway.call(binding.principal, "compute", {}, {"run_id": rid}, binding)
        execute.assert_awaited_once()
        assert result.status == "succeeded" and result.data == 7
        assert h.manager.healthy is (failure == "invalid")
        assert h.manager.can_dispatch(rid) is (failure == "invalid")
        (row,) = h.audit.query(run_id=rid, actor="entry", event_type="tool_result")
        assert row["details"]["status"] == "succeeded"
        assert row["details"]["persisted"] is (failure != "result")
        if failure != "artifact":
            assert [a.artifact_id for a in h.manager.artifacts.list_for(rid)] == ["ok"]
        assert "Tool outcome not confirmed" not in caplog.text


async def test_one_slot_and_cancel(workspace):
    async with running(workspace) as h:
        first, dup, busy = await asyncio.gather(
            h.trigger(event(wait=True)), h.trigger(event(wait=True)), h.trigger(event("other"))
        )
        rid = first["run_id"]
        assert dup["run_id"] == rid and busy["code"] == "RUN_BUSY"
        assert (await h.trigger(event()))["code"] == "EVENT_CONFLICT"
        await until(lambda: h.manager.can_dispatch(rid))
        assert (await h.cancel(rid))["dispatch_blocked"]
        assert not h.manager.can_dispatch(rid)
        assert (await h.trigger(event("new")))["code"] == "RUN_BUSY"
        assert await h.manager.wait_stopped(rid)
        assert h.store.get(rid).phase == "CANCELLED"
        assert not h.factory.is_running("entry")


async def test_missing_and_denied_same_response(workspace):
    workspace.service()
    async with running(workspace) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        for op in ("run.status", "run.cancel"):
            for target in (rid, "missing"):
                response = await service_call(h, op, {"run_id": target})
                assert not response["ok"] and response["error"] == "ACCESS_DENIED"


async def service_call(host, operation, params):
    factory = host.factory
    record = factory._instances["listener"]
    replies = []
    original = factory._deliver

    async def capture(aid, frame):
        if frame.get("req") == "probe":
            replies.append(frame)
            return True
        return await original(aid, frame)

    factory._deliver = capture
    try:
        await factory._runtime_call(
            record, {"req": "probe", "operation": operation, "params": params}
        )
        return replies[0]
    finally:
        factory._deliver = original


async def test_service_background_start(workspace):
    workspace.service(
        AGENT
        + """
    async def on_start(self):
        self.spawn_task(self.listen())

    async def listen(self):
        await asyncio.sleep(.25)
        reply=await self.start_run("auto","test",{"wait":True})
        rid=reply["result"]["run_id"]
        await self.cancel_run(rid)
"""
    )
    workspace.approve("agent", "listener", "run.start", "run.cancel")
    workspace.config["runtime_permissions"] = [
        {"service_id": "svc", "operations": ["run.start", "run.cancel"], "schemes": ["demo"]}
    ]
    async with running(workspace) as h:
        await until(lambda: h.audit.query(event_type="run_cancelled"))
        assert len(h.audit.query(event_type="runtime_call", actor="svc")) == 2


async def test_service_controls_and_restart(workspace):
    workspace.service()
    ops = ["run.start", "run.status", "run.cancel"]
    workspace.approve("agent", "listener", *ops)
    workspace.config["runtime_permissions"] = [
        {"service_id": "svc", "operations": ops, "schemes": ["demo"]}
    ]
    async with running(workspace) as h:
        assert h.status()["services"][0]["ready"]
        rid = (await service_call(h, "run.start", event(wait=True)))["result"]["run_id"]
        await until(lambda: h.manager.can_dispatch(rid))
        assert (await service_call(h, "run.status", {"run_id": rid}))["result"][
            "phase"
        ] == "RUNNING"
        assert (await service_call(h, "run.cancel", {"run_id": rid}))["result"]["dispatch_blocked"]
        assert await h.manager.wait_stopped(rid)
        second = (await h.trigger(event("next", wait=True)))["run_id"]
        await until(lambda: h.manager.can_dispatch(second))
        record = h.factory._instances["listener"]
        record.proc.kill()
        await until(lambda: second not in h.manager.active_runs)
        assert h.store.get(second).termination_reason == "PROCESS_EXIT"
        await until(lambda: h.status()["ready"])
        assert h.factory._instances["listener"].generation > record.generation


async def test_reset_failure_replaces_instance(workspace):
    workspace.service(
        AGENT
        + """
    async def on_run_reset(self,run_id):
        return {"ok":False}
"""
    )
    workspace.scheme["roles"]["other"] = {"agent_id": "listener"}
    async with running(workspace) as h:
        generation = h.factory._instances["listener"].generation
        await complete(h)
        await until(lambda: h.status()["ready"])
        assert h.factory._instances["listener"].generation > generation
        assert h.audit.query(event_type="instance_isolated")


@pytest.mark.parametrize("method", ["allowed", "absent"])
async def test_rpc_and_tool_binding(workspace, method):
    workspace.service()
    workspace.scheme["roles"] = {
        "start": {"agent_id": "entry"},
        "other": {"agent_id": "listener", "allowed_tools": ["compute"]},
    }
    workspace.scheme["edges"] = [{"from_role": "start", "to_role": "other", "methods": ["allowed"]}]
    workspace.config["tool_acl"] = [{"tool_id": "compute", "allowed_services": ["svc"]}]
    workspace.approve("agent", "listener", "tool:compute")
    workspace.approve("tool", "compute", "restricted")
    async with running(workspace) as h:
        assert (await complete(h, tool="compute"))["code"] == "ACCESS_DENIED"
        result = await complete(
            h, key="other", to="listener", method=method, args={"tool": "compute"}
        )
        if method == "allowed":
            assert result["result"]["data"] == 3
        else:
            assert not result["ok"]


async def test_deadline(workspace):
    workspace.scheme["execution_limits"] = {"timeout_ms": 350}
    async with running(workspace) as h:
        rid = (await h.trigger(event(wait=True)))["run_id"]
        await until(lambda: rid not in h.manager.active_runs)
        run = h.store.get(rid)
        assert (run.phase, run.termination_reason) == ("TIMED_OUT", "DEADLINE")


async def test_entry_waits_for_run_clock(workspace, monkeypatch):
    # Let the event loop advance while the Run clock is still before its deadline.
    workspace.scheme["execution_limits"] = {"timeout_ms": 50}
    async with running(workspace) as h:
        clock = now_ms()
        monkeypatch.setattr("core.run.manager.now_ms", lambda: clock)
        rid = (await h.trigger(event(wait=True)))["run_id"]
        job = h.participants[rid].job
        await until(lambda: h.manager.can_dispatch(rid))
        # A child cannot opt out of its RPC timeout by claiming the host identity.
        reply = await h.factory.call_agent(
            "host", "entry", "run", timeout=None, run={"run_id": rid},
            source=h.factory._instances["entry"],
        )
        assert not reply["ok"] and "超时" in reply["error"]
        done, _ = await asyncio.wait({job}, timeout=0.15)
        assert not done
        clock = h.manager.active_runs[rid].deadline_ms
        await until(lambda: rid not in h.manager.active_runs)
        run = h.store.get(rid)
        assert (run.phase, run.termination_reason) == ("TIMED_OUT", "DEADLINE")
        assert not h.factory._bus_pending


def test_ops_http(workspace):
    workspace.runtime.ops_token = "private"
    headers = {"X-Onboard-Ops-Token": "private"}
    with TestClient(create_ops_app(workspace.host())) as client:
        url = "/onboard/trigger"
        assert client.get("/onboard/status").status_code == 403
        assert client.get("/onboard/status", headers=headers).json()["active_runs"] == []
        assert client.post(url, json=event()).status_code == 403
        assert client.post(url, json={**event(), "actor": "x"}, headers=headers).status_code == 422
        rid = client.post(url, json=event(wait=True), headers=headers).json()["run_id"]
        assert client.post(url, json=event("new"), headers=headers).status_code == 409
        assert client.post(f"/onboard/runs/{rid}/cancel", headers=headers).json()[
            "dispatch_blocked"
        ]


async def test_cancellation_fences_pending_work(workspace, monkeypatch):
    from core.executor.tool_executor import ToolExecutor

    starts = []

    async def slow(*args, **kwargs):
        starts.append(args[1])
        await asyncio.sleep(60)

    monkeypatch.setattr(ToolExecutor, "_execute_approved", slow)
    workspace.add(
        "agent",
        "entry",
        AGENT.replace(
            "data=kwargs.get('payload',{})",
            """await asyncio.gather(self.call_tool("compute",operation_id="first"),
                             self.call_tool("compute",operation_id="second"))
        data={}""",
        ),
    )
    async with running(workspace) as h:
        rid = (await h.trigger(event()))["run_id"]
        await until(
            lambda: (
                len(h.factory._instances["entry"].routes) == 2
                if "entry" in h.factory._instances
                else False
            )
        )
        assert (await h.cancel(rid))["dispatch_blocked"]
        assert await h.manager.wait_stopped(rid)
        assert starts == ["compute"]
        assert h.store.operation("first").code == "UNKNOWN"
        assert not h.store.operation("second")


async def test_independent_service_tool_is_journaled_once(workspace):
    workspace.service(
        AGENT
        + """
    async def on_start(self):
        self.spawn_task(self.listen())

    async def listen(self):
        await asyncio.sleep(.2)
        for value in (1,1,2):
            await self.call_tool("compute",{"x":value},operation_id="fixed")
"""
    )
    workspace.scheme["roles"]["start"]["allowed_tools"] = []
    workspace.config["services"][0]["allowed_tools"] = ["compute"]
    workspace.config["tool_acl"] = [
        {"tool_id": "compute", "scope": "service", "allowed_services": ["svc"]}
    ]
    workspace.approve("agent", "listener", "tool:compute")
    workspace.approve("tool", "compute", "restricted")
    async with running(workspace) as h:
        await until(lambda: h.audit.query(event_type="tool_rejected"))
        assert (
            h.audit.query(event_type="tool_rejected")[0]["details"]["code"]
            == "IDEMPOTENCY_CONFLICT"
        )
        assert len(h.audit.query(event_type="tool_result")) == 1
        assert h.store.operation("fixed").status == "succeeded"
        assert not h.manager.active_runs


async def test_reset_timeout_isolates_only_old_generation(workspace, monkeypatch):
    workspace.service()
    workspace.scheme["roles"]["other"] = {"agent_id": "listener"}
    async with running(workspace) as h:
        old = h.factory._instances["listener"]

        async def timeout(*args, **kwargs):
            raise TimeoutError

        monkeypatch.setattr(h.factory, "run_reset", timeout)
        await complete(h)
        await until(lambda: h.status()["ready"])
        assert old.proc.returncode is not None
        assert h.factory._instances["listener"].generation > old.generation


async def test_only_declared_tools_and_current_calls_can_dispatch(workspace):
    workspace.add("tool", "unbound", "def execute(): return {}")
    async with running(workspace) as h:
        outcome = await complete(h, tool="unbound")
        assert outcome["code"] == "ACCESS_DENIED"
        assert outcome["dispatch_state"] == "not_dispatched"
        assert not h.store.operation(outcome["operation_id"])
        assert (await complete(h, key="unknown", tool="__internal__"))["status"] == "rejected"


async def test_explicit_api_policy_reaches_child(workspace):
    code = AGENT.replace(
        "data=kwargs.get('payload',{})",
        """from core.api import get_api
        try:
            await get_api("api-tool-list").acall()
            data={"allowed":True}
        except PermissionError:
            data={"allowed":False}""",
    )
    workspace.add("agent", "entry", code)
    workspace.config["api_permissions"] = {"host": ["api-tool-list"]}
    async with running(workspace) as h:
        assert not (await complete(h))["allowed"]
        assert h.audit.query(event_type="api_denied")[0]["source"] == "agent"
