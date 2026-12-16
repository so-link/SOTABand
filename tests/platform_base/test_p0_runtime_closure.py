"""A06 本地 02→03→04→05。T03–T05 仅验本地契约，云端移交待接入后复验。"""

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

if sys.platform != "linux":
    pytest.skip("platform_base requires Linux onboard runtime", allow_module_level=True)

from app.onboard import create_ops_app
from config.settings import RuntimeConfig, settings
from core.agent.factory import AgentFactory
from core.mission.models import OutboxRecord
from core.runtime.host import DefaultOnboardRuntimeHost
from core.runtime.release import LocalWorkspaceReleaseLoader
from core.user_db import sqlite3
from tests.platform_base.mocks.mock_05_gateway import Mock05Gateway
from tests.platform_base.mocks.release import DOG, ENTRY, JUDGE, MockCoordinator, build_release


async def until(predicate, timeout=12):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.015)


def observation(kind="garbage"):
    return {
        "type": kind,
        "observation_id": uuid4().hex,
        "detections": [{"class": kind, "bbox": [0.42, 0.58, 0.16, 0.12], "confidence": 0.94}],
    }


@pytest.fixture
def board(tmp_path, monkeypatch, request):
    model, timeout = getattr(request, "param", ("HM2", 15000))
    rt = RuntimeConfig(
        mode="onboard",
        release_root=tmp_path / "release",
        runtime_dir=tmp_path / "run",
        ops_token="ops",
    )
    monkeypatch.setattr(settings, "runtime", rt)
    build_release(rt.release_root, model, timeout)
    return Mock05Gateway(rt.runtime_dir / "artifacts").setup(model)


def make_host(board):
    host = DefaultOnboardRuntimeHost(
        settings.runtime, factory=AgentFactory(), coordinator=MockCoordinator(board)
    )
    host.supervisor.backoff = (0.08, 0.16, 0.32)
    return host


@asynccontextmanager
async def running(board):
    host = make_host(board)
    try:
        await host.start()
        assert host.status()["ready"]
        yield host
    finally:
        await host.stop()


async def start(host, obs=None):
    result = await host.trigger(obs or observation())
    assert result["accepted"], result
    assert host.manager.authority.holder_mission_id == result["mission_id"]
    return host.manager.active


async def terminal(host, m, phase="COMPLETED", reason="VERIFIED"):
    await until(lambda: host.manager.active is None and not host.manager.draining)
    state = host.manager.authority
    assert state.holder_mission_id is None and state.authority_epoch > m.authority_epoch
    saved = host.store.get(m.mission_id)
    assert (saved.phase, saved.disposition) == (phase, reason), host.audit.query(
        mission_id=m.mission_id
    )
    facts = [
        r for r in host.manager.outbox.pending() if r.payload_json["mission_id"] == m.mission_id
    ]
    (fact,) = facts
    assert fact.kind == ("result" if phase == "COMPLETED" else "human_review")
    assert fact.payload_json["phase"] == phase and fact.payload_json["disposition"] == reason
    events = host.audit.query(mission_id=m.mission_id, alert_id=m.alert_id)
    assert {"mission_finished", "outbox_enqueued", "mission_created"} <= {
        e["event_type"] for e in events
    }
    return fact


async def test_t01_unattended_ready_handshake(board):
    board.configure(hold_ready=True)
    host = make_host(board)
    app = create_ops_app(host)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(host.start())
        try:
            await until(lambda: board.events("starting") or task.done())
            if task.done():
                await task
            assert (await client.get("/onboard/ready")).status_code == 503
            assert host.manager.authority.status == "SUSPENDED"
            assert (await host.trigger(observation()))["code"] == "NOT_READY"
            board.configure(hold_ready=False)
            await task
            assert (await client.get("/onboard/ready")).status_code == 200
            records = host.factory._instances
            assert set(records) == {DOG, JUDGE, ENTRY}
            assert all(r.ready_event.is_set() and r.state == "ready" for r in records.values())
            result = (
                await client.post(
                    "/onboard/trigger", json=observation(), headers={"X-Onboard-Ops-Token": "ops"}
                )
            ).json()
            assert result["accepted"]
            m = host.store.get(result["mission_id"])
            await terminal(host, m)
            assert [r["tool"] for r in board.events("send")] == [
                "ptz_position_set",
                "photo_capture",
                "thermal_measure_once",
                "photo_capture",
            ]
            assert [r["media_type"] for r in board.events("packet")[0]["files"]] == [
                "visible",
                "ir",
            ]
        finally:
            board.configure(hold_ready=False)
            await asyncio.gather(task, return_exceptions=True)
            await host.stop()


