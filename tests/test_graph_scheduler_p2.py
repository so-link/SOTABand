"""Real Agent pipes, ToolGateway subprocesses and durable graph Runs."""

import asyncio
import hashlib
import itertools
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

import pytest

from config.settings import settings
from core import user_files, user_paths
from core.agent.factory import AgentFactory
from core.executor.gateway import ToolGateway
from core.observability.run_audit import RunAuditStore
from core.resource.governance import AgentGovernanceMeta, ToolGovernanceMeta, set_active_release
from core.run.manager import RunManager
from core.run.store import RunStore
from core.runtime.deployment import Deployment
from core.runtime.graph_context import ExecutionToken
from core.runtime.graph_executor import GraphNodeExecutor
from core.runtime.graph_scheduler import GraphScheduler
from core.runtime.release import Release
from core.scheme.compiler import GraphCompiler
from tests.test_graph_compiler_p1 import INT, PATH, STRING, contract, edge, graph, join, output

V = {"v": INT}
WIRE = {"v": {"source": "edge", "field": "v"}}
VAL = contract(fields=V, outputs=V)
AGENT = """from core.agent.base import BaseAgent
from pathlib import Path
import os, asyncio

class Example(BaseAgent):
    async def execute(self, ctx, **params):
"""
INC = 'yield self.emit_output("out", {"v":params["v"]+1})'
TOOL = 'def execute(v): return {"status":"success","data":{"v":v+1}}'
PORTS = contract("out", "other", fields=V, outputs=V, protocol_mode="ports")
PORTS["entries"]["alt"] = PORTS["entries"]["in"]
PORT_CODE = """def execute(*,entry_port,v):
    return {'status':'success','port_outputs':{'out':{'v':v + (3 if entry_port=='alt' else 2)}}}
"""


def tool(nid="T", tid="inc"):
    return {"node_id": nid, "tool_id": tid, "kind": "tool"}


def chain(names, **kw):
    path = "S" + names + "E"
    return graph(
        names,
        [edge(f"e{i}", a, b, WIRE) for i, (a, b) in enumerate(itertools.pairwise(path))],
        start=V,
        end=V,
        **kw,
    )


