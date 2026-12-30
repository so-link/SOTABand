"""Disposable releases and migration archives; no simulated Agent or Tool IPC."""

import asyncio
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from app.onboard import create_ops_app
from config.settings import settings
from core import user_paths
from core.auth.session import AuthUser, reset_current_user, set_current_user
from core.migration import agent_bundle, tool_bundle
from core.resource.governance import frontmatter
from core.runtime.deployment import ToolACL
from core.runtime.release import LocalWorkspaceReleaseLoader
from core.scheme.deployment_check import WorkbenchValidator
from core.scheme.store import SchemeStore
from tests import test_workbench_p3
from tests.platform_base.mocks.release import Workspace
from tests.platform_base.test_p0_runtime_closure import complete, running, until
from tests.test_graph_compiler_p1 import INT, PATH, STRING, contract, edge, graph, join
from tests.test_graph_scheduler_p2 import AGENT, INC, PORT_CODE, PORTS, VAL, WIRE, V, tool

workbench_client = test_workbench_p3.client

TOKEN = {"X-Onboard-Ops-Token": "ops-test"}
ART = {"report": PATH, "text": STRING}
PAYLOAD = {"event_type": "graph", "event_id": "first", "payload": {"v": 3}}


@pytest.fixture
def w(tmp_path, monkeypatch):
    ws = Workspace(tmp_path, monkeypatch)
    ws.runtime.ops_token = TOKEN["X-Onboard-Ops-Token"]
    return ws


def node(nid, agent):
    return {"kind": "agent", "agent_id": agent, "node_id": nid, "alias": "岗位" + nid}


def put(w, kind, rid, code, spec, **meta):
    w.add(kind, rid, code, **meta)
    w.rows[kind][rid]["contract"] = spec


def scheme(w, doc):
    SchemeStore(w.root / "schemes").save(
        doc.model_copy(update={"enabled": True, "trigger_types": ["graph"]})
    )
    w.save()


def parallel(w):
    put(
        w,
        "agent",
        "worker",
        AGENT
        + """        reply=await self.call_tool("inner", params, entry_port="alt")
        yield self.emit_output("out",{"v":reply["port_outputs"]["out"]["v"], "pid":os.getpid()})
""",
        contract(fields=V, outputs={**V, "pid": INT}, required_tools=["inner"]),
    )
    put(
        w,
        "tool",
        "inner",
        PORT_CODE,
        PORTS,
        side_effect="non_idempotent",
        allowed_callers=["worker"],
    )
    w.rows["agent"]["worker"]["role"] = "web-service"
    w.rows["agent"]["worker"]["governance"]["access_mode"] = "http"
    inputs = {"l": INT, "r": INT, "p": INT, "q": INT}
    w.service(
        AGENT
        + """        assert params["p"]!=params["q"]
        self.seen=getattr(self,"seen",0)+1
        assert self.seen==1
        yield self.emit_output("out",{"v":params["l"]+params["r"]})

    async def on_run_reset(self,run_id):
        self.seen=0
"""
    )
    w.rows["agent"]["listener"]["contract"] = contract(fields=inputs, outputs=V)
    put(
        w,
        "tool",
        "writer",
        """from pathlib import Path
def execute(v):
    Path("report.md").write_text(str(v))
    return {"status":"success","data":{"report":"report.md","text":"ok"*4000}}
""",
        contract(fields=V, outputs=ART),
        side_effect="non_idempotent",
    )
    w.config["tool_acl"] = []
    for tid in ("inner", "writer"):
        w.config["tool_acl"].append({"tool_id": tid, "allowed_schemes": ["v2"]})
        w.approve("tool", tid, "restricted")
    doc = graph(
        "",
        [
            edge("l", "S", "L", WIRE),
            edge("r", "S", "R", WIRE),
            edge("p", "L", "D", {"l": WIRE["v"], "p": {"source": "edge", "field": "pid"}}),
            edge("q", "R", "D", {"r": WIRE["v"], "q": {"source": "edge", "field": "pid"}}),
            edge("d", "D", "W", WIRE),
            edge("e", "W", "E", {k: {"source": "edge", "field": k} for k in ART}),
        ],
        joins=[join("both", "D", "p", "q")],
        start=V,
        end=ART,
        extra=[
            node("L", "worker"),
            node("R", "worker"),
            node("D", "listener"),
            tool("W", "writer"),
        ],
    )
    scheme(w, doc)