async def test_t02_unique_scheme_and_static_guards(board):
    root = settings.runtime.release_root
    async with running(board) as host:
        m = await start(host)
        assert m.scheme_id == "garbage"
        await terminal(host, m)
    scheme = root / "schemes/fire_cabinet_check.json"
    device = root / "device.json"
    for path, patch, error in [
        (scheme, {"trigger_types": ["garbage"]}, "冲突"),
        (device, {"capabilities": ["visible", "ptz"]}, "ACTION_UNSUPPORTED"),
        (
            scheme,
            {
                "roles": {
                    **json.loads(scheme.read_text())["roles"],
                    "judge": {
                        "agent_id": JUDGE,
                        "allowed_tools": ["photo_capture"],
                        "max_risk_level": "R1",
                    },
                }
            },
            "硬件工具",
        ),
    ]:
        original = path.read_text()
        path.write_text(json.dumps(json.loads(original) | patch))
        with pytest.raises(ValueError, match=error):
            LocalWorkspaceReleaseLoader(root).load()
        path.write_text(original)


async def test_t03_local_duplicate_and_late_offer(board):
    obs = observation()
    async with running(board) as host:
        m = await start(host, obs)
        assert (await host.trigger(obs))["code"] == "DUPLICATE_REQUEST"
        await terminal(host, m)
    sent = board.events("send")
    async with running(board) as host:
        state = host.manager.authority
        with pytest.raises(NotImplementedError, match="local only"):
            await host.manager.provider.on_offer(obs)
        repeat = await host.trigger(obs)
        assert not repeat["accepted"] and repeat["code"] == "DUPLICATE_REQUEST"
        assert repeat["mission_id"] == m.mission_id and repeat["phase"] == "COMPLETED"
        assert host.manager.authority == state and not state.holder_mission_id
        assert len(host.audit.query(event_type="mission_created")) == 1
        assert board.events("send") == sent


async def test_t04_local_unmatched_no_handback_claim(board):
    obs = observation("unregistered")
    async with running(board) as host:
        state = host.manager.authority
        with pytest.raises(NotImplementedError, match="local only"):
            await host.manager.provider.on_already_transferred(obs)
        for _ in range(2):
            assert await host.trigger(obs) == {"accepted": False, "code": "NO_MATCHING_SCHEME"}
        with pytest.raises(NotImplementedError, match="local only"):
            await host.manager.provider.submit_handback(obs)
        assert host.manager.authority == state and not host.manager.active
        assert not host.store.unfinished() and not host.manager.outbox.pending()
        assert not board.events("send") and not host.audit.query(event_type="mission_created")
        denied = host.audit.query(event_type="trigger_rejected")
        assert denied[0]["details"] == {
            "observation_id": obs["observation_id"],
            "code": "NO_MATCHING_SCHEME",
        }


async def test_t05_local_conflicting_trigger(board):
    async with running(board) as host:
        m = await start(host)
        state = host.manager.authority
        with pytest.raises(NotImplementedError, match="local only"):
            await host.manager.provider.query_remote_authority()
        assert (await host.trigger(observation("fire_cabinet_check")))["code"] == "CONTROL_OCCUPIED"
        assert host.manager.authority == state and host.store.unfinished() == [m]
        await terminal(host, m)
        assert len(host.audit.query(event_type="mission_created")) == 1