class Harness:
    def __init__(self, root):
        self.root = root
        self.store = RunStore()
        self.audit = RunAuditStore()
        self.manager = RunManager(self.store, audit=self.audit)
        self.factory = AgentFactory()
        self.codes = {}
        self.agents = {}
        self.tools = {}
        self.ac = {}
        self.tc = {}

    def write(self, kind, rid, code):
        path = self.root / (kind + "s") / "implementations" / rid / (kind + ".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(code)
        self.codes[kind, rid] = hashlib.sha256(path.read_bytes()).hexdigest()
        return path

    def agent(self, rid, body=INC, spec=VAL, role="task", resident=False):
        code = AGENT + "\n".join("        " + line for line in body.splitlines()) + "\n"
        path = self.write("agent", rid, code)
        path.with_name("spec.md").write_text(f"---\nrole: {role}\n---\n")
        self.agents[rid] = AgentGovernanceMeta(lifecycle="resident" if resident else "on_demand")
        self.ac[rid] = spec
        return path.parent

    def tool(self, rid="inc", code=TOOL, spec=VAL):
        self.write("tool", rid, code)
        self.tools[rid] = ToolGovernanceMeta(concurrency_limit=3)
        self.tc[rid] = spec

    def prepare(self, doc, payload, *, callback=None, mocks=None):
        self.plan = GraphCompiler(
            self.agents, self.tools, agent_contracts=self.ac, tool_contracts=self.tc
        ).compile(doc)
        release = Release(
            "test",
            self.root,
            (doc,),
            MappingProxyType(self.agents),
            MappingProxyType(self.tools),
            MappingProxyType(self.codes),
            MappingProxyType({}),
            frozenset(),
            Deployment(),
        )
        set_active_release(release)

        def current(p):
            rec = self.factory._instances.get(p.instance_id)
            return rec and rec.generation == p.generation and rec.agent_id == p.agent_id

        access = release.access_control(current, self.manager.can_dispatch)
        self.gateway = ToolGateway(release, access, self.manager, self.audit)
        self.adapter = GraphNodeExecutor(
            self.plan, self.factory, self.gateway, tool_contracts=self.tc, mock_tools=mocks
        )
        self.scheduler = GraphScheduler(
            self.plan, self.manager, callback or self.adapter, cleanup=self.adapter.close
        )
        accepted = self.manager.start_run(
            event_id=uuid4().hex,
            event_type="manual",
            payload=payload,
            trigger_source="test",
            initiator="user",
            release_id="test",
            scheme_id=doc.scheme_id,
            scheme_version=doc.version,
            timeout_ms=doc.execution_limits.timeout_ms,
        )
        assert accepted["accepted"], accepted
        self.rid = accepted["run_id"]
        return self.scheduler.run(self.rid, payload)

    async def run(self, doc, payload=None, *, phase="COMPLETED", error=None, **kw):
        state = await self.prepare(doc, payload or {}, **kw)
        assert state.phase == phase, state
        if error:
            assert state.termination_reason == error, state
        if phase != "COMPLETED":
            assert state.result is None
        assert self.manager.active_runs == {}
        return state.result

    def trace(self):
        return self.store.graph(self.rid)["activations"]


@pytest.fixture
async def h(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.runtime, "mode", "workbench")
    monkeypatch.setattr(settings.runtime, "release_root", tmp_path / "release")
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    monkeypatch.setenv("SOTABAND_HOME", str(tmp_path))
    token = user_paths.set_exec_uid("1000")
    harness = Harness(user_paths.user_home())
    try:
        yield harness
    finally:
        for iid in list(harness.factory._instances):
            await harness.factory.stop(iid, graceful_timeout=1)
        set_active_release(None)
        harness.audit.close()
        harness.store.close()
        user_paths.reset_exec_uid(token)


@pytest.mark.parametrize("ports", [False, True])
async def test_real_tool_only(h, ports):
    if ports:
        h.tool("inc", PORT_CODE, PORTS)
    else:
        h.tool()
    doc = graph(
        "",
        [edge("a", "S", "T", WIRE, entry="alt" if ports else "in"), edge("e", "T", "E", WIRE)],
        start=V,
        end=V,
        extra=[tool()],
    )
    assert await h.run(doc, {"v": 1}) == {"v": 4 if ports else 2}
    row = h.audit.query(run_id=h.rid, event_type="tool_result")[0]
    assert row["actor"] == "tool_node:T"
    assert [row["node_id"] for row in h.trace()] == ["S", "T", "E"]


async def test_agent_legacy_result_no_done_and_log_flood(h):
    h.agent(
        "a",
        """for i in range(650):
    yield {"event":"log","data":{"i":i}}
yield {"event":"result","data":{"v":params["v"]}}""",
    )
    assert await h.run(chain("A"), {"v": 4}) == {"v": 4}
    assert not h.factory._instances and not h.factory._lifecycle and not h.factory._generations


async def test_agent_internal_ports_and_tool_and_agent(h):
    h.tool("multi", PORT_CODE, PORTS)
    h.tool()
    h.agent(
        "a",
        """answer=await self.call_tool("multi",params,entry_port="alt")
yield self.emit_output("out",answer["port_outputs"]["out"])""",
        contract(fields=V, outputs=V, required_tools=["multi"]),
    )
    h.agent("b")
    doc = graph(
        "AB",
        [
            edge("a", "S", "A", WIRE),
            edge("t", "A", "T", WIRE),
            edge("b", "T", "B", WIRE),
            edge("e", "B", "E", WIRE),
        ],
        start=V,
        end=V,
        extra=[tool()],
    )
    assert await h.run(doc, {"v": 1}) == {"v": 6}
    assert {e["actor"] for e in h.audit.query(run_id=h.rid, event_type="tool_result")} == {
        "tool_node:T",
        "agent_node:A",
    }


async def test_same_agent_reused_without_peer_ids(h):
    h.agent("a")
    h.agent("b")
    h.agent("c", INC.replace("+1", "+8"))
    assert await h.run(chain("AB"), {"v": 1}) == {"v": 3}
    assert await h.run(chain("AC"), {"v": 1}) == {"v": 10}


async def test_two_aliases_web_service_isolation_and_paths(h):
    file_fields = {"report": PATH, "pid": INT, "round": INT}
    h.agent(
        "writer",
        """self.round=getattr(self,"round",0)+1
assert ctx.out_dir==Path.cwd()
assert ctx.instance_id.endswith("."+ctx.node_id)
Path("report.md").write_text(ctx.node_id)
yield self.emit_output("out",{"report":"./report.md","pid":os.getpid(),"round":self.round})""",
        contract(outputs=file_fields),
        role="web-service",
    )
    nodes = [{"kind": "agent", "node_id": n, "agent_id": "writer", "alias": n} for n in "AB"]
    edges = [edge(n, "S", n) for n in "AB"]
    edges.extend(
        edge(n + "e", n, "E", {n + k: {"source": "edge", "field": k} for k in file_fields})
        for n in "AB"
    )
    doc = graph(
        "",
        edges,
        extra=nodes,
        joins=[join("pair", "E", "Ae", "Be")],
        end={n + k: v for k, v in file_fields.items() for n in "AB"},
    )
    out = await h.run(doc)
    assert out["Apid"] != out["Bpid"] and out["Around"] == out["Bround"] == 1
    assert out["Areport"] != out["Breport"]
    for n in "AB":
        path = Path(out[n + "report"])
        assert path.is_absolute() and path.read_text() == n
        assert path.is_relative_to(h.root / "runs" / h.rid / n)
    refs = h.manager.artifacts.list_for(h.rid)
    assert len(refs) == 2
    for ref in refs:
        assert user_files.get(ref.metadata["file_id"])["rel_path"].endswith("/report.md")
    assert not h.factory._services and not h.factory._instances


async def test_multiple_rounds_help_resume_and_snapshot_kill(h):
    spec = contract("need_help", "done", fields=V, outputs=V)
    spec["entries"]["resume"] = spec["entries"]["in"]
    h.agent(
        "a",
        """if ctx.entry_port=="in":
    self.round=0
else:
    assert params["v"]==self.round
self.round+=1
yield self.emit_output("need_help" if self.round<=4 else "done",{"v":self.round-1 if self.round<=4 else self.round})""",
        spec,
    )
    h.agent("b")
    doc = graph(
        "AB",
        [
            edge("s", "S", "A", WIRE),
            edge("ask", "A", "B", WIRE, port="need_help"),
            edge("resume", "B", "A", WIRE, entry="resume"),
            edge("e", "A", "E", WIRE, port="done"),
        ],
        start=V,
        end=V,
    )
    assert await h.run(doc, {"v": 0}) == {"v": 5}
    assert [i["entry_port"] for i in h.trace() if i["node_id"] == "A"] == ["in"] + ["resume"] * 4
    tok = (
        ExecutionToken().completed("A", {"need_help": {"v": 5}}).completed("A", {"done": {"v": 6}})
    )
    assert tok.snapshots == {"A": {"done": {"v": 6}}}


async def test_multi_exit_join_with_cross_step_pointer_and_outer_loop(h):
    data = {"type": "object", "fields": {"a/b": {"type": "array", "items": INT}}}
    h.agent(
        "a",
        """self.round=getattr(self,"round",0)+1
yield self.emit_output("left",{"v":self.round})
yield self.emit_output("right",{"v":self.round})""",
        contract("left", "right", mode="any", outputs=V),
    )
    h.agent(
        "b",
        """yield self.emit_output("out",{"nested":{"a/b":[params["v"]]}})""",
        contract(fields=V, outputs={"nested": data}),
    )
    h.agent("c")
    h.agent(
        "d",
        """self.round=getattr(self,"round",0)+1
assert params["x"]==self.round and params["y"]==self.round+1
yield self.emit_output("again" if self.round<3 else "done",{"v":self.round})""",
        contract("again", "done", fields={"x": INT, "y": INT}, outputs=V),
    )
    doc = graph(
        "ABCD",
        [
            edge("s", "S", "A"),
            edge("l", "A", "B", WIRE, port="left"),
            edge("r", "A", "C", WIRE, port="right"),
            edge("bd", "B", "D"),
            edge(
                "cd",
                "C",
                "D",
                {"x": output("B", field="nested", pointer="/a~1b/0"), "y": WIRE["v"]},
            ),
            edge("back", "D", "A", port="again"),
            edge("e", "D", "E", WIRE, port="done"),
        ],
        joins=[join("both", "D", "bd", "cd")],
        end=V,
    )
    assert await h.run(doc) == {"v": 3}
    assert sum(e["node_id"] == "D" for e in h.trace()) == 3
    assert not h.scheduler.joins


async def test_dead_path_cancels_sleeping_sibling(h):
    h.agent("a", 'await asyncio.sleep(30)\nyield self.emit_output("out",{})', contract())
    h.agent("b", 'yield self.emit_output("skip",{})', contract("skip", "out"))
    doc = graph(
        "AB",
        [edge("a", "S", "A"), edge("b", "S", "B"), edge("ae", "A", "E"), edge("be", "B", "E")],
        joins=[join("both", "E", "ae", "be")],
    )
    async with asyncio.timeout(6):
        await h.run(doc, phase="FAILED", error="JOIN_UNSATISFIABLE")
    assert not h.factory._instances
    assert any(row["status"] == "cancelled" for row in h.trace())


@pytest.mark.parametrize("fail", [False, True])
async def test_side_branch_drains_after_end(h, fail):
    text = {"text": STRING}
    code = """from pathlib import Path
import time,os
def execute():
    time.sleep(.25)
    assert os.getcwd()==os.environ['SOTABAND_OUTPUT_DIR']
    Path("done.md").write_text("side")
    return {"status":"success","data":{"file":"done.md"}}
"""
    h.tool("side", code, contract(outputs={"file": PATH}))
    expected = {"text": "中文" * 2500}
    doc = graph(
        "",
        [
            edge("main", "S", "E", {"text": {"source": "start", "field": "text"}}),
            edge("side", "S", "T"),
        ],
        start=text,
        end=text,
        extra=[tool("T", "side")],
    )
    if fail:
        h.tool("side", code.replace('"done.md"}', '"absent.md"}'), contract(outputs={"file": PATH}))
    task = asyncio.create_task(h.prepare(doc, expected))
    async with asyncio.timeout(3):
        while h.scheduler.pending_end_result is None:
            await asyncio.sleep(0.005)
    assert h.store.get(h.rid).phase == "RUNNING"
    assert not task.done()
    state = await task
    if fail:
        assert state.phase == "FAILED" and state.termination_reason == "OUTPUT_FILE_MISSING"
        assert state.result is None
    else:
        assert state.result == expected and len(state.result_summary) == 2048
        assert h.store.get(h.rid).result == expected
        assert len(h.manager.artifacts.list_for(h.rid)) == 1


@pytest.mark.parametrize(
    "operation", ['call_agent("b","run")', 'publish("x",{})', 'subscribe(["x"])']
)
async def test_bus_disabled(h, operation):
    h.agent("a", f"await self._bus.{operation}\n" + INC)
    await h.run(chain("A"), {"v": 1}, phase="FAILED", error="V2_BUS_DISABLED")


@pytest.mark.parametrize(
    "body,reason",
    [
        ('yield self.emit_output("out",{"v":True})', "OUTPUT_CONTRACT_VIOLATION"),
        (
            'yield self.emit_output("out",params)\nyield self.emit_output("out",params)',
            "OUTPUT_CONTRACT_VIOLATION",
        ),
        ('yield {"event":"error","data":{"message":"stop"}}', "NODE_FAILED"),
        ('await self.call_tool("undeclared",{})\n' + INC, "UNDECLARED_TOOL"),
        ('yield self.emit_output("skip",params)', "END_NOT_REACHED"),
    ],
)
async def test_contract_failures_and_no_end(h, body, reason):
    h.agent("a", body, contract("out", "skip", fields=V, outputs=V))
    await h.run(chain("A"), {"v": 1}, phase="FAILED", error=reason)
    assert all(a["node_id"] != "E" for a in h.trace())


@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_and_external_cancel_close_instances(h, cancel):
    h.agent("a", "await asyncio.sleep(60)\n" + INC)
    doc = chain("A", execution_limits={"timeout_ms": 15000 if cancel else 650})
    task = asyncio.create_task(h.prepare(doc, {"v": 0}))
    if cancel:
        async with asyncio.timeout(4):
            while not h.adapter.instances:
                await asyncio.sleep(0.01)
        h.manager.cancel_run(h.rid)
    async with asyncio.timeout(4):
        state = await task
    assert state.phase == ("CANCELLED" if cancel else "TIMED_OUT")
    assert not h.factory._instances and not h.factory._lifecycle


async def test_resident_reset_and_fifo(h):
    impl = h.agent(
        "a",
        """assert not getattr(self,"busy",False)
self.busy=True
self.n=getattr(self,"n",0)+1
await asyncio.sleep(.02)
self.busy=False
yield self.emit_output("out",{"v":self.n})""",
        resident=True,
    )
    code = impl / "agent.py"
    code.write_text(
        "import json, sys\nimport sys\n"
        + code.read_text()
        + "\n    async def on_run_reset(self,run_id):\n        self.n=0\n"
    )
    h.codes["agent", "a"] = hashlib.sha256(code.read_bytes()).hexdigest()
    started = await h.factory.start("a", str(impl))
    assert started["running"], started
    rec = h.factory._instances["a"]
    doc = graph(
        "A",
        [edge("a1", "S", "A", WIRE), edge("a2", "S", "A", WIRE), edge("e", "A", "E", WIRE)],
        start=V,
        end=V,
    )
    for _ in range(2):
        assert await h.run(doc, {"v": 0}) == {"v": 1}
        assert h.factory._instances["a"] is rec
        assert len(h.audit.query(run_id=h.rid, event_type="graph_end_ignored")) == 1
        assert [x["node_id"] for x in h.trace()].count("A") == 2


async def test_nested_join_retains_outer_producer(h):
    for name in "abxyid":
        h.agent(name, 'yield self.emit_output("out",{})', contract())
    edges = [
        edge("a", "S", "A"),
        edge("b", "S", "B"),
        edge("x", "A", "X"),
        edge("y", "A", "Y"),
        edge("xi", "X", "I"),
        edge("yi", "Y", "I"),
        edge("id", "I", "D"),
        edge("bd", "B", "D"),
        edge("e", "D", "E"),
    ]
    doc = graph(
        "ABXYID", edges, joins=[join("outer", "D", "id", "bd"), join("inner", "I", "xi", "yi")]
    )
    assert await h.run(doc) == {}
    assert not h.scheduler.joins
    assert [t["node_id"] for t in h.trace()].count("D") == 1


async def test_serial_cross_step_and_runtime_bounds(h):
    arr = {"type": "array", "items": {"type": "object", "fields": {"x": INT}}}
    h.agent("a", 'yield self.emit_output("out",{"arr":[{"x":4}]})', contract(outputs={"arr": arr}))
    h.agent("b", 'yield self.emit_output("out",{})', contract())
    h.agent("d")

    def doc(index):
        return graph(
            "ABD",
            [
                edge("s", "S", "A"),
                edge("ab", "A", "B"),
                edge("bd", "B", "D", {"v": output("A", field="arr", pointer=f"/{index}/x")}),
                edge("e", "D", "E", WIRE),
            ],
            end=V,
        )

    assert await h.run(doc(0)) == {"v": 5}
    await h.run(doc(1), phase="FAILED", error="INPUT_CONTRACT_VIOLATION")
    error = h.trace()[-1]["error"]
    assert error["pointer"] == "/1/x" and error["field"] == "v" and "岗位D.in.v" in error["message"]


async def test_start_paths_and_nested_output_artifact(h):
    f = {"file": PATH}
    nested = {"files": {"type": "array", "items": {"type": "object", "fields": f}}}
    h.agent(
        "a",
        """assert Path(params["file"]).is_absolute()
Path("copy").write_text(Path(params["file"]).read_text())
yield self.emit_output("out",{"files":[{"file":"copy"}]})""",
        contract(fields=f, outputs=nested),
    )
    h.agent(
        "b",
        """file=Path(params["file"])
assert file.is_absolute()
yield self.emit_output("out",{"v":int(file.read_text())})""",
        contract(fields=f, outputs=V),
    )
    doc = graph(
        "AB",
        [
            edge("s", "S", "A", {"file": {"source": "start", "field": "file"}}),
            edge(
                "ab", "A", "B", {"file": {"source": "edge", "field": "files", "pointer": "/0/file"}}
            ),
            edge("e", "B", "E", WIRE),
        ],
        start=f,
        end=V,
    )
    for payload in ({}, {"file": True}, {"file": "missing"}):
        await h.run(doc, payload, phase="FAILED", error="INPUT_CONTRACT_VIOLATION")
        assert not h.factory._instances
    (h.root / "template").write_text("9")
    assert await h.run(doc, {"file": "template"}) == {"v": 9}
    assert h.manager.artifacts.list_for(h.rid)[0].name == "copy"


async def test_rate_limit_fuse_and_bounded_trace(h, monkeypatch):
    from core.run import manager as module

    h.agent("a", spec=contract("out", "stop"))

    def doc(**limits):
        return graph(
            "A",
            [edge("s", "S", "A"), edge("loop", "A", "A"), edge("end", "A", "E", port="stop")],
            execution_limits=limits,
        )

    async def forever(a):
        return {"out": {}}

    h.store.trace_capacity = 5
    await h.run(
        doc(max_activations=15, dispatch_burst=20),
        phase="FAILED",
        error="MAX_ACTIVATIONS_EXCEEDED",
        callback=forever,
    )
    journal = h.store.graph(h.rid)
    assert journal["omitted"] >= 10 and len(journal["activations"]) == 5
    # Only measure the rate limiter here. Run admission and durable writes
    # can consume the entire 120 ms on a busy host before the first dispatch.
    now = module.now_ms
    admitted = now()
    first_dispatch = None

    async def first(a):
        nonlocal first_dispatch
        if first_dispatch is None:
            first_dispatch = now()
        return await forever(a)

    def clock():
        return admitted if first_dispatch is None else admitted + (now() - first_dispatch)

    monkeypatch.setattr(module, "now_ms", clock)
    async with asyncio.timeout(5):
        await h.run(
            doc(timeout_ms=120, dispatch_rate_per_sec=0.01, dispatch_burst=1),
            phase="TIMED_OUT",
            error="DEADLINE",
            callback=first,
        )
    assert len([a for a in h.trace() if a["node_id"] == "A"]) == 1


async def test_tool_mock_and_private_worker_blocked(h):
    h.tool()
    h.agent(
        "a",
        """runtime=self.get_tool_runtime()
assert (await runtime.call("inc",params))["code"]=="POLICY_FORBIDDEN"
value=await self.call_tool("inc",params)
yield self.emit_output("out",value["data"])""",
        contract(fields=V, outputs=V, required_tools=["inc"]),
    )
    assert await h.run(
        chain("A"), {"v": 1}, mocks={"inc": {"status": "success", "data": {"v": 25}}}
    ) == {"v": 25}
    assert h.audit.query(run_id=h.rid, event_type="tool_result")[0]["actor"] == "agent_node:A"


async def test_remaining_tool_budgets(monkeypatch):
    from types import SimpleNamespace

    from core.agent.base import AgentContext, current_context
    from core.agent.bus import AgentBusClient
    from core.executor.tool_executor import ToolExecutor
    from core.run.models import now_ms

    calls = []

    async def capture(*args, timeout, **kwargs):
        calls.append(timeout)

    monkeypatch.setattr(ToolExecutor, "execute", capture)
    release = SimpleNamespace(tools={"t": None})
    set_active_release(release)
    try:

        async def invoke(context):
            return await ToolExecutor._execute_approved(
                release, "t", {}, context, caller_agent_id="a", caller_role="r"
            )

        await invoke({})
        await invoke({"deadline_ms": now_ms() + 400000})
        assert calls[0] is None and 395 < calls[1] <= 400
        assert (await invoke({"deadline_ms": now_ms() - 1}))["code"] == "DEADLINE"
    finally:
        set_active_release(None)
    bus = AgentBusClient("a")

    async def receive(kind, timeout, **fields):
        return timeout

    monkeypatch.setattr(bus, "_request", receive)
    ctx = AgentContext("a", "s", run={"deadline_ms": now_ms() + 400000})
    token = current_context.set(ctx)
    try:
        assert 395 < await bus.tool_gateway_call("t", {}) <= 400
        ctx.run["deadline_ms"] = 0
        assert (await bus.tool_gateway_call("t", {}))["error"] == "DEADLINE"
    finally:
        current_context.reset(token)


def test_tool_node_identity_without_fake_agent(monkeypatch):
    import json

    from core.api import policy

    monkeypatch.setenv("SOTABAND_AGENT_ID", "")
    monkeypatch.setenv(
        "SOTABAND_TOOL_CONTEXT",
        json.dumps(
            {
                "tool_id": "inc",
                "caller_kind": "tool_node",
                "caller_role": "T",
                "caller_agent_id": "",
                "node_id": "T",
                "run_id": "r",
            }
        ),
    )
    assert policy._env_caller("inc") == "tool_node:inc"
    assert policy._env_caller("other") == ""


async def test_partial_fork_fails_before_new_side_effects(h):
    for name in "ab":
        h.agent(name, spec=contract())
    h.agent("f", spec=contract("left", "right", mode="any"))
    doc = graph(
        "FAB",
        [
            edge("s", "S", "F"),
            edge("l", "F", "A", port="left"),
            edge("r", "F", "B", port="right"),
            edge("ae", "A", "E"),
            edge("be", "B", "E"),
        ],
        joins=[join("both", "E", "ae", "be")],
    )
    called = []

    async def execute(a):
        called.append(a.node_id)
        return {"left": {}} if a.node_id == "F" else {"out": {}}

    await h.run(doc, callback=execute, phase="FAILED", error="JOIN_UNSATISFIABLE")
    assert called == ["F"]


async def test_early_end_cannot_override_timeout_or_cancellation(h):
    h.agent("a", spec=contract())

    async def slow(a):
        await asyncio.sleep(10)

    for cancel in (False, True):
        doc = graph(
            "A",
            [edge("main", "S", "E"), edge("a", "S", "A")],
            execution_limits={"timeout_ms": 10000 if cancel else 100},
        )
        task = asyncio.create_task(h.prepare(doc, {}, callback=slow))
        async with asyncio.timeout(2):
            while h.scheduler.pending_end_result is None:
                await asyncio.sleep(0.005)
            if cancel:
                h.manager.cancel_run(h.rid)
            state = await task
        assert state.phase == ("CANCELLED" if cancel else "TIMED_OUT")
        assert state.result is None


async def test_internal_port_contract_violation_fails_the_run(h):
    h.tool("multi", PORT_CODE, PORTS)
    h.agent(
        "a",
        """await self.call_tool("multi", {"v":True},entry_port="in")
yield self.emit_output("out",params)""",
        contract(fields=V, outputs=V, required_tools=["multi"]),
    )
    await h.run(chain("A"), {"v": 1}, phase="FAILED", error="INPUT_CONTRACT_VIOLATION")
    assert not h.audit.query(event_type="tool_result")


async def test_same_alias_fifo_payload_order_and_independent_parallelism(h):
    h.agent("a")
    h.agent("b")
    doc = graph(
        "AB",
        [
            edge("first", "S", "A", {"v": {"source": "constant", "value": 1}}),
            edge("second", "S", "A", {"v": {"source": "constant", "value": 2}}),
            edge("b", "S", "B", {"v": {"source": "constant", "value": 3}}),
            edge("end", "A", "E", WIRE),
        ],
        end=V,
    )
    active = asyncio.Event()
    order = []

    async def execute(a):
        if a.node_id == "B":
            active.set()
        else:
            order.append(a.payload["v"])
            async with asyncio.timeout(1):
                await active.wait()
        return {"out": a.payload}

    result = await h.run(doc, callback=execute)
    assert order == [1, 2] and result == {"v": 1}


async def test_node_timeout_is_not_run_timeout(h):
    h.agent("a")

    async def fail(_):
        raise TimeoutError("node I/O")

    await h.run(chain("A"), {"v": 1}, phase="FAILED", error="NODE_FAILED", callback=fail)
    assert not any(t.get_coro().__qualname__.endswith("watch_deadline") for t in asyncio.all_tasks())


async def test_deadline_wakes_early_and_drains_once(h, monkeypatch):
    from core.run import manager as module

    h.agent("a")
    started = asyncio.Event()
    cancelled = []

    async def wait(_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    task = asyncio.create_task(h.prepare(chain("A"), {"v": 1}, callback=wait))
    await asyncio.wait_for(started.wait(), 5)
    deadline = h.manager.active_runs[h.rid].deadline_ms
    clock = iter([deadline - 1, deadline - 1])
    monkeypatch.setattr(module, "now_ms", lambda: next(clock, deadline))
    # Simulate a replacement monitor waking just before the deadline.
    await h.manager.watch_deadline(h.rid)
    state = await asyncio.wait_for(task, 5)
    assert (state.phase, state.termination_reason) == ("TIMED_OUT", "DEADLINE")
    assert cancelled == [True]
    assert not any(t.get_coro().__qualname__.endswith("watch_deadline") for t in asyncio.all_tasks())