async def test_headless_graph_and_legacy_same_host(w):
    parallel(w)
    async with running(w) as host:
        release = host.release
        plan = release.plans["v2"]
        assert plan.required_tools == {"writer", "inner"}
        assert release.tool_contracts["inner"].protocol_mode == "ports"
        assert release.allowed_tool_ids == {"compute", "writer", "inner"}
        guard = WorkbenchValidator(
            release.agents,
            release.tools,
            release.deployment,
            set(),
            release.manifests,
            agent_contracts={aid: plan.contracts[n] for n, aid in plan.agent_nodes.items()},
            tool_contracts=release.tool_contracts,
        )
        assert not list(guard.notes(plan.scheme))
        assert not list(guard.service_notes({s.scheme_id: s for s in release.schemes}))
        assert (await complete(host, tool="compute"))["data"] == 3
        resident = host.factory._instances["listener"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_ops_app(host)), base_url="http://ops"
        ) as client:
            path = "/onboard/runs/missing/result"
            assert (await client.get(path)).status_code == 403
            client.headers.update(TOKEN)
            assert (await client.get(path)).status_code == 404
            for i in range(2):
                event = {**PAYLOAD, "event_id": f"event{i}"}
                reply = (await client.post("/onboard/trigger", json=event)).json()
                rid = reply["run_id"]
                await until(lambda rid=rid: rid not in host.manager.active_runs)
                result = (await client.get(f"/onboard/runs/{rid}/result")).json()
                assert result["phase"] == "COMPLETED", result
                assert (
                    result["result"]["text"] == "ok" * 4000
                    and len(result["result_summary"]) <= 2048
                )
                report = Path(result["result"]["report"])
                assert report.is_absolute() and report.read_text() == "12"
                assert report.is_relative_to(
                    w.runtime.runtime_dir / "artifacts" / "runs" / rid / "W"
                )
                assert host.store.get(rid).metadata["graph"]["joins"][0]["join_id"] == "both"
                assert host.audit.query(run_id=rid, event_type="run_reset")
                assert host.factory._instances == {"listener": resident}
                assert not host.participants
                assert (await client.post("/onboard/trigger", json=event)).json()["run_id"] == rid
        assert (await complete(host, key="last", tool="compute"))["data"] == 3


@pytest.mark.parametrize("denied", ["missing", "wrong", "unapproved", "caller", "service_only"])
def test_acl_or_contract_denied(w, denied):
    parallel(w)
    if denied == "missing":
        w.config["tool_acl"].pop()
    elif denied == "wrong":
        w.config["tool_acl"][0]["allowed_schemes"] = ["demo"]
    elif denied == "unapproved":
        w.approvals.pop()
    elif denied == "caller":
        w.rows["tool"]["inner"]["governance"]["allowed_callers"] = ["someone_else"]
    else:
        w.config["tool_acl"][1] = {"tool_id": "writer", "allowed_services": ["svc"]}
    w.save()
    with pytest.raises((PermissionError, ValueError)):
        LocalWorkspaceReleaseLoader(w.root).load()


async def test_resident_internal_tool_via_service_acl(w):
    w.service(
        AGENT
        + """        answer=await self.call_tool("inner",params,entry_port="alt")
        yield self.emit_output("out",answer["port_outputs"]["out"])
"""
    )
    w.rows["agent"]["listener"]["contract"] = contract(
        fields=V, outputs=V, required_tools=["inner"]
    )
    put(w, "tool", "inner", PORT_CODE, PORTS, allowed_callers=["listener"])
    w.approve("tool", "inner", "restricted")
    w.approve("agent", "listener", "tool:inner")
    w.config["tool_acl"] = [{"tool_id": "inner", "allowed_services": ["svc"]}]
    scheme(
        w,
        graph(
            "",
            [edge("i", "S", "X", WIRE), edge("o", "X", "E", WIRE)],
            start=V,
            end=V,
            extra=[node("X", "listener")],
        ),
    )
    async with running(w) as host:
        rid = (await host.trigger(PAYLOAD))["run_id"]
        await until(lambda: rid not in host.manager.active_runs)
        assert host.result(rid)["result"] == {"v": 6}