@pytest.mark.parametrize("signal", ["CONTROL_OCCUPIED", "LOCAL_PRIORITY", "ESTOP"])
async def test_t06_queued_action_fenced_and_safe_stop(board, signal):
    board.configure(queue=True, hold_position=True, fault={"ptz_position_set": signal})
    async with running(board) as host:
        m = await start(host)
        await until(lambda: len(board.events("queued")) == 4 and board.events("send"))
        assert host.manager.active is m and host.coordinator.fifo.locked()
        board.configure(hold_position=False)
        await terminal(host, m, "INTERRUPTED", signal)
        state = host.manager.authority
        assert state.yield_reason == signal
        assert state.status == ("REVOKED" if signal == "ESTOP" else "YIELDED_LOCAL_PRIORITY")
        assert [row["tool"] for row in board.events("send")] == ["ptz_position_set"]
        decisions = host.audit.query(mission_id=m.mission_id, event_type="tool_executed")
        assert any(
            e["details"]["phase"] == "REJECTED"
            and e["details"]["code"] in {"CONTROL_REQUIRED", "ESTOP"}
            and e["details"]["tool"] == "photo_capture"
            for e in decisions
        ), decisions
        # 即使普通动作 FIFO 被占用，SAFE 也不能排入其中。
        async with host.coordinator.fifo:
            board.configure(signal="STOP")
            await until(lambda: board.events("safe"), timeout=3)
        assert board.events("safe") == [{"code": "OK"}]
        assert board.events("send")[-1]["tool"] == "robot_stop"
        assert host.manager.authority == state
        assert {row["step"] for row in board.events("withdrawn")} | {
            e["details"]["step_id"]
            for e in decisions
            if e["details"]["step_id"] != "position"
            and e["details"]["code"] in {"CONTROL_REQUIRED", "ESTOP"}
        } == {"visible", "thermal", "ir"}
        board.configure(signal="RELEASE")
        await until(lambda: host.status()["ready"])
        assert not host.manager.authority.holder_mission_id


def stages(host, mid, aid):
    return [
        e["details"]["stage"]
        for e in reversed(host.audit.query(mission_id=mid, event_type="cancel_ack"))
        if e["details"]["agent_id"] == aid
    ]


async def test_t07_late_success_cannot_resume_actions(board):
    board.configure(fault={"ptz_position_set": "TIMEOUT"}, late_reply=True)
    async with running(board) as host:
        m = await start(host)
        await until(lambda: board.events("query"))
        assert (await host.abort(m.mission_id, m.authority_epoch))["ok"]
        await terminal(host, m, "INTERRUPTED", "OPS_ABORT")
        assert board.events("late_tool") == board.events("query")
        assert board.events("late_rpc") and not board.events("packet")
        assert stages(host, m.mission_id, DOG) == ["accepted", "stopped"]
        assert [r["step_id"] for r in board.events("send")] == ["position"]
        assert not host.factory.bus_status()["pending"]


async def test_t07_cancel_rpc_tool_and_background(board):
    board.configure(hold_cleanup=True, delay={"ptz_position_set": 5})
    async with running(board) as host:
        m = await start(host)
        await until(lambda: board.events("background") and board.events("send"))
        abort = asyncio.create_task(host.abort(m.mission_id, m.authority_epoch))
        try:
            await until(lambda: board.events("cleanup") and stages(host, m.mission_id, DOG))
            assert stages(host, m.mission_id, DOG) == ["accepted"] and not abort.done()
            assert board.events("cleanup")[0]["cancelled"]
            assert not host.status()["ready"] and not host.manager.authority.holder_mission_id
        finally:
            board.configure(hold_cleanup=False)
            assert (await abort)["ok"]
        await terminal(host, m, "INTERRUPTED", "OPS_ABORT")
        for agent in (ENTRY, DOG, JUDGE):
            assert stages(host, m.mission_id, agent) == ["accepted", "stopped"]
        assert board.events("cleaned") and board.events("rpc_cancel")[0]["cancelled"]
        assert not board.events("completed") and not board.events("packet")
        assert not host.factory.bus_status()["pending"]
        assert len(board.events("send")) == 1


@pytest.mark.parametrize("board", [("HM2", 1000)], indirect=True)
@pytest.mark.parametrize("hang", ["entry", "action"])
async def test_t08_watchdog_without_agent_progress(board, hang):
    board.configure(hang=hang)
    async with running(board) as host:
        m = await start(host)
        await until(lambda: board.events("entry" if hang == "entry" else "intent"))
        await terminal(host, m, "TIMED_OUT", "TIMEOUT")
        assert host.manager.authority.yield_reason == "TIMEOUT" and not board.events("send")
        assert stages(host, m.mission_id, ENTRY) == ["accepted", "stopped"]


