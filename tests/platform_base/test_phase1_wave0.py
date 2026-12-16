"""Wave 0 契约验证。仅运行临时 Agent，无外部设备或服务。"""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

if sys.platform != "linux":
    pytest.skip("platform_base requires Linux onboard runtime", allow_module_level=True)

from config.settings import RuntimeConfig, settings
from core import user_context, user_db, user_files, user_paths, user_prefs
from core.agent.base import AgentContext, AgentRole, AgentSpec
from core.agent.factory import AgentFactory, agent_factory
from core.api import get_api
from core.resource.paths import resource_roots

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def board(tmp_path, monkeypatch):
    runtime = RuntimeConfig(
        mode="onboard",
        release_root=tmp_path / "release",
        runtime_dir=tmp_path / "runtime",
        device_uid="unit-7",
        ops_token="local-test",
        allow_agent_http=False,
    )
    monkeypatch.setattr(settings, "runtime", runtime)
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path / "users")
    monkeypatch.setenv("SOTABAND_USER_ID", "0")
    yield runtime
    user_files._pool.reset()
    user_prefs._pool.reset()


def test_config_boundaries(tmp_path):
    env = {
        **os.environ,
        "SOTABAND_MODE": "onboard",
        "SOTABAND_DEVICE_ID": "explicit",
        "SOTABAND_ALLOW_AUTO_REBUILD": "true",
        "SOTABAND_ALLOW_ONLINE_PIP": "true",
    }
    cfg = tmp_path / "board.env"
    cfg.write_text("SOTABAND_DEVICE_ID=file\nSOTABAND_DEVICE_UID=b7\n")
    (tmp_path / ".env").write_text("SB_TEST_DEVELOPMENT_ONLY=yes\n")
    env["SOTABAND_ONBOARD_CONFIG"] = str(cfg)
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys
from pathlib import Path
import config.settings as cfg
cfg._ROOT = Path(sys.argv[1])
r = cfg.refresh_settings().runtime
assert r.mode == 'onboard' and r.device_id == 'explicit' and r.device_uid == 'b7'
assert not r.allow_auto_rebuild and not r.allow_online_pip
assert 'SB_TEST_DEVELOPMENT_ONLY' not in os.environ
os.environ['SOTABAND_MODE'] = 'workbench'
assert cfg.refresh_settings().runtime.mode == 'workbench'
assert os.environ['SB_TEST_DEVELOPMENT_ONLY'] == 'yes'
os.environ['SOTABAND_MODE'] = 'onboard'
del os.environ['SOTABAND_ONBOARD_CONFIG']
assert cfg.refresh_settings().runtime.device_uid == 'device'
assert 'SB_TEST_DEVELOPMENT_ONLY' not in os.environ
""",
            str(tmp_path),
        ],
        env=env,
        check=True,
        timeout=10,
    )
    with pytest.raises(ValueError):
        RuntimeConfig(mode="onboard", device_uid="0")


def test_paths_and_device_storage(board, monkeypatch):
    from core.auth import session

    monkeypatch.setattr(session, "current_identity", lambda: "1001")
    token = user_paths.set_exec_uid("1002")
    try:
        assert user_context.get_current_user_id() == user_paths.current_uid() == "unit-7"
        assert user_db.uids() == ["unit-7"]
        assert resource_roots() == [board.release_root]
        assert user_paths.onboard_mission_db() == board.runtime_dir / "mission.db"
        assert user_paths.onboard_audit_db() == board.runtime_dir / "audit.db"
        home = user_paths.onboard_artifacts_dir()
        assert user_paths.user_home("0") == home
        home.mkdir(parents=True)
        file = home / "test.txt"
        file.write_text("device")
        assert user_files.resolve(user_files.register(file)["file_id"]) == file
        user_prefs.set_many({"theme": "dark"})
        assert user_prefs.get_all() == {"theme": "dark"}
        assert (board.runtime_dir / "platform.db").is_file()
        assert not user_paths.USER_HOME_ROOT.exists()
        assert not board.release_root.exists()
    finally:
        user_paths.reset_exec_uid(token)


def test_entrypoints(board):
    env = {**os.environ, "SOTABAND_MODE": "onboard", "SOTABAND_RUNTIME_DIR": str(board.runtime_dir)}
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from app.onboard import create_ops_app
from fastapi.testclient import TestClient
with TestClient(create_ops_app()) as client:
    assert client.get('/onboard/health').json()['alive']
for key in sys.modules:
    assert not key.startswith(('core.auth', 'core.chat_control', 'core.task', 'core.cron',
                               'core.workflow', 'core.timeseries', 'app.api.routes'))
    assert 'interactive_agent' not in key
""",
        ],
        env=env,
        check=True,
        timeout=10,
    )
    bad = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert bad.returncode and "python -m app.onboard" in bad.stderr
    env.pop("SOTABAND_MODE")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "app.onboard",
            "--no-ops-http",
            "--runtime-dir",
            str(board.runtime_dir / "cli"),
        ],
        env=env,
    )
    try:
        for _ in range(200):
            if (board.runtime_dir / "cli/artifacts").is_dir():
                break
            time.sleep(0.02)
        else:
            pytest.fail("headless startup timed out")
        proc.terminate()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_ops(board):
    from app.onboard import create_ops_app

    url = "/onboard/missions/m1/abort?authority_epoch=2"
    headers = {"X-Onboard-Ops-Token": board.ops_token}
    with TestClient(create_ops_app()) as client:
        assert client.get("/onboard/ready").status_code == 503
        assert client.get("/onboard/status").json()["ready"] is False
        assert client.get("/docs").status_code == 404
        assert client.post(url).status_code == 403
        assert client.post(url, headers={"X-Onboard-Ops-Token": "wrong"}).status_code == 403
        assert client.post(url, headers=headers).status_code == 503
        board.ops_token = ""
        assert client.post(url, headers=headers).status_code == 403

    class Host:
        async def start(self):
            self.ready = True

        async def stop(self):
            self.ready = False

        def status(self):
            return {"ready": self.ready}

        async def abort(self, mid, epoch):
            return {"mission_id": mid, "authority_epoch": epoch}

    board.ops_token = headers["X-Onboard-Ops-Token"]
    host = Host()
    with TestClient(create_ops_app(host)) as client:
        assert client.get("/onboard/ready").status_code == 200
        assert client.post(url, headers=headers).json() == {
            "mission_id": "m1",
            "authority_epoch": 2,
        }
    assert not host.ready