@pytest.mark.parametrize("role", ["interactive", "invalid"])
def test_invalid_graph_role(w, role):
    parallel(w)
    w.rows["agent"]["worker"]["role"] = role
    w.save()
    with pytest.raises(ValueError, match=role):
        LocalWorkspaceReleaseLoader(w.root).load()


def test_acl_schema():
    legacy = {"tool_id": "x", "allowed_services": ["svc"]}
    assert ToolACL(**legacy).model_dump(mode="json", exclude_unset=True) == legacy
    for extra in (
        {},
        {"allowed_schemes": ["v2"], "scope": "service"},
        {"allowed_schemes": ["a", "a"]},
    ):
        with pytest.raises(ValueError):
            ToolACL(tool_id="x", **extra)


def rounds(w):
    put(
        w,
        "agent",
        "a",
        AGENT
        + """        self.round=getattr(self,"round",0)+1
        if params["v"]<0:
            await asyncio.sleep(60)
        yield self.emit_output("again" if self.round<3 else "done",params)
""",
        contract("again", "done", fields=V, outputs=V),
    )
    put(w, "agent", "b", AGENT + "        " + INC + "\n", VAL)
    doc = graph(
        "AB",
        [
            edge("i", "S", "A", WIRE),
            edge("go", "A", "B", WIRE, port="again"),
            edge("back", "B", "A", WIRE),
            edge("e", "A", "E", WIRE, port="done"),
        ],
        start=V,
        end=V,
    )
    scheme(w, doc)


async def test_loop_cancel_and_host_stop(w):
    rounds(w)
    async with running(w) as host:
        rid = (await host.trigger(PAYLOAD))["run_id"]
        await until(lambda: rid not in host.manager.active_runs)
        assert host.store.get(rid).result == {"v": 5}
        assert [r["node_id"] for r in host.store.graph(rid)["activations"]] == list("SABABAE")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_ops_app(host)),
            base_url="http://ops",
            headers=TOKEN,
        ) as client:
            for key in ("cancel", "stop"):
                event = {**PAYLOAD, "event_id": key, "payload": {"v": -1}}
                rid = (await host.trigger(event))["run_id"]
                await until(lambda rid=rid: host.factory.is_running(rid + ".A"))
                proc = host.factory._instances[rid + ".A"].proc
                if key == "cancel":
                    ack = (await client.post(f"/onboard/runs/{rid}/cancel")).json()
                    assert ack["accepted"] and ack["dispatch_blocked"]
                    await until(lambda rid=rid: rid not in host.manager.active_runs)
                    assert host.result(rid)["phase"] == "CANCELLED"
                else:
                    await host.stop()
                assert proc.returncode is not None
                assert not host.participants and not host.factory._instances


async def test_service_loss_cancels_dependent_graph(w):
    rounds(w)
    w.service()
    w.config["services"][0]["critical"] = False
    async with running(w) as host:
        event = {**PAYLOAD, "payload": {"v": -1}}
        rid = (await host.trigger(event, source="service:svc"))["run_id"]
        await until(lambda: host.factory.is_running(rid + ".A"))
        host.factory._instances["listener"].proc.kill()
        await until(lambda: rid not in host.manager.active_runs)
        assert host.result(rid)["termination_reason"] == "PROCESS_EXIT"
        assert not host.participants


def archive(blobs):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in blobs.items():
            z.writestr(name, json.dumps(data) if isinstance(data, dict) else data)
    return buf.getvalue()


