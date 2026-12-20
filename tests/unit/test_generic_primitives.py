"""Independent host primitives with temporary stores and synthetic resources."""

import asyncio
import hashlib
import json
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app import onboard
from config.settings import RuntimeConfig, settings
from core.agent.factory import AgentFactory, AgentInstanceRecord
from core.agent.protocol import FRAME_RUNTIME_CALL, FRAME_RUNTIME_CALL_RESPONSE, make_frame
from core.executor.invocation import InvocationResult, params_digest
from core.observability.run_audit import RunAuditStore
from core.run import ArtifactRef, RunManager, RunStore
from core.runtime.access_control import AccessControl, Principal, RunBinding
from core.runtime.deployment import Deployment, load_deployment
from core.runtime.file_lock import FileLock
from core.security.trusted_boundary import load_manifests
from core.user_db import sqlite3

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path):
    db = RunStore(tmp_path / "run.db")
    try:
        yield db
    finally:
        db.close()


def start(manager, event_id="first", **options):
    fields = {
        "trigger_source": "service",
        "event_type": "input",
        "initiator": "worker",
        "release_id": "r",
        "scheme_id": "task",
        "scheme_version": "1",
        "timeout_ms": 60000,
        "payload": {"b": 2, "a": 1},
    }
    return manager.start_run(event_id=event_id, **(fields | options))


def running(m):
    rid = start(m)["run_id"]
    assert m.mark_running(rid)
    return rid


def test_atomic_slot_and_dedup(store):
    m = RunManager(store)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda n: start(m, str(n)), range(16)))
    assert sum(r["code"] == "RUN_BUSY" for r in results) == 15
    (rid,) = m.active_runs
    key = store.get(rid).trigger_id
    assert start(m, key, payload={"a": 1, "b": 2})["run_id"] == rid
    assert start(m, key, payload={})["code"] == "EVENT_CONFLICT"
    assert start(m, key, event_type="other")["code"] == "EVENT_CONFLICT"
    assert start(m, key, trigger_source="other")["code"] == "RUN_BUSY"
    assert not m.can_dispatch(rid)


async def test_fence_before_cleanup(store):
    gate = asyncio.Event()

    async def cleanup(rid):
        assert not m.can_dispatch(rid)
        await gate.wait()

    m = RunManager(store, cleanup=cleanup)
    rid = running(m)
    assert m.cancel_run(rid)["dispatch_blocked"]
    assert m.cancel_run(rid)["phase"] == "CANCELLING"
    with pytest.raises(PermissionError):
        m.dispatch(rid, "x", "count", "a", {}, pytest.fail)
    assert start(m, "next")["code"] == "RUN_BUSY"
    gate.set()
    assert await m.wait_stopped(rid)
    assert store.get(rid).phase == "CANCELLED"
    new = start(m, "next")["run_id"]
    assert not m.cancel_run(rid)["accepted"]
    assert new in m.active_runs


async def test_failed_cleanup_does_not_free_slot(store):
    async def cleanup(_):
        return {"ok": False}

    m = RunManager(store, cleanup=cleanup)
    rid = running(m)
    m.cancel_run(rid)
    assert not await m.wait_stopped(rid)
    assert not m.healthy and not m.can_dispatch(rid)
    assert not start(m, "new")["accepted"]


async def test_expiry(store, monkeypatch):
    m = RunManager(store)
    rid = running(m)
    deadline = m.active_runs[rid].deadline_ms
    monkeypatch.setattr("core.run.manager.now_ms", lambda: deadline)
    assert not m.can_dispatch(rid)
    m.expire_due()
    assert await m.wait_stopped(rid)
    assert store.get(rid).phase == "TIMED_OUT"