async def test_t09_restart_after_process_exit(board):
    board.configure(hang="action")
    async with running(board) as host:
        m = await start(host)
        await until(lambda: board.events("intent"))
        for attempt in (1, 2):
            old = host.factory._instances[DOG]
            before = asyncio.get_running_loop().time()
            old.proc.kill()
            await old.proc.wait()
            assert not host.status()["ready"]
            await until(
                lambda attempt=attempt: (
                    len(host.audit.query(event_type="supervisor_restarted")) == attempt
                    and host.status()["ready"]
                )
            )
            assert (
                asyncio.get_running_loop().time() - before >= host.supervisor.backoff[attempt - 1]
            )
            new = host.factory._instances[DOG]
            assert new.generation > old.generation and old.proc.returncode is not None
            if attempt == 1:
                assert host.audit.query(event_type="supervisor_restarted", mission_id=m.mission_id)
            event = host.audit.query(event_type="supervisor_restarted")[0]["details"]
            assert event == {"agent_id": DOG, "generation": new.generation, "attempt": attempt}
            assert host.factory.bus_status()["channels"]["gateway.events"] == [DOG]
        await terminal(host, m, "INTERRUPTED", "PROCESS_EXIT")
        assert not board.events("send")
        board.configure(hang=None)
        next_m = await start(host)
        await terminal(host, next_m)
        assert {e["mission_id"] for e in board.events("send")} == {next_m.mission_id}


@pytest.mark.parametrize("fault", ["TIMEOUT", "DUPLICATE_REQUEST"])
async def test_t10_query_and_outbox_reconnect(board, fault):
    board.configure(fault={"ptz_position_set": fault})
    async with running(board) as host:
        m = await start(host)
        fact = await terminal(host, m)
        sent = board.events("send")
        assert len(sent) == 4 and len({r["step_id"] for r in sent}) == 4
        assert board.events("query") == [{"request_id": sent[0]["request_id"]}]
        assert fact.idempotency_key == f"{m.alert_id}:{m.mission_id}-finish"
        board.configure(online=False)
        box = host.manager.outbox
        assert box.acknowledge(fact.outbox_id, board.deliver(fact)).status == "RETRYING"
        late = box.enqueue(
            OutboxRecord(
                idempotency_key=f"{m.alert_id}:late",
                kind="evidence",
                payload_json={"mission_id": m.mission_id, "alert_id": m.alert_id},
                ttl_ms=0,
            )
        )
        assert box.acknowledge(late.outbox_id, board.deliver(late)).status == "EXPIRED_HUMAN_REVIEW"
        assert not board.sql("SELECT * FROM archive")
    async with running(board) as host:
        box = host.manager.outbox
        (retry,) = box.pending()
        assert retry.outbox_id == fact.outbox_id and retry.attempt_count == 1
        board.configure(online=True)
        assert board.deliver(retry)  # 对端已收但 ACK 丢失
        assert box.acknowledge(retry.outbox_id, board.deliver(retry)).status == "DELIVERED"
        assert not box.pending()
        assert board.sql("SELECT key FROM archive") == [(fact.idempotency_key,)]
        assert len(host.audit.query(mission_id=m.mission_id, event_type="outbox_delivered")) == 1
        assert board.events("send") == sent and not host.manager.authority.holder_mission_id


async def test_t10_unknown_timeout_exits_without_retry(board):
    board.configure(fault={"ptz_position_set": "TIMEOUT"}, unconfirmed=True)
    async with running(board) as host:
        m = await start(host)
        await terminal(host, m, "HUMAN_REVIEW", "ENTRY_FAILED")
        (sent,) = board.events("send")
        assert board.events("query") == [{"request_id": sent["request_id"]}]
        assert board.events("packet")[0]["code"] == "TIMEOUT"