async def test_api_policy(board, caplog, monkeypatch, request):
    from core.api import policy
    from core.api.implementations.api_data import ApiDataList

    policy.check_system_api_allowed("api-data-list", "onboard", None)
    with pytest.raises(PermissionError):
        await ApiDataList.call()
    policy.bind_host(True)
    request.addfinalizer(lambda: policy.bind_host(False))
    assert "datasets" in await ApiDataList.call()
    allowed = {"api-tool-list", "api-data-list", "api-data-get", "api-model-get"}
    for spec in json.loads((ROOT / "core/api/registry.json").read_text()):
        api = get_api(spec["id"])
        if api.api_id in allowed:
            assert isinstance(await api.acall(), dict)
            assert isinstance(api.call(), dict)
        else:
            with pytest.raises(PermissionError):
                api.call()
            with pytest.raises(PermissionError):
                await api.acall()
            assert api.api_id in caplog.text
    monkeypatch.setenv("SOTABAND_AGENT_ID", "worker")
    with pytest.raises(PermissionError):
        get_api("api-data-list").call()
    assert "tools" in get_api("api-tool-list").call()
    api = get_api("api-tool-list")
    api.spec["impl_class"] = "ApiToolRegister"
    with pytest.raises(PermissionError):
        api.call()


def test_legacy_spec_and_deleted_packages():
    spec = AgentSpec("x", "x", role=AgentRole("observer"))
    assert spec.role == AgentRole.WEB_SERVICE
    assert (spec.lifecycle, spec.access_mode, spec.decision_mode, spec.state_isolation) == (
        "on_demand",
        "bus",
        "rule",
        "per_mission",
    )
    assert AgentContext("x", "s").remaining_budget_ms() is None
    for name in ("engine", "scheduler"):
        assert not (ROOT / "core" / name).exists()
    assert (ROOT / "core/cron/scheduler.py").is_file()