def test_operations_and_recovery(store):
    m = RunManager(store)
    rid = running(m)
    sent = []
    op = m.dispatch(rid, "one", "count", "a", {"x": 1}, sent.append)
    assert sent[0].dispatch_state == "not_dispatched"
    assert m.dispatch(rid, "one", "count", "a", {"x": 1}, sent.append) == op
    with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
        m.dispatch(rid, "one", "count", "a", {"x": 2}, sent.append)
    assert len(sent) == 1
    done = m.dispatch(rid, "two", "count", "a", {}, sent.append)
    m.record_result(
        InvocationResult(
            operation_id="two",
            request_id=done.request_id,
            dispatch_state="completed",
            status="succeeded",
            code="OK",
        )
    )
    ref = ArtifactRef(
        run_id=rid, artifact_id="file", name="text", media_type="text/plain", sha256="0" * 64
    )
    m.artifacts.register(ref)
    store.close()
    reopened = RunStore(store.path)
    try:
        new = RunManager(reopened)
        new.startup()
        assert not new.active_runs and reopened.get(rid).phase == "INTERRUPTED"
        assert reopened.operation("one").code == "UNKNOWN"
        assert reopened.operation("two").status == "succeeded"
        assert start(new)["code"] == "DUPLICATE"
        assert new.artifacts.list_for(rid) == [ref]
    finally:
        reopened.close()


def test_unknown_no_resubmit(store):
    m = RunManager(store)
    rid = running(m)
    sent = []

    def lost(op):
        assert store.operation(op.operation_id) == op
        sent.append(op)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        m.dispatch(rid, "id", "count", "a", {}, lost)
    assert m.dispatch(rid, "id", "count", "a", {}, lost).dispatch_state == "unknown"
    assert len(sent) == 1
    assert params_digest({"b": 1, "a": 2}) == params_digest({"a": 2, "b": 1})
    with pytest.raises(ValueError):
        params_digest({"n": float("nan")})
    with pytest.raises(ValueError):
        InvocationResult(
            operation_id="x",
            request_id="y",
            dispatch_state="unknown",
            status="succeeded",
            code="OK",
        )


async def test_storage_failure_still_cancels(store):
    m = RunManager(store)
    rid = running(m)
    store.db.execute("PRAGMA query_only=ON")
    with pytest.raises(sqlite3.Error):
        m.dispatch(rid, "x", "count", "a", {}, pytest.fail)
    assert not m.healthy and not m.can_dispatch(rid)
    assert start(m, "new")["code"] == "STORAGE_FAILURE"
    assert m.cancel_run(rid)["dispatch_blocked"]
    assert await m.wait_stopped(rid)


def test_audit_origin_filters_and_readonly(tmp_path):
    path = tmp_path / "run_audit.db"
    audit = RunAuditStore(path)
    try:
        assert audit.record("saved", "first", actor="author")
        assert audit.report("author", "saved", {"source": "host"}, run_id="first")
        assert audit.record("other", "second")
        reader = RunAuditStore(path, readonly=True)
        try:
            (entry,) = reader.query(
                run_id="first", actor="author", source="agent", event_type="saved"
            )
            assert entry["source"] == "agent" and entry["details"]["source"] == "host"
            assert len(reader.query(source="host", event_type="saved")) == 1
            assert not reader.query(start_ms=entry["at_ms"] + 1, end_ms=entry["at_ms"])
            assert not reader.record("forbidden")
            assert len(audit.query()) == 3
        finally:
            reader.close()
    finally:
        audit.close()


ACTOR = Principal("same", "resident", 1, "svc")
CODES = {("agent", "same"): b"agent", ("tool", "same"): b"tool", ("tool", "plain"): b"plain"}


def approval(kind, code, permissions):
    return {
        "resource_kind": kind,
        "resource_id": "same",
        "sha256": hashlib.sha256(code).hexdigest(),
        "approved_permissions": permissions,
    }