def package(kind, spec, source, *, role="task"):
    mod = agent_bundle if kind == "agent" else tool_bundle
    meta = {"id": "sample"}
    if kind == "agent":
        meta["role"] = role
    data = {
        "manifest.json": {"format": mod.BUNDLE_FORMAT, "format_version": 1, kind: meta},
        "registry_entry.json": dict(meta),
        f"implementations/sample/{kind}.py": AGENT + "        " + INC + "\n"
        if kind == "agent"
        else PORT_CODE,
    }
    if source == "registry":
        data["registry_entry.json"]["contract"] = spec
    else:
        data[source] = "---\ncontract: " + json.dumps(spec) + "\n---\nbody"
    return data


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    monkeypatch.setattr(settings.runtime, "mode", "workbench")
    monkeypatch.setattr(settings.runtime, "release_root", tmp_path / "release")
    token = set_current_user(AuthUser("1001", "author", "user"))
    try:
        yield tmp_path
    finally:
        reset_current_user(token)


def synced(root, kind, rid):
    base = root / (kind + "s")
    doc = (base / "definitions" / (rid + ".md")).read_bytes()
    assert doc == (base / "implementations" / rid / "spec.md").read_bytes()
    row = next(r for r in json.loads((base / "registry.json").read_text()) if r["id"] == rid)
    assert row["contract"] == {"version": 2, **frontmatter(doc.decode())["contract"]}
    return row


@pytest.mark.parametrize("kind", ["tool", "agent"])
@pytest.mark.parametrize(
    "source", ["registry", "definitions/sample.md", "implementations/sample/spec.md"]
)
def test_one_spec_source_mirrors_all(homes, kind, source):
    spec = PORTS if kind == "tool" else {**VAL, "required_tools": ["inner"]}
    load = tool_bundle.import_tool if kind == "tool" else agent_bundle.import_agent
    data = package(kind, spec, source)
    load(bundle_bytes=archive(data))
    row = synced(homes / "1001", kind, "sample")
    assert row["contract"] == {"version": 2, **spec}
    if kind == "agent":
        assert row["tools"] == ["inner"]
    data["registry_entry.json"]["contract"] = contract()
    data["definitions/sample.md"] = "---\ncontract: " + json.dumps(spec) + "\n---\n"
    with pytest.raises(ValueError, match="contract"):
        load(bundle_bytes=archive(data), overwrite=True)
    assert synced(homes / "1001", kind, "sample") == row
    assert not list((homes / "1001").rglob("*.bak.*"))


@pytest.mark.parametrize("kind", ["tool", "agent"])
def test_malformed_spec_rejected_and_v1_import_unchanged(homes, kind):
    load = tool_bundle.import_tool if kind == "tool" else agent_bundle.import_agent
    data = package(kind, {}, "registry")
    with pytest.raises(ValueError):
        load(bundle_bytes=archive({**data, "registry_entry.json": "{invalid"}))
    with pytest.raises(ValueError):
        load(bundle_bytes=archive(data))
    if kind == "agent":
        with pytest.raises(ValueError, match="interactive"):
            load(bundle_bytes=archive(package(kind, VAL, "registry", role="interactive")))
    data["registry_entry.json"].pop("contract")
    data["definitions/sample.md"] = "---\ngovernance: {unknown_key: true}\n---\n"
    with pytest.raises(ValueError):
        load(bundle_bytes=archive(data))
    data["definitions/sample.md"] = "# Original V1\n"
    result = load(bundle_bytes=archive(data))
    assert Path(result["def_path"]).read_text() == "# Original V1\n"
    assert not (Path(result["impl_dir"]) / "spec.md").exists()