AGENT = """
import asyncio
import json
import sys
import os
from pathlib import Path
from core.agent.base import BaseAgent
from core.api import get_api

class TestAgent(BaseAgent):
    async def on_start(self):
        self.log = []
        self.initial = None
        self._bus.add_handler('news', self.notice)
        await self._bus.subscribe(['news'])
        if self.agent_id == 'origin':
            self._bus.agent_id = 'forged'
            self.initial = await self._bus.call_agent('sink', 'info', timeout=2)
        if self.agent_id == 'noisy':
            sys.stderr.write('a' * 200000)
        if self.agent_id == 'hang':
            await asyncio.sleep(100)

    async def wait(self, ctx, name):
        self.log.append(name + ':started')
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(.15)
            self.log.append(name + ':stopped:' + str(ctx.cancel_event.is_set()))

    async def notice(self, msg):
        ctx = self.current_context
        self.log.append('from:' + ctx.caller_agent_id)
        if msg.get('wait'):
            await self.wait(ctx, 'notice')

    async def on_mission_reset(self, mid):
        if mid == 'broken':
            raise RuntimeError('bad reset')
        self.log = ['reset:' + mid]

    async def execute(self, ctx, **kwargs):
        method = kwargs.get('bus_method', 'stream')
        if method in ('stream', 'wait'):
            self.spawn_task(self.wait(ctx, 'bg-' + method))
            await self.wait(ctx, method)
        if method == 'publish':
            await self._bus.publish('news', {'wait': True})
        if method == 'tool':
            yield {'event':'result','data':await self._bus.tool_gateway_call('read', {})}
            return
        if method == 'forward':
            yield {'event':'result','data':await self._bus.call_agent('sink', 'wait')}
            return
        if method == 'nested':
            yield {'event':'result','data':await self._bus.call_agent('sink', 'info')}
            return
        if method == 'burst':
            for i in range(700):
                print(json.dumps({'event':'log','data':{'i':i}}), flush=True)
        try:
            get_api('api-agent-stop').call(agent_id='sink')
        except PermissionError:
            blocked = True
        else:
            blocked = False
        yield {'event':'result','data':dict(
            initial=self.initial, log=self.log, uid=ctx.user_id, session=ctx.session_id,
            mission=ctx.mission, remaining=ctx.remaining_budget_ms(), denied=blocked,
            token=os.getenv('SOTABAND_OPS_TOKEN'), config=os.getenv('SOTABAND_ONBOARD_CONFIG'))}
        yield {'event':'done','data':{}}
"""


@pytest.fixture
async def factory(board):
    for aid in ("origin", "sink", "noisy", "hang", "web"):
        impl = board.release_root / "agents/implementations" / aid
        impl.mkdir(parents=True)
        (impl / "agent.py").write_text(AGENT)
        if aid == "web":
            (impl / "spec.md").write_text("role: web-service\n")
    f = AgentFactory()
    try:
        yield f
    finally:
        await asyncio.gather(*(f.stop(aid, 1) for aid in list(f._instances)))


async def start(f, agent="sink", **kwargs):
    result = await f.start(agent, **kwargs)
    assert result["status"] == "started", result
    return f._instances[result["instance_id"]]


async def info(f, agent="sink"):
    reply = await f.call_agent("host", agent, "info", timeout=3)
    assert reply["ok"], reply
    return reply["result"]


async def wait_log(f, *entries):
    async with asyncio.timeout(5):
        while not set(entries).issubset((await info(f))["log"]):
            await asyncio.sleep(0.01)


async def test_handshake_and_identity(factory, board):
    f = factory
    await start(f)
    await start(f, "origin", instance_id="worker", role_id="assigned")
    assert f.bus_status()["channels"]["news"] == ["sink", "worker"]
    report = await info(f, "worker")
    assert report["denied"] and not report["token"] and not report["config"]
    initial = report["initial"]["result"]
    assert initial["session"] == "rpc:origin"
    assert initial["uid"] == board.device_uid
    assert initial["mission"]["caller_instance_id"] == "worker"
    assert initial["mission"]["role_id"] == "assigned"
    await f.call_agent("host", "worker", "publish", mission={"mission_id": "n"})
    await wait_log(f, "from:origin", "notice:started")
    assert (await f.cancel_scope("sink", mission_id="n"))["matched"] == 1
    await wait_log(f, "notice:stopped:True")


async def test_interceptors_and_mission(factory):
    f = factory
    await start(f)
    await start(f, "origin")
    deadline = int(time.time() * 1000) + 10000
    mission = {"mission_id": "m", "req_id": "root", "deadline_ms": deadline, "authority_epoch": 99}

    async def intercept(frame):
        if frame["from"] == "origin":
            assert "authority_epoch" not in frame["mission"]
            frame["mission"]["authority_epoch"] = 7

    f.set_rpc_interceptor(intercept)
    reply = await f.call_agent("host", "origin", "nested", mission=mission)
    child = reply["result"]["result"]
    assert 0 < child["remaining"] <= 10000
    assert child["mission"]["authority_epoch"] == 7
    assert child["mission"]["parent_call_id"] == "root"
    f.set_rpc_interceptor(lambda frame: False)
    assert not (await f.call_agent("host", "sink", "info"))["ok"]
    f.set_rpc_interceptor(None)
    f.set_publish_interceptor(lambda frame: False)
    assert not (await f.bus_publish("news"))["delivered"]
    assert not (await f.call_agent("host", "origin", "tool"))["result"]["ok"]
    f.set_tool_gateway_handler(lambda frame: frame["from"])
    assert (await f.call_agent("host", "origin", "tool"))["result"]["result"] == "origin"