def config(tmp_path):
    raw = {
        "schema_version": 1,
        "deployment_id": "test",
        "services": [{"service_id": "svc", "agent_id": "same", "critical": True}],
        "runtime_permissions": [
            {
                "service_id": "svc",
                "operations": ["run.start", "run.cancel", "run.status"],
                "schemes": ["task"],
            }
        ],
        "tool_acl": [{"tool_id": "same", "allowed_services": ["svc"]}],
    }
    approvals = [
        approval("agent", b"agent", ["run.start", "run.cancel", "run.status", "tool:same"]),
        approval("tool", b"tool", ["restricted"]),
    ]
    (tmp_path / "deployment.json").write_text(json.dumps(raw))
    (tmp_path / "trusted_boundaries.json").write_text(json.dumps(approvals))
    return raw, approvals


def policy(tmp_path, code=None, **kwargs):
    return AccessControl(
        load_deployment(tmp_path),
        load_manifests(tmp_path),
        code or CODES,
        current=lambda p: p.generation == 1,
        run_valid=lambda r: r == "valid",
        **kwargs,
    )


def test_access_intersection(tmp_path):
    config(tmp_path)
    acl = policy(tmp_path)
    assert acl.authorize_runtime_call(ACTOR, "run.start", "task").allowed
    assert not acl.authorize_runtime_call(ACTOR, "run.cancel", "other").allowed
    assert not acl.authorize_runtime_call(replace(ACTOR, generation=2), "run.start", "task").allowed
    caller = RunBinding("valid", ACTOR, "sender", frozenset({"same"}))

    def permitted(binding, run="valid"):
        return acl.authorize_tool_call(
            binding.principal, "same", run_id=run, binding=binding
        ).allowed

    assert permitted(caller)
    assert not permitted(caller, "expired")
    assert not permitted(replace(caller, allowed_tools=frozenset()))
    assert not permitted(replace(caller, principal=replace(ACTOR, service_id=None)))
    assert not acl.authorize_tool_call(ACTOR, "same").allowed
    target = replace(caller, role_id="listener")
    edges = [
        SimpleNamespace(kind="rpc", from_role="sender", to_role="listener", methods=["get"]),
        SimpleNamespace(kind="publish", from_role="sender", to_role="listener", channels=["news"]),
    ]
    assert acl.authorize_agent_call("valid", caller, target, edges, "get").allowed
    assert not acl.authorize_agent_call("valid", caller, target, edges, "other").allowed
    assert acl.authorize_publish("valid", caller, target, edges, "news").allowed
    assert not acl.authorize_publish("valid", target, caller, edges, "news").allowed


def test_ordinary_defaults(tmp_path):
    acl = policy(tmp_path)
    ordinary = replace(ACTOR, service_id=None)
    binding = RunBinding("valid", ordinary, "sender", frozenset({"plain"}))
    assert acl.authorize_tool_call(ordinary, "plain", run_id="valid", binding=binding).allowed
    assert not acl.authorize_runtime_call(ordinary, "run.start", "task").allowed
    with pytest.raises(PermissionError):
        policy(tmp_path, protected_tools={"plain"})


def test_typed_approval_rejections(tmp_path):
    raw, approvals = config(tmp_path)
    with pytest.raises(PermissionError):
        policy(tmp_path, CODES | {("tool", "same"): b"changed"})
    path = tmp_path / "trusted_boundaries.json"
    for subset in [approvals[:1], approvals[1:], []]:
        path.write_text(json.dumps(subset))
        with pytest.raises(PermissionError):
            policy(tmp_path)
    path.write_text(json.dumps(approvals))
    deploy = tmp_path / "deployment.json"
    raw["services"][0]["allowed_http"] = True
    deploy.write_text(json.dumps(raw))
    with pytest.raises(PermissionError):
        policy(tmp_path)
    raw["services"][0]["allowed_http"] = False
    raw["tool_acl"] = []
    deploy.write_text(json.dumps(raw))
    with pytest.raises(PermissionError, match="missing tool ACL"):
        policy(tmp_path)