async def test_t11_read_only_disk_then_restart(board, monkeypatch):
    board.configure(hang="action")
    obs = observation()
    async with running(board) as host:
        m = await start(host, obs)
        await until(lambda: board.events("intent"))
        # 紧跟一次真实的定期扫描注入写失败，避免扫描先于 04 信号触发 STORAGE_FAILURE。
        swept = asyncio.Event()
        expire = host.manager.outbox.expire

        def observe_sweep():
            result = expire()
            swept.set()
            return result

        monkeypatch.setattr(host.manager.outbox, "expire", observe_sweep)
        await asyncio.wait_for(swept.wait(), 3)
        host.store.db.execute("PRAGMA query_only=ON")
        with pytest.raises(sqlite3.OperationalError):
            host.store.save(host.manager.authority)
        board.configure(signal="LOCAL_PRIORITY")
        await until(lambda: not host.manager.active and not host.manager.draining)
        assert (
            not host.manager.healthy and host.manager.authority.authority_epoch > m.authority_epoch
        )
        assert not host.manager.authority.holder_mission_id and m.phase == "INTERRUPTED"
        assert m.disposition == "LOCAL_PRIORITY"
        assert stages(host, m.mission_id, DOG) == ["accepted", "stopped"]
        assert host.store.get(m.mission_id).phase == "RUNNING"
        assert not host.audit.query(event_type="outbox_enqueued")
        assert (await host.trigger(observation()))["code"] == "NOT_READY"
    # 上一宿主的终态写入因真实 SQLite 只读错误失败，保留 RUNNING 原始磁盘现场。
    async with running(board) as host:
        await terminal(host, m, "INTERRUPTED_AFTER_RESTART", "HUMAN_REVIEW")
        assert (await host.trigger(obs))["code"] == "DUPLICATE_REQUEST"
        assert not host.store.unfinished() and not board.events("send")
        decision = host.gateways[m.scheme_id].policy.authorize_action_dispatch(
            "photo_capture", {}, m.authority_epoch, mission_id=m.mission_id
        )
        assert not decision.allowed


async def test_t12_shared_residents_and_policy_audit(board):
    board.configure(probe=True)
    async with running(board) as host:
        judge = host.factory._instances[JUDGE]
        mids = []
        for kind in ("garbage", "fire_cabinet_check"):
            m = await start(host, observation(kind))
            await terminal(host, m)
            mids.append(m.mission_id)
            assert host.factory._instances[JUDGE] is judge
            denied = [
                row["details"]
                for row in host.audit.query(mission_id=m.mission_id, event_type="policy_denied")
            ]
            assert {
                "tool_id": "photo_capture",
                "code": "POLICY_FORBIDDEN",
                "caller": "judge",
            } in denied
            assert {
                "api_id": "api-agent-stop",
                "code": "POLICY_FORBIDDEN",
                "caller": JUDGE,
            } in denied
        assert board.events("judge") == [
            {"previous": None, "scheme": kind} for kind in ("garbage", "fire_cabinet_check")
        ]
        assert board.events("reset") == [{"mission_id": mid, "previous": mid} for mid in mids]
        assert board.events("denied") == [{"code": "POLICY_FORBIDDEN"}] * 2
        assert all(row["step_id"] != "forbidden" for row in board.events("send"))


@pytest.mark.parametrize("board", [("K40T", 15000), ("HM3", 15000)], indirect=True)
async def test_t02_runtime_capability_loss_degrades_once(board):
    async with running(board) as host:
        board.configure(capabilities=["ptz", "visible"])
        await until(lambda: "ir" not in host.capabilities)
        m = await start(host)
        await terminal(host, m, reason="DEGRADED")
        assert host.store.get(m.mission_id).review_count == 2
        intents = board.events("intent")
        assert [i["need"]["modalities"] for i in intents] == [["visible", "ir"], ["visible"]]
        assert all(not i.keys() & {"steps", "p", "t", "z", "duration_ms"} for i in intents)
        assert [r["step_id"] for r in board.events("send")] == ["position", "visible"]
        assert any(
            e["details"]["code"] == "ACTION_UNSUPPORTED"
            for e in host.audit.query(mission_id=m.mission_id, event_type="policy_denied")
        )
