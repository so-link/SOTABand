"""Workbench end-to-end control through authenticated HTTP and a real JSONL worker."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.main import app
from config.settings import settings
from core import user_paths
from core.auth import create_user, issue_token
from core.cron import runner, store
from core.runtime.workbench_manager import workbench_runtime
from tests.e2e.helpers.coverage import record_hit
from tests.test_graph_compiler_p1 import PATH, STRING, contract, edge, graph, v1
from tests.test_graph_scheduler_p2 import AGENT, INC, VAL, WIRE, V, tool

URL = "/api/schemes/v2"
RUNS = "/api/runs/"
DATA = {"report": PATH, "text": STRING}


def install(home, kind, rid, spec, code):
    root = home / (kind + "s")
    path = root / "implementations" / rid / (kind + ".py")
    path.parent.mkdir(parents=True)
    path.write_text(code, encoding="utf-8")
    registry = root / "registry.json"
    rows = json.loads(registry.read_text(encoding="utf-8")) if registry.exists() else []
    row = {
        "id": rid,
        "owner": home.name,
        "visibility": "public" if home.name == "100" else "private",
        "contract": spec,
        "governance": {},
    }
    if kind == "agent":
        row.update(role="task")
        path.with_name("spec.md").write_text("---\nrole: task\n---\n", encoding="utf-8")
    else:
        row["governance"]["side_effect"] = "non_idempotent"
    registry.write_text(json.dumps([*rows, row]), encoding="utf-8")


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr("core.auth.USERS_FILE", tmp_path / "users.json")
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    monkeypatch.setattr(settings.runtime, "release_root", tmp_path / "release")
    monkeypatch.setenv("SOTABAND_ROOT_PASSWORD", "")
    monkeypatch.delenv("SOTABAND_RUNTIME_DIR", raising=False)
    user = create_user("tester3", "testPass-12345")
    home = user_paths.user_home(user["id"])
    store._pool.reset()
    install(user_paths.user_home("100"), "agent", "a", VAL, AGENT + "        " + INC + "\n")
    install(home, "tool", "inc", VAL, 'def execute(v): raise ValueError("should be mocked")')
    install(
        home,
        "tool",
        "write",
        contract(fields=V, outputs=DATA),
        """from pathlib import Path
def execute(v):
    Path("report.md").write_text(str(v))
    return {"status":"success","data":{"report":"report.md","text":"中文"*5000}}