async def test_cancel_all_paths_and_reset(factory):
    f = factory
    await start(f)

    async def stream():
        return [e async for e in f.execute_stream("sink", context={"mission": {"mission_id": "m"}})]

    streaming = asyncio.create_task(stream())
    call = asyncio.create_task(f.call_agent("host", "sink", "wait", mission={"mission_id": "m"}))
    other = asyncio.create_task(f.call_agent("host", "sink", "wait", mission={"req_id": "other"}))
    await f.bus_publish("news", {"wait": True}, mission={"mission_id": "m"})
    await wait_log(
        f,
        "stream:started",
        "wait:started",
        "notice:started",
        "bg-wait:started",
        "bg-stream:started",
    )
    stages = []
    result = await f.cancel_scope(
        "sink", mission_id="m", on_ack=lambda ack: stages.append((ack["stage"], time.monotonic()))
    )
    assert [stage for stage, _ in stages] == ["accepted", "stopped"]
    assert stages[1][1] - stages[0][1] >= 0.1
    assert result["matched"] == 5
    assert not (await asyncio.wait_for(call, 2))["ok"]
    assert (await asyncio.wait_for(streaming, 2))[-1]["data"]["cancelled"]
    assert not other.done()
    assert (await f.cancel_scope("sink", req_id="other"))["matched"] == 2
    assert not (await other)["ok"]
    assert (await f.mission_reset("sink", "m"))["ok"]
    assert (await info(f))["log"] == ["reset:m"]
    assert not (await f.mission_reset("sink", "broken"))["ok"]
    assert (await info(f))["log"] == []


async def test_slow_consumer_and_bounded_queue(factory, monkeypatch):
    f = factory
    target = await start(f)
    noisy = await start(f, "noisy")
    assert (await f.call_agent("host", "noisy", "burst"))["ok"]
    assert noisy.output_queue.qsize() == 512 and noisy.dropped == 188
    assert noisy.stderr_tail
    blocked = asyncio.Event()
    original = f._deliver

    async def slow(aid, frame):
        if aid == "sink" and frame.get("type") == "bus_message":
            await blocked.wait()
        return await original(aid, frame)

    monkeypatch.setattr(f, "_deliver", slow)
    for _ in range(100):
        await f.bus_publish("news")
        await asyncio.sleep(0)
    assert target.deliveries.full() and target.dropped
    await asyncio.wait_for(f.cancel_scope("sink"), 1)
    assert (await f.cancel_scope("noisy", timeout=1))["stage"] == "stopped"
    blocked.set()


async def test_cancel_nested_rpc_and_tool_gateway(factory):
    f = factory
    await start(f)
    await start(f, "origin")
    mission = {"mission_id": "nested"}
    forwarded = asyncio.create_task(f.call_agent("host", "origin", "forward", mission=mission))
    await wait_log(f, "wait:started", "bg-wait:started")
    ack = await f.cancel_scope("origin", mission_id="nested")
    assert ack["stage"] == "stopped"
    assert not (await forwarded)["ok"]
    assert "bg-wait:stopped:True" in (await info(f))["log"]

    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def slow_tool(frame):
        entered.set()
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0.2)
            cleaned.set()

    f.set_tool_gateway_handler(slow_tool)
    rpc = asyncio.create_task(f.call_agent("host", "origin", "tool", mission=mission))
    await asyncio.wait_for(entered.wait(), 3)
    acks = []
    await f.cancel_scope(
        "origin",
        mission_id="nested",
        on_ack=lambda msg: acks.append((msg["stage"], cleaned.is_set())),
    )
    assert acks == [("accepted", False), ("stopped", True)]
    assert not (await rpc)["ok"]