async def test_migration_agent_first_then_tool_runs_in_new_home(homes):
    from core.runtime.workbench_manager import workbench_runtime

    agent_spec = contract("out", "skip", fields=V, outputs=V, required_tools=["multi"])
    agent_spec["entries"]["second"] = agent_spec["entries"]["in"]
    for kind, rid, spec, code in [
        (
            "agent",
            "worker",
            agent_spec,
            AGENT
            + """        answer=await self.call_tool("multi",params,entry_port="alt")
        yield self.emit_output("out",answer["port_outputs"]["out"])
""",
        ),
        ("tool", "multi", PORTS, PORT_CODE),
    ]:
        root = homes / "1001" / (kind + "s")
        path = root / "implementations" / rid
        path.mkdir(parents=True)
        (path / (kind + ".py")).write_text(code)
        (path / "spec.md").write_text("---\ncontract: " + json.dumps(spec) + "\n---\nsource")
        (root / "registry.json").write_text(
            json.dumps([{"id": rid, "owner": "1001", "tools": ["stale"]}])
        )
    # Private resources have only spec.md. An unrelated public definition
    # must not shadow it when the two files are located independently.
    for kind, rid in (("agent", "worker"), ("tool", "multi")):
        public = homes / "100" / (kind + "s") / "definitions"
        public.mkdir(parents=True)
        (public / (rid + ".md")).write_text("---\ncontract: {}\n---\npublic")
    agent = agent_bundle.build_bundle_bytes("worker")[0]
    tool_zip = tool_bundle.build_bundle_bytes("multi")[0]
    token = set_current_user(AuthUser("1002", "target", "user"))
    try:
        root = homes / "1002"
        info = agent_bundle.import_agent(bundle_bytes=agent)
        assert info["required_tools"] == info["missing_tools"] == ["multi"]
        assert synced(root, "agent", "worker")["tools"] == ["multi"]
        tool_bundle.import_tool(bundle_bytes=tool_zip)
        assert synced(root, "tool", "multi")["contract"]["protocol_mode"] == "ports"
        assert agent_bundle.inspect_agent_dependencies("worker")["missing_tools"] == []
        doc = graph(
            "",
            [edge("a", "S", "A", WIRE, entry="second"), edge("b", "A", "E", WIRE)],
            start=V,
            end=V,
            extra=[node("A", "worker")],
            enabled=True,
        )
        SchemeStore(root / "schemes").save(doc)
        ack = await workbench_runtime.start("1002", "v2", {"v": 4})
        assert ack["accepted"], ack
        async with asyncio.timeout(15):
            state = await workbench_runtime.wait("1002", ack["run_id"])
        assert state["result"] == {"v": 7}, state
    finally:
        await workbench_runtime.shutdown()
        reset_current_user(token)


def test_v1_release_digest_matches_pre_graph_loader(w):
    # Computed by f3a3c98 using the same two disposable releases.
    w.save()
    loader = LocalWorkspaceReleaseLoader(w.root)
    assert (
        loader.load().release_id
        == "9cd86e8a8dab0f6374103be4d9dac35e3f1058a54982f4fb08c0f31cf848b3c6"
    )
    w.service()
    w.scheme["roles"]["start"]["agent_id"] = "listener"
    w.config["tool_acl"] = [{"tool_id": "compute", "allowed_services": ["svc"]}]
    w.approve("tool", "compute", "restricted")
    w.approve("agent", "listener", "tool:compute")
    w.save()
    assert (
        loader.load().release_id
        == "cde0140e9c400e0affab886d90364894ffa0ecefb14ca7f66ffdf7e1c95b2328"
    )


@pytest.mark.parametrize("stop", [False, True])
async def test_scheduled_graph_result_and_stop(workbench_client, stop):
    """Recover a due job through the real scheduler, without a manual trigger."""
    from core.cron import store
    from core.cron.scheduler import CronScheduler
    from tests.test_workbench_p3 import RUNS, install, mixed, post, result

    c, uid, home = workbench_client
    doc = mixed()
    if stop:
        install(
            home,
            "agent",
            "slow",
            VAL,
            AGENT + "        await asyncio.sleep(60)\n        " + INC + "\n",
        )
        next(n for n in doc["nodes"] if n["kind"] == "agent")["agent_id"] = "slow"
    await post(c, "/api/schemes", doc)
    job = (
        await post(
            c,
            "/api/cron/jobs",
            {
                "name": "scheduled",
                "kind": "scheme",
                "target_id": "v2",
                "params": {"v": 4},
                "cron": "0 0 1 1 *",
                "misfire": "fire_once",
            },
        )
    )["job"]
    store.update(job["id"], {"next_run_at": 1}, uid=uid)
    scheduler = CronScheduler()
    try:
        await scheduler.start()
        async with asyncio.timeout(15):
            if stop:
                while not (runs := (await c.get(RUNS + "runtime-overview")).json()["active_runs"]):
                    await asyncio.sleep(0.05)
                rid = runs[0]["run_id"]
                assert (await post(c, RUNS + rid + "/stop", {}))["accepted"]
            while not (rows := store.runs(job["id"], uid=uid)) or rows[0]["status"] == "running":
                await asyncio.sleep(0.05)
        assert len(rows) == 1 and rows[0]["trigger"] == "schedule"
        assert rows[0]["status"] == ("cancelled" if stop else "success")
        output = json.loads(rows[0]["output_json"])
        if stop:
            assert output["graph_run_id"] == rid
            await result(c, rid, "CANCELLED")
        else:
            final = await result(c, output["graph_run_id"])
            assert final["result"] == output["result"]
            assert final["result"]["text"] == "中文" * 5000
    finally:
        await scheduler.shutdown()