""",
    )

    async def track(request):
        record_hit(request.method, request.url)

    async with httpx.AsyncClient(
        event_hooks={"request": [track]},
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Authorization": "Bearer " + issue_token(user)},
    ) as c:
        try:
            yield c, user["id"], home
        finally:
            await workbench_runtime.shutdown()
            store._pool.reset()


async def post(c, path, body):
    r = await c.post(path, json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def result(c, rid, phase="COMPLETED"):
    async with asyncio.timeout(20):
        while True:
            r = (await c.get(RUNS + rid + "/result")).json()
            if r["phase"] not in {"CREATED", "RUNNING", "CANCELLING"}:
                assert r["phase"] == phase, r
                return r
            await asyncio.sleep(0.05)


def mixed():
    return graph(
        "A",
        [
            edge("i", "S", "A", WIRE),
            edge("m", "A", "T", WIRE),
            edge("o", "T", "E", {k: {"source": "edge", "field": k} for k in DATA}),
        ],
        start=V,
        end=DATA,
        extra=[tool(tid="write")],
        enabled=True,
    ).model_dump()


async def test_mixed_graph_and_snapshot(client):
    c, _uid, home = client
    assert not (await c.get(RUNS + "runtime-overview")).json()["host"]["alive"]
    doc = mixed()
    doc["nodes"][0]["position"] = {"x": 42, "y": 52}
    await post(c, "/api/schemes", doc)
    assert len((await c.get("/api/schemes/graph/resources")).json()["resources"]) == 3
    ack = await post(c, URL + "/runs", {"payload": {"v": 2}})
    assert ack["accepted"], ack
    rid = ack["run_id"]
    r = await result(c, rid)
    path = Path(r["result"]["report"])
    assert path.is_relative_to(home) and path.read_text() == "3"
    assert len(r["result"]["text"]) == 10000 and len(r["result_summary"]) <= 2048
    assert (home / "run_audit.db").exists()
    assert (await c.get(RUNS + rid)).json()["artifacts"]
    await post(c, URL + "/disable", {})
    g = (await c.get(RUNS + rid + "/graph")).json()
    assert g["graph"] == doc and g["total"] == 4
    assert g["activations"][1]["inputs"] == {"v": 2}
    assert g["activations"][1]["outputs"] == {"out": {"v": 3}}
    assert g["activations"][2]["outputs"]["truncated"]


async def test_non_utf8_tool_source_is_rejected_before_dispatch(client):
    c, _, home = client
    path = home / "tools/implementations/write/tool.py"
    path.write_bytes(path.read_text(encoding="utf-8").encode("cp936"))
    await post(c, "/api/schemes", mixed())
    ack = await post(c, URL + "/runs", {"payload": {"v": 2}})
    run = await result(c, ack["run_id"], phase="FAILED")
    assert run["termination_reason"] == "TOOL_SOURCE_NOT_UTF8"
    assert "UTF-8" in run["result_summary"]
    assert not list(home.rglob("report.md"))


async def test_debug_only_and_mock_contract(client):
    c, _, _ = client
    doc = graph(
        "",
        [edge("i", "S", "T", WIRE), edge("m", "T", "U", WIRE), edge("o", "U", "E", WIRE)],
        start=V,
        end=V,
        extra=[tool(), tool("U")],
    ).model_dump()
    await post(c, "/api/schemes", doc)
    assert (await c.post(URL + "/runs", json={})).status_code == 422
    old = v1().model_dump()
    old["enabled"] = False
    await post(c, "/api/schemes", old)
    assert (await c.post("/api/schemes/" + old["scheme_id"] + "/runs", json={})).status_code == 422

    def mock(v):
        return {"status": "success", "data": {"v": v}}

    body = {"scheme": doc, "payload": {"v": 0}, "mock_tools": {"inc": [mock(5), mock(8)]}}
    ack = await post(c, URL + "/debug-runs", body)
    assert (await result(c, ack["run_id"]))["result"] == {"v": 8}
    body.pop("scheme")
    body["mock_tools"]["inc"] = mock(True)
    assert (await c.post(URL + "/debug-runs", json=body)).status_code == 422
    body["mock_tools"]["inc"] = mock(4)
    ack = await post(c, URL + "/debug-runs", body)
    assert (await result(c, ack["run_id"]))["result"] == {"v": 4}


async def test_stop_busy_and_cron(client):
    c, uid, home = client
    await post(c, "/api/schemes", mixed())
    options = (await c.get("/api/cron/options")).json()
    assert options["schemes"][0]["fields"] == V
    body = {
        "name": "batch",
        "kind": "scheme",
        "target_id": "v2",
        "params": {"v": 10},
        "cron": "0 0 * * *",
        "timeout": 10000,
    }
    job = (await post(c, "/api/cron/jobs", body))["job"]
    install(
        home,
        "agent",
        "b",
        VAL,
        AGENT
        + '        Path("pid").write_text(str(os.getpid()))\n        await asyncio.sleep(60)\n        '
        + INC
        + "\n",
    )
    slow = graph("B", [edge("i", "S", "B", WIRE), edge("o", "B", "E", WIRE)], start=V, end=V)
    ack = await post(c, URL + "/debug-runs", {"scheme": slow.model_dump(), "payload": {"v": 1}})
    rid = ack["run_id"]
    async with asyncio.timeout(10):
        while not (files := list((home / "runs" / rid).rglob("pid"))):
            await asyncio.sleep(0.05)
    pid = files[0].read_text()
    overview = (await c.get(RUNS + "runtime-overview")).json()
    assert overview["can_stop"] and overview["active_runs"][0]["run_id"] == rid
    other = {"Authorization": "Bearer " + issue_token(create_user("other3", "testPass-12345"))}
    assert not (await c.post(RUNS + rid + "/stop", headers=other)).json()["accepted"]
    assert (await c.get(RUNS + rid + "/graph", headers=other)).status_code == 404
    assert (await c.post(URL + "/runs", json={}, headers=other)).json()["code"] == "RUN_BUSY"
    skip = await runner.fire(job, uid=uid)
    assert skip["status"] == "skipped" and "RUN_BUSY" in skip["message"]
    assert (await post(c, RUNS + rid + "/stop", {}))["accepted"]
    await result(c, rid, "CANCELLED")
    assert not Path("/proc", pid).exists()
    path = "/api/cron/jobs/" + job["id"]
    assert (await post(c, path + "/trigger", {}))["status"] == "started"
    async with asyncio.timeout(15):
        while True:
            history = (await c.get(path + "/runs")).json()["runs"]
            if len(history) == 2 and history[0]["status"] != "running":
                assert history[0]["status"] == "success", history[0]["error"]
                break
            await asyncio.sleep(0.05)
    rows = (await c.get("/api/cron/jobs/" + job["id"] + "/runs")).json()["runs"]
    out = json.loads(rows[0]["output_json"])
    assert out["result"] == (await result(c, out["graph_run_id"]))["result"]
    assert rows[1]["status"] == "skipped"


async def test_editor_preview_and_agent_internal_tool(client):
    c, _, home = client
    spec = contract(fields=V, outputs=V, required_tools=["inc"])
    preview = "/api/schemes/graph/contract"
    md = "---\nrole: task\ncontract: " + json.dumps(spec) + "\n---\n"
    assert (await post(c, preview, {"kind": "agent", "spec_md": md}))["contract"] == spec
    assert (
        await c.post(preview, json={"kind": "agent", "spec_md": md.replace("task", "interactive")})
    ).status_code == 422
    install(
        home,
        "agent",
        "x",
        spec,
        AGENT
        + """        answer = await self.call_tool("inc",params)
        yield self.emit_output("out",answer["data"])