async def test_old_generation_cannot_touch_replacement(factory):
    f = factory
    first = await start(f)
    pending = asyncio.create_task(f.call_agent("host", "sink", "wait"))
    await wait_log(f, "wait:started")
    first.proc.kill()
    await first.proc.wait()
    assert not (await asyncio.wait_for(pending, 2))["ok"]
    second = await start(f)
    assert second.generation > first.generation and first.exec_lock is not second.exec_lock
    assert first.output_queue is not second.output_queue
    current = asyncio.create_task(f.call_agent("host", "sink", "wait"))
    await wait_log(f, "wait:started")
    # 真实进程已退出。在旧 reader 上重放迟到的订阅/应答/EOF。
    stdout = asyncio.StreamReader()
    first.proc.stdout = stdout
    for frame in [
        {"type": "bus_unsubscribe", "channels": ["news"]},
        {"type": "agent_reply", "req": next(iter(f._bus_pending)), "ok": True},
        {"event": "done"},
    ]:
        if "type" in frame:
            frame.update(v=1, dir="o")
        stdout.feed_data((json.dumps(frame) + "\n").encode())
    stdout.feed_eof()
    await f._route_reader(first)
    f._cleanup_agent_routes(first)
    assert f.bus_status() == {"channels": {"news": ["sink"]}, "pending": 1}
    assert not current.done() and second.output_queue.empty()
    await f.cancel_scope("sink")
    assert not (await current)["ok"]


async def test_start_boundaries_and_timeout(factory, board, monkeypatch):
    f = factory
    monkeypatch.setattr(f, "_auto_fix_code", lambda *_: pytest.fail("auto fix"))
    monkeypatch.setattr(f, "_try_rebuild", lambda *_: pytest.fail("rebuild"))
    assert (await f.start("missing"))["status"] == "failed"
    assert "agent_ready" in (await f.start("hang", ready_timeout=0.2))["error"]
    assert "allowed_http" in (await f.start("web"))["error"]
    board.allow_agent_http = True
    assert "allowed_http" in (await f.start("web"))["error"]
    await start(f, "web", allowed_http=True)
    assert f.get_service("web")["port"] > 0
    starts = await asyncio.gather(f.start("sink"), f.start("sink"))
    assert [r["status"] for r in starts] == ["started", "already_running"]


async def test_workbench_global_factory(tmp_path, monkeypatch):
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    impl = tmp_path / "compat"
    impl.mkdir()
    (impl / "agent.py").write_text(AGENT)
    api = get_api("api-agent-start")
    try:
        started = await api.acall(agent_id="compat", impl_path=str(impl))
        assert started["status"] == "started", started
        assert agent_factory.status("compat")["pid"]
        assert (await api.acall(agent_id="compat"))["status"] == "already_running"
    finally:
        result = await get_api("api-agent-stop").acall(agent_id="compat")
    assert result["status"] == "stopped"
    assert (await get_api("api-agent-stop").acall(agent_id="compat"))["status"] == "not_running"


def test_sync_factory_lifetime(tmp_path):
    (tmp_path / "agent.py").write_text(AGENT)
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from core.api import get_api
from core.agent.factory import agent_factory
result = get_api('api-agent-start').call(agent_id='compat', impl_path=sys.argv[1])
assert result['status'] == 'started', result
assert agent_factory.is_running('compat')
assert get_api('api-agent-stop').call(agent_id='compat')['status'] == 'stopped'
assert not agent_factory.is_running('compat')
""",
            str(tmp_path),
        ],
        env={**os.environ, "SOTABAND_HOME": str(tmp_path)},
        check=True,
        timeout=10,
    )


async def test_cancel_fences_queued_work(factory):
    f = factory
    await start(f)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed(frame):
        entered.set()
        await release.wait()

    f.set_rpc_interceptor(delayed)
    mission = {"mission_id": "aborted"}
    pending = asyncio.create_task(f.call_agent("host", "sink", "wait", timeout=2, mission=mission))
    await asyncio.wait_for(entered.wait(), 2)
    assert (await f.cancel_scope("sink", mission_id="aborted"))["stage"] == "stopped"
    release.set()
    assert (await pending)["error"] == "cancelled"
    assert not (await info(f))["log"]

    async def streaming():
        return [e async for e in f.execute_stream("sink", context={"mission": mission})]

    active = asyncio.create_task(streaming())
    await wait_log(f, "stream:started")
    queued = asyncio.create_task(streaming())
    await asyncio.sleep(0)
    await f.cancel_scope("sink", mission_id="aborted")
    first, second = await asyncio.wait_for(asyncio.gather(active, queued), 2)
    assert first[-1]["data"]["cancelled"] and second[-1]["data"]["cancelled"]
    assert (await info(f))["log"].count("stream:started") == 1