@pytest.mark.parametrize(
    "invalid",
    [
        {"schema_version": True},
        {"schema_version": 2},
        {"unexpected": 1},
        {
            "runtime_permissions": [
                {"service_id": "missing", "operations": ["run.start"], "schemes": ["task"]}
            ]
        },
        {"services": [{"service_id": "bad", "agent_id": "a", "critical": "yes"}]},
        {"tool_acl": [{"tool_id": "test", "allowed_services": []}]},
    ],
)
def test_invalid_deployment(invalid):
    with pytest.raises(ValueError):
        Deployment.model_validate(invalid)


async def test_runtime_frame_auth_and_cancellation(tmp_path):
    config(tmp_path)
    f = AgentFactory()
    rec = AgentInstanceRecord(
        "resident", "same", "role", 1, SimpleNamespace(returncode=None), "", state="ready"
    )
    f._instances["resident"] = rec
    sent = asyncio.Queue()

    async def deliver(aid, frame):
        assert aid == "resident" and frame["type"] == FRAME_RUNTIME_CALL_RESPONSE
        sent.put_nowait(frame)
        return True

    f._deliver = deliver
    frame = make_frame(
        "o",
        FRAME_RUNTIME_CALL,
        req="r",
        operation="run.cancel",
        params={"run_id": "valid"},
        caller_agent_id="forged",
        instance_generation=777,
        service_id="bad",
        scope="run",
    )
    await f._route_frame("resident", frame)
    assert (await asyncio.wait_for(sent.get(), 1))["error"] == "ACCESS_DENIED"
    entered, release = asyncio.Event(), asyncio.Event()

    async def handler(request):
        entered.set()
        await release.wait()
        return request

    f.set_runtime_call_handler(
        handler, access=policy(tmp_path), resolve_target=lambda *args: ("svc", "task")
    )
    await f._route_frame("resident", frame)
    await asyncio.wait_for(entered.wait(), 1)

    async def ack(*args):
        return {"stage": "stopped"}

    f._control = ack
    await f.cancel_scope("resident")
    release.set()
    result = (await asyncio.wait_for(sent.get(), 1))["result"]
    assert result["caller_agent_id"] == "same" and result["caller_instance_id"] == "resident"
    assert result["scope"] == "service" and result["instance_generation"] == 1
    assert result["service_id"] == "svc"
    rec.generation = 2
    await f._route_frame("resident", frame)
    assert not (await asyncio.wait_for(sent.get(), 1))["ok"]


async def test_runtime_child_roundtrip(tmp_path, monkeypatch):
    root = tmp_path / "release"
    impl = root / "agents/implementations/same"
    impl.mkdir(parents=True)
    code = """from core.agent.base import BaseAgent
class Sample(BaseAgent):
    async def execute(self, ctx, **kwargs):
        yield {"event": "result", "data": await self.run_status("valid")}
"""
    (impl / "agent.py").write_text(code)
    (impl / "spec.md").write_text("role: task")
    _, approvals = config(tmp_path)
    approvals[0]["sha256"] = hashlib.sha256(code.encode()).hexdigest()
    (tmp_path / "trusted_boundaries.json").write_text(json.dumps(approvals))
    runtime = RuntimeConfig(mode="onboard", release_root=root, runtime_dir=tmp_path / "runtime")
    monkeypatch.setattr(settings, "runtime", runtime)
    f = AgentFactory()
    f.set_runtime_call_handler(
        lambda request: request["operation"],
        access=policy(tmp_path, CODES | {("agent", "same"): code}),
        resolve_target=lambda *args: ("svc", "task"),
    )
    try:
        result = await f.start("same", str(impl), instance_id="resident")
        assert result["running"], result
        reply = await f.call_agent("host", "resident", "get", timeout=3)
        assert reply.get("result", {}).get("result") == "run.status", reply
    finally:
        await f.stop("resident", graceful_timeout=1)


def test_nonblocking_file_lock(tmp_path):
    path = tmp_path / "host.lock"
    with FileLock(path), pytest.raises(RuntimeError):
        FileLock(path).acquire()
    with FileLock(path):
        assert path.is_file()