""",
    )
    doc = graph(
        "X", [edge("i", "S", "X", WIRE), edge("o", "X", "E", WIRE)], start=V, end=V, enabled=True
    )
    await post(c, "/api/schemes", doc.model_dump())
    payload = {"v": 2}
    mocks = {"inc": {"status": "success", "data": {"v": 42}}}
    assert (
        await c.post(URL + "/runs", json={"payload": payload, "mock_tools": mocks})
    ).status_code == 422
    ack = await post(c, URL + "/debug-runs", {"payload": payload, "mock_tools": mocks})
    assert (await result(c, ack["run_id"]))["result"] == {"v": 42}
    # Same private implementation, this time dispatched with a real one-shot permit.
    (home / "tools/implementations/inc/tool.py").write_text(
        'def execute(v): return {"status":"success","data":{"v":v+1}}'
    )
    ack = await post(c, URL + "/runs", {"payload": payload})
    assert (await result(c, ack["run_id"]))["result"] == {"v": 3}


async def test_cron_uses_scheme_timeout_and_rejects_disabled(client):
    c, uid, _ = client
    doc = mixed()
    doc["execution_limits"]["timeout_ms"] = 8000000
    await post(c, "/api/schemes", doc)
    body = {
        "name": "default",
        "kind": "scheme",
        "target_id": "v2",
        "params": {"v": 1},
        "cron": "1 2 * * *",
    }
    job = (await post(c, "/api/cron/jobs", body))["job"]
    assert (await runner.fire(job, uid=uid))["status"] == "success"
    run = (await c.get("/api/runs")).json()["runs"][0]
    assert abs(run["deadline_ms"] - run["created_ms"] - 8000000) < 100
    await post(c, URL + "/disable", {})
    assert (await c.post("/api/cron/jobs", json=body)).status_code == 422
    assert (
        await c.post(
            "/api/cron/jobs", json={**body, "kind": "tool", "target_id": "inc", "timeout": 9000}
        )
    ).status_code == 422


async def test_private_override_switch_user_and_shutdown(client):
    c, _, home = client
    install(home, "agent", "a", VAL, AGENT + '        yield self.emit_output("out", {"v":100})\n')
    doc = graph("A", [edge("i", "S", "A", WIRE), edge("o", "A", "E", WIRE)], start=V, end=V)
    debug = {"scheme": doc.model_dump(), "payload": {"v": 1}}
    first = await post(c, URL + "/debug-runs", debug)
    assert (await result(c, first["run_id"]))["result"] == {"v": 100}
    proc = workbench_runtime.process
    user = create_user("next3", "testPass-12345")
    c.headers["Authorization"] = "Bearer " + issue_token(user)
    second = await post(c, URL + "/debug-runs", debug)
    assert (await result(c, second["run_id"]))["result"] == {"v": 2}
    assert workbench_runtime.process is proc
    assert (await c.get(RUNS + first["run_id"] + "/result")).status_code == 404
    other = user_paths.user_home(user["id"])
    install(
        other, "agent", "a", VAL, AGENT + "        await asyncio.sleep(60)\n        " + INC + "\n"
    )
    third = await post(c, URL + "/debug-runs", debug)
    await workbench_runtime.shutdown()
    assert proc.returncode == 0
    await result(c, third["run_id"], "CANCELLED")