@pytest.mark.parametrize("retry", ["never", "before_dispatch"])
def test_v1_sparse_governance_round_trip(homes, retry):
    from core.resource.legacy_governance import execution_meta

    data = package("tool", {}, "registry")
    del data["registry_entry.json"]["contract"]
    md = ("---\r\ngovernance:\r\n  side_effect: non_idempotent\r\n"
          f"  retry_policy: {retry}\r\n---\r\n原始正文").encode("utf-8-sig")
    data["definitions/sample.md"] = md
    tool_bundle.import_tool(bundle_bytes=archive(data))
    original = execution_meta("tool", "sample")
    assert original.side_effect == "non_idempotent" and original.retry_policy == "never"
    payload, _, _ = tool_bundle.build_bundle_bytes("sample")
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        assert zf.read("definitions/sample.md") == md
        assert json.loads(zf.read("registry_entry.json"))["governance"] == {
            "side_effect": "non_idempotent", "retry_policy": retry,
        }
    result = tool_bundle.import_tool(bundle_bytes=payload, overwrite=True)
    assert Path(result["def_path"]).read_bytes() == md
    assert execution_meta("tool", "sample") == original


@pytest.mark.parametrize("kind", ["tool", "agent"])
def test_v2_legacy_governance_and_conflicts_before_backup(homes, kind):
    load = tool_bundle.import_tool if kind == "tool" else agent_bundle.import_agent
    data = package(kind, PORTS if kind == "tool" else VAL, "registry")
    if kind == "tool":
        old, field, expected = "retryable: true", "retry_policy", "never"
    else:
        old, field, expected = "state_isolation: per_mission", "state_isolation", "per_run"
    data["definitions/sample.md"] = f"---\ngovernance: {{{old}}}\n---\n正文"
    load(bundle_bytes=archive(data))
    row = synced(homes / "1001", kind, "sample")
    assert row["governance"][field] == expected
    data["implementations/sample/spec.md"] = "---\ngovernance: {trust_level: standard}\n---\n"
    data["registry_entry.json"]["governance"] = {"trust_level": "trusted_boundary"}
    with pytest.raises(ValueError, match="治理声明冲突"):
        load(bundle_bytes=archive(data), overwrite=True)
    assert not list(homes.rglob("*.bak.*"))
    assert synced(homes / "1001", kind, "sample") == row


@pytest.mark.parametrize("kind", ["agent", "tool"])
@pytest.mark.parametrize("path", ["aux.txt", "sub//file", " sub", "SPEC.md", "invalid.py"])
def test_bad_member_rejected_before_install(homes, kind, path):
    load = tool_bundle.import_tool if kind == "tool" else agent_bundle.import_agent
    data = package(kind, PORTS if kind == "tool" else VAL, "registry")
    data[f"implementations/sample/{path}"] = b"\xff"
    with pytest.raises(ValueError):
        load(bundle_bytes=archive(data))
    assert not list(homes.rglob("sample"))


@pytest.mark.parametrize("kind", ["agent", "tool"])
def test_invalid_source_on_export(homes, kind):
    load = tool_bundle.import_tool if kind == "tool" else agent_bundle.import_agent
    dump = tool_bundle.build_bundle_bytes if kind == "tool" else agent_bundle.build_bundle_bytes
    data = package(kind, PORTS if kind == "tool" else VAL, "registry")
    result = load(bundle_bytes=archive(data))
    (Path(result["impl_dir"]) / "other.py").write_bytes(b"\xff")
    with pytest.raises(ValueError, match="other.py.*UTF-8"):
        dump("sample")