def test_import_without_posix_lock():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import asyncio, sys
sys.platform = "win32"
sys.modules["fcntl"] = None
from core.runtime.supervisor import RuntimeSupervisor
from app.onboard import main
""",
        ],
        check=True,
        timeout=10,
    )


async def test_signal_fallback(monkeypatch, tmp_path):
    loop = asyncio.get_running_loop()
    signals = {}
    original = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def unavailable(*args):
        raise NotImplementedError

    def install(sig, handler):
        previous = signals.get(sig, original[sig])
        signals[sig] = handler
        return previous

    class Host:
        stopped = False

        async def start(self):
            signals[signal.SIGINT](signal.SIGINT, None)

        async def stop(self):
            self.stopped = True

    host = Host()
    monkeypatch.setattr(loop, "add_signal_handler", unavailable)
    monkeypatch.setattr(signal, "signal", install)
    monkeypatch.setattr("core.user_paths.onboard_artifacts_dir", lambda: tmp_path)
    await asyncio.wait_for(onboard._headless(host), 1)
    assert signals == original and host.stopped


def test_separate_default_databases(tmp_path, monkeypatch):
    monkeypatch.setattr("core.run.store.is_onboard_mode", lambda: True)
    monkeypatch.setattr("core.run.store.onboard_runtime_dir", lambda: tmp_path)
    db = RunStore()
    audit = RunAuditStore()
    try:
        assert db.path == tmp_path / "run.db"
        assert audit.path == tmp_path / "run_audit.db"
        assert {
            row[0] for row in db.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        } == {"runs", "trigger_dedup", "operations", "artifacts"}
        assert [r[1] for r in audit.db.execute("PRAGMA table_info(events)")] == [
            "id",
            "at_ms",
            "event_type",
            "run_id",
            "actor",
            "source",
            "details",
        ]
    finally:
        db.close()
        audit.close()


def test_crash_between_intent_and_confirmation(store):
    m = RunManager(store)
    rid = running(m)

    def crash(_):
        raise SystemExit

    with pytest.raises(SystemExit):
        m.dispatch(rid, "op", "count", "a", {}, crash)
    replacement = RunManager(store)
    replacement.startup()
    assert store.operation("op").status == "unknown"
    assert store.operation("op").dispatch_state == "unknown"
    assert store.get(rid).phase == "INTERRUPTED"


def test_deployment_file_validation(tmp_path):
    path = tmp_path / "deployment.json"
    path.write_text('{"services": [], "services": []}')
    with pytest.raises(ValueError, match="duplicate"):
        load_deployment(tmp_path)
    raw, entries = config(tmp_path)
    raw["api_permissions"] = {"services": {"svc": ["api-read"]}}
    raw["services"][0]["allowed_http"] = True
    path.write_text(json.dumps(raw))
    entries[0]["approved_permissions"].extend(["http", "api:api-read"])
    (tmp_path / "trusted_boundaries.json").write_text(json.dumps(entries))
    acl = policy(tmp_path)
    assert acl.authorize_service_http(ACTOR).allowed
    assert acl.authorize_service_api(ACTOR, "api-read").allowed
    assert not acl.authorize_service_api(ACTOR, "api-write").allowed
    assert not acl.authorize_service_http(replace(ACTOR, service_id=None)).allowed
    acl.deployment.api_permissions.services["svc"] = ("api-write",)
    assert not acl.authorize_service_api(ACTOR, "api-write").allowed


def test_cross_process_lock(tmp_path):
    path = tmp_path / "host.lock"
    check = """from core.runtime.file_lock import FileLock
import sys
try:
    with FileLock(sys.argv[1]):
        print('open')
except RuntimeError:
    print('locked')
"""

    def probe():
        return subprocess.check_output(
            [sys.executable, "-c", check, str(path)], text=True, timeout=10
        ).strip()

    with FileLock(path):
        assert probe() == "locked"
    assert probe() == "open"
