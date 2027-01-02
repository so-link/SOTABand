"""GraphScheme document, binding, data-flow and structured fork/join regressions."""

import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.routes import scheme_routes
from config.settings import settings
from core import user_paths
from core.resource.governance import AgentGovernanceMeta, ToolGovernanceMeta
from core.runtime.deployment import Deployment
from core.scheme.compiler import GraphCompileError, GraphCompiler, pointer_tokens
from core.scheme.deployment_check import WorkbenchValidator
from core.scheme.graph_models import GraphScheme, PortRef
from core.scheme.matcher import SchemeMatcher
from core.scheme.models import TaskScheme, parse_scheme
from core.scheme.store import SchemeStore, resource_whitelist
from core.scheme.validator import SchemeValidator

INT = {"type": "integer"}
NUM = {"type": "number"}
PATH = {"type": "string", "semantic": "file_path"}
IMAGE = {"type": "string", "semantic": "image_path"}
STRING = {"type": "string"}


def contract(*ports, fields=None, outputs=None, mode="single", outcomes=None, **kw):
    entry = {"fields": fields or {}, "exit_mode": mode}
    if outcomes is not None:
        entry["outcomes"] = outcomes
    return {
        "entries": {"in": entry},
        "exits": {p: {"fields": outputs or {}} for p in ports or ("out",)},
        **kw,
    }


def edge(eid, a, b, mapping=None, port="out", entry="in"):
    return {
        "edge_id": eid,
        "from_port": {"node": a, "port": port},
        "to_port": {"node": b, "port": entry},
        "mapping": mapping or {},
    }


def join(name, dest, *ids):
    return {"join_id": name, "target_node": dest, "target_port": "in", "edge_ids": list(ids)}


def output(node, port="out", field="v", pointer=""):
    return {"source": "output", "node": node, "port": port, "field": field, "pointer": pointer}


def graph(names, edges, *, joins=None, start=None, end=None, extra=(), **kw):
    nodes = [
        {"node_id": "S", "kind": "start", "fields": start or {}},
        {"node_id": "E", "kind": "end", "fields": end or {}},
    ]
    nodes.extend(
        {"node_id": name, "alias": "岗位" + name, "kind": "agent", "agent_id": name.lower()}
        for name in names
    )
    nodes.extend(extra)
    return GraphScheme(scheme_id="v2", nodes=nodes, edges=edges, joins=joins or [], **kw)


def compiler(names, **contracts):
    return GraphCompiler(
        {n.lower(): AgentGovernanceMeta() for n in names},
        {},
        agent_contracts={n.lower(): contracts.get(n, contract()) for n in names},
    )


def rejects(c, s, *codes):
    with pytest.raises(GraphCompileError) as exc:
        c.compile(s)
    errors = [d for d in exc.value.diagnostics if d.severity == "error"]
    assert set(codes).intersection(d.code for d in errors), str(exc.value)
    return next(d for d in errors if d.code in codes)


def v1():
    return TaskScheme(
        scheme_id="v1",
        entry_role="main",
        trigger_types=["ping"],
        enabled=True,
        roles={"main": {"agent_id": "a", "allowed_tools": ["old"]}},
    )


@pytest.mark.parametrize("fmt", ["json", "yaml", "yml"])
def test_store_mixed_versions(tmp_path, fmt):
    doc = graph(
        "A",
        [edge("s", "S", "A"), edge("e", "A", "E")],
        enabled=True,
        start={"yes": {"type": "array", "items": {"type": "object", "fields": {"off": INT}}}},
        execution_limits={"timeout_ms": 999999999},
    )
    old = v1()
    assert "schema_version" not in old.model_dump()
    assert old.model_dump()["execution_limits"] == {"timeout_ms": 60000}
    assert parse_scheme({"schema_version": 1, **old.model_dump()}) == old
    with pytest.raises(ValueError):
        parse_scheme({"schema_version": 3})
    store = SchemeStore(tmp_path)
    store.save(old, fmt)
    store.save(doc, fmt)
    assert store.load() == [old, doc]
    assert doc.execution_limits.dispatch_rate_per_sec == 10
    assert doc.execution_limits.dispatch_burst == 20
    if fmt != "json":
        file = tmp_path / f"v2.{fmt}"
        file.write_text(file.read_text().replace("'yes':", "yes:").replace("'off':", "off:"))
        assert store.load() == [old, doc]
    guard = SchemeValidator(
        {"a": AgentGovernanceMeta()},
        {"old": ToolGovernanceMeta()},
        agent_contracts={"a": contract()},
    )
    guard.validate(store.load())
    assert SchemeMatcher(store.load()).match("ping").scheme == old
    assert not SchemeMatcher(store.load()).match("").allowed
    conflict = doc.model_copy(update={"trigger_types": ["ping"]})
    with pytest.raises(ValueError, match="冲突"):
        guard.validate([old, conflict])
    assert SchemeMatcher([old, conflict]).match("ping").code == "AMBIGUOUS_SCHEME"
    new = doc.model_copy(update={"trigger_types": ["another"]})
    assert SchemeMatcher([old, new]).match("another").scheme == new
    assert resource_whitelist([old, doc], agent_tools={"a": ["t"]}) == ({"a"}, {"old", "t"})


@pytest.mark.parametrize("values", [[""], [" "], ["a", "a"]])
def test_invalid_trigger_types(values):
    with pytest.raises(ValueError):
        graph("", [], trigger_types=values)


def test_binding_closure_and_alias():
    doc = graph(
        "A",
        [edge("s", "S", "A"), edge("b", "A", "B"), edge("t", "B", "T"), edge("e", "T", "E")],
        extra=[
            {"kind": "agent", "node_id": "B", "agent_id": "a", "alias": "复审"},
            {"kind": "tool", "node_id": "T", "tool_id": "send"},
        ],
        enabled=True,
    )
    agents = {"a": AgentGovernanceMeta()}
    tools = {
        "format": ToolGovernanceMeta(allowed_callers=["a"]),
        "send": ToolGovernanceMeta(allowed_callers=["other"]),
    }
    opts = {
        "agent_contracts": {"a": contract(required_tools=["format"])},
        "tool_contracts": {"send": contract()},
    }
    plan = GraphCompiler(agents, tools, **opts).compile(doc)
    assert plan.required_agents == {"a"} and plan.required_tools == {"send", "format"}
    assert plan.agent_nodes == {"A": "a", "B": "a"} and plan.tool_nodes == {"T": "send"}
    assert resource_whitelist([doc], agent_tools={"a": ["format"]}) == ({"a"}, {"send", "format"})
    assert plan.nodes["B"].alias == "复审"
    doc.nodes.clear()
    assert len(plan.scheme.nodes) == 5
    doc = plan.scheme
    rejects(
        GraphCompiler({"a": AgentGovernanceMeta(lifecycle="resident")}, tools, **opts),
        doc,
        "RESIDENT_DUPLICATE",
    )
    rejects(
        GraphCompiler(agents, tools, agent_roles={"a": "interactive"}, **opts),
        doc,
        "INTERACTIVE_AGENT",
    )
    rejects(GraphCompiler(agents, tools), doc, "INVALID_CONTRACT")
    rejects(GraphCompiler(agents, {}, **opts), doc, "MISSING_TOOL")
    rejects(GraphCompiler({}, tools, **opts), doc, "MISSING_AGENT")
    tools["format"] = ToolGovernanceMeta(allowed_callers=["b"])
    rejects(GraphCompiler(agents, tools, **opts), doc, "CALLER_DENIED")
    tools["format"] = ToolGovernanceMeta(requires_capabilities=["convert"])
    rejects(GraphCompiler(agents, tools, **opts), doc, "ACTION_UNSUPPORTED")
    assert GraphCompiler(agents, tools, ["convert"], **opts).compile(doc)
    guard = WorkbenchValidator(
        agents, tools, Deployment(capabilities=["convert"]), set(), {}, **opts
    )
    assert any("tool_acl" in n for n in guard.notes(doc))
    assert not list(guard.issues([doc]))


def test_resident_and_infra():
    doc = graph("A", [edge("a", "S", "A"), edge("e", "A", "E")], infra_deps=["db"])
    agents = {"a": AgentGovernanceMeta(lifecycle="resident", capabilities_required=["gpu"])}
    kw = {"agent_contracts": {"a": contract()}}
    rejects(GraphCompiler(agents, {}, **kw), doc, "MISSING_SERVICE")
    rejects(GraphCompiler(agents, {}, services=["db"], **kw), doc, "ACTION_UNSUPPORTED")
    assert GraphCompiler(agents, {}, ["gpu"], ["db"], **kw).compile(doc).resident_nodes == {"A"}


def test_four_sources_nested_pointers():
    nested = {
        "type": "object",
        "fields": {
            "a/b": {"type": "array", "items": {"type": "object", "fields": {"~name": IMAGE}}}
        },
    }
    doc = graph(
        "AB",
        [
            edge("s", "S", "A"),
            edge("a", "A", "B"),
            edge(
                "e",
                "B",
                "E",
                {
                    "x": {"source": "edge", "field": "now"},
                    "file": output("A", pointer="/a~1b/0/~0name"),
                    "initial": {"source": "start", "field": "base", "pointer": "/0"},
                    "template": {"source": "constant", "value": "templates/report.json"},
                },
            ),
        ],
        start={"base": {"type": "array", "items": INT}},
        end={"x": NUM, "file": PATH, "initial": INT, "template": PATH},
    )
    plan = compiler(
        "AB", A=contract(outputs={"v": nested}), B=contract(outputs={"now": INT})
    ).compile(doc)
    assert PortRef(node="A", port="out") in plan.must_available["e"]
    assert pointer_tokens("/~01/~1/") == ("~1", "/", "")
    assert pointer_tokens("") == ()


@pytest.mark.parametrize(
    "source,pointer",
    [
        (STRING, ""),
        ({**IMAGE, "required": False}, ""),
        ({**PATH, "nullable": True}, ""),
        ({"type": "object", "fields": {"x": IMAGE}, "nullable": True}, "/x"),
        ({"type": "object", "fields": {"x": IMAGE}, "required": False}, "/x"),
        ({"type": "object"}, "/x"),
        ({"type": "array"}, "/0"),
        ({"type": "array", "items": IMAGE}, "/00"),
        ({"type": "array", "items": IMAGE}, "/-"),
        ({"type": "object", "fields": {"x": IMAGE}}, "x"),
        (IMAGE, "/~2"),
    ],
)
def test_bad_mapping_diagnostic(source, pointer):
    doc = graph(
        "A",
        [
            edge("s", "S", "A", {"f": {"source": "edge", "field": "v", "pointer": pointer}}),
            edge("e", "A", "E"),
        ],
        start={"v": source},
    )
    d = rejects(compiler("A", A=contract(fields={"f": PATH})), doc, "INVALID_MAPPING")
    assert (d.node_id, d.port, d.edge_id, d.field) == ("A", "in", "s", "f")
    assert "岗位A.in.f" in d.message


@pytest.mark.parametrize(
    "value,target",
    [(True, INT), ("   ", PATH), (1, PATH), ([""], {"type": "array", "items": IMAGE})],
)
def test_invalid_constant(value, target):
    doc = graph(
        "", [edge("e", "S", "E", {"v": {"source": "constant", "value": value}})], end={"v": target}
    )
    rejects(compiler(""), doc, "INVALID_MAPPING")


def test_missing_on_back_edge_and_unknown_fields():
    doc = graph(
        "AB",
        [
            edge("s", "S", "A", {"v": {"source": "constant", "value": 1}}),
            edge("ab", "A", "B"),
            edge("ba", "B", "A", {"wrong": {"source": "constant", "value": 1}}),
            edge("end", "A", "E"),
        ],
    )
    c = compiler("AB", A=contract(fields={"v": INT}))
    assert rejects(c, doc, "MISSING_REQUIRED").edge_id == "ba"
    rejects(c, doc, "UNKNOWN_TARGET_FIELD")


def test_zero_to_many_warning_and_independent_end():
    doc = graph(
        "ABC",
        [
            edge("a", "S", "A"),
            edge("b", "S", "B"),
            edge("c", "S", "C"),
            edge("ae", "A", "E"),
            edge("be", "B", "E"),
        ],
    )
    plan = compiler("ABC", A=contract("out", "stop")).compile(doc)
    assert len(plan.outgoing[PortRef(node="S", port="out")]) == 3
    assert plan.group_by_edge["ae"] != plan.group_by_edge["be"]
    assert {(d.node_id, d.port) for d in plan.warnings} == {("A", "stop"), ("C", "out")}
    rejects(compiler("A"), graph("A", [edge("a", "S", "A")]), "END_UNREACHABLE")
    rejects(compiler("A"), graph("A", [edge("e", "S", "E")]), "UNREACHABLE_NODE")
    rejects(
        compiler("A", A=contract("out", "skip", outcomes=[["skip"]])),
        graph("A", [edge("s", "S", "A"), edge("e", "A", "E")]),
        "END_UNREACHABLE",
    )


def diamond(*extra, outer=False):
    first = [edge("sf", "S", "F")] if outer else []
    anchor = "F" if outer else "S"
    return first + [
        edge("a", anchor, "A"),
        edge("b", anchor, "B"),
        edge("ad", "A", "D"),
        edge("bd", "B", "D"),
        edge("end", "D", "E"),
        *extra,
    ]


MEAL = join("meal", "D", "ad", "bd")


def test_start_anchor_and_producers():
    doc = graph("ABD", diamond(), joins=[MEAL])
    plan = compiler("ABD").compile(doc)
    group = plan.group_by_edge["ad"]
    assert group is plan.group_by_edge["bd"]
    assert group.fork_anchor == "S" and plan.forks["S"] == (group,)
    assert group.snapshot_owner == {"A": "ad", "B": "bd"}
    assert group.producers["ad"] == {PortRef(node=n, port="out") for n in "SA"}
    assert group.producer_entries["bd"] == {PortRef(node="B", port="in")}


def test_join_mapping_and_independent_required():
    edges = diamond()
    edges[2]["mapping"] = {"x": {"source": "edge", "field": "v"}}
    edges[3]["mapping"] = {"y": {"source": "edge", "field": "v"}}
    c = compiler(
        "ABD",
        A=contract(outputs={"v": INT}),
        B=contract(outputs={"v": INT}),
        D=contract(fields={"x": NUM, "y": INT}),
    )
    assert c.compile(graph("ABD", edges, joins=[MEAL]))
    rejects(c, graph("ABD", edges), "MISSING_REQUIRED")
    edges[3]["mapping"]["x"] = {"source": "constant", "value": 1}
    rejects(c, graph("ABD", edges, joins=[MEAL]), "DUPLICATE_MAPPING")


def test_local_loop_and_duplicate_delivery():
    doc = graph(
        "ABDX", diamond(edge("ax", "A", "X", port="again"), edge("xa", "X", "A")), joins=[MEAL]
    )
    plan = compiler("ABDX", A=contract("out", "again")).compile(doc)
    assert plan.group_by_edge["ad"].snapshot_owner["X"] == "ad"
    assert compiler(
        "ABDX", A=contract("out", "again", mode="any", outcomes=[["out"], ["again"]])
    ).compile(doc)
    rejects(
        compiler("ABDX", A=contract("out", "again", mode="any")), doc, "JOIN_MULTIPLE_DELIVERIES"
    )
    twice = graph("ABD", diamond(edge("a2", "S", "A")), joins=[MEAL])
    rejects(compiler("ABD"), twice, "JOIN_MULTIPLE_DELIVERIES")


def test_outer_loop_nesting_and_unstructured_crossings():
    outer = graph("FABD", diamond(edge("df", "D", "F"), outer=True), joins=[MEAL])
    assert compiler("FABD").compile(outer).group_by_edge["ad"].fork_anchor == "F"
    for bad, code in [
        (edge("af", "A", "F"), "JOIN_REENTRY"),
        (edge("ba", "B", "A"), "JOIN_CROSS_BRANCH"),
        (edge("sa", "S", "A"), "JOIN_CROSS_BRANCH"),
        (edge("da", "D", "A"), "JOIN_EXTERNAL_ENTRY"),
    ]:
        rejects(compiler("FABD"), graph("FABD", diamond(bad, outer=True), joins=[MEAL]), code)
    nested = [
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
        "ABXYID", nested, joins=[join("outer", "D", "id", "bd"), join("inner", "I", "xi", "yi")]
    )
    plan = compiler("ABXYID").compile(doc)
    assert plan.group_by_edge["id"].fork_anchor == "S"
    assert plan.group_by_edge["xi"].fork_anchor == "A"
    rejects(
        compiler("ABXYID"),
        graph("ABXYID", nested, joins=[doc.joins[0]]),
        "JOIN_MULTIPLE_DELIVERIES",
    )


def test_exclusive_fork_cannot_join():
    edges = diamond(outer=True)
    edges[2]["from_port"]["port"] = "other"
    doc = graph("FABD", edges, joins=[MEAL])
    rejects(compiler("FABD", F=contract("out", "other")), doc, "JOIN_IMPOSSIBLE")
    assert compiler("FABD", F=contract("out", "other", mode="any")).compile(doc)


def test_cross_step_or_vs_join():
    edges = diamond()
    edges[-1]["mapping"] = {"v": output("A")}
    c = compiler("ABD", A=contract(outputs={"v": INT}))
    doc = graph("ABD", edges, end={"v": INT})
    rejects(c, doc, "OUTPUT_NOT_AVAILABLE")
    plan = c.compile(graph("ABD", edges, end={"v": INT}, joins=[MEAL]))
    assert PortRef(node="A", port="out") in plan.must_available["end"]


def test_kill_reexecution_and_conditional_generation():
    doc = graph(
        "AB",
        [
            edge("s", "S", "A"),
            edge("loop", "A", "A", port="passed"),
            edge("other", "A", "B", port="rejected"),
            edge("e", "B", "E", {"x": output("A", "passed")}),
        ],
        end={"x": INT},
    )
    a = contract("passed", "rejected", outputs={"v": INT})
    a["entries"]["in"]["outcomes"] = [["passed"]]
    a["entries"]["again"] = {"exit_mode": "single"}
    doc.edges[1] = doc.edges[1].model_copy(update={"to_port": PortRef(node="A", port="again")})
    d = rejects(compiler("AB", A=a), doc, "OUTPUT_NOT_AVAILABLE")
    assert "岗位A.passed.v" in d.message
    a["entries"]["again"] = {"outcomes": [["passed", "rejected"], ["passed"]]}
    assert compiler("AB", A=a).compile(doc)


@pytest.mark.parametrize(
    "edges,joins,code",
    [
        ([edge("bad", "S", "S"), edge("e", "S", "E")], [], "UNKNOWN_PORT"),
        ([edge("bad", "E", "E"), edge("e", "S", "E")], [], "UNKNOWN_PORT"),
        ([edge("e", "S", "E"), edge("e", "S", "E")], [], "DUPLICATE_EDGE"),
        ([edge("a", "S", "E")], [join("x", "E", "a", "a")], "INVALID_JOIN_EDGE"),
        ([edge("a", "S", "E")], [join("x", "E", "a", "none")], "INVALID_JOIN_EDGE"),
        (
            [edge("a", "S", "E"), edge("b", "S", "E")],
            [join("g", "E", "a", "b"), join("h", "E", "a", "b")],
            "INVALID_JOIN_EDGE",
        ),
    ],
)
def test_malformed_connections(edges, joins, code):
    rejects(compiler(""), graph("", edges, joins=joins), code)


def test_boundary_and_join_target_validation():
    rejects(
        compiler(""), graph("", [], extra=[{"kind": "start", "node_id": "new"}]), "BOUNDARY_COUNT"
    )
    rejects(compiler(""), graph("", [], extra=[{"kind": "end", "node_id": "E"}]), "DUPLICATE_NODE")
    rejects(
        compiler("ABD"),
        graph("ABD", diamond(), joins=[join("bad", "D", "ad", "end")]),
        "INVALID_JOIN_EDGE",
    )
    plan = compiler("").compile(
        graph("", [edge("a", "S", "E"), edge("b", "S", "E")], joins=[join("direct", "E", "a", "b")])
    )
    assert plan.group_by_edge["a"].producer_edges == {"a": {"a"}, "b": {"b"}}


def test_multi_entry_or_and_output_availability():
    # Entry "direct" never emits the "resume" port, hence cannot invalidate A.out on that exit.
    b = contract("resume", "skip", outcomes=[["resume"]])
    b["entries"]["direct"] = {"outcomes": [["skip"]]}
    doc = graph(
        "AB",
        [
            edge("a", "S", "A"),
            edge("b", "A", "B"),
            edge("d", "S", "B", entry="direct"),
            edge("e", "B", "E", {"x": output("A")}, port="resume"),
        ],
        end={"x": NUM},
    )
    a = contract(outputs={"v": INT})
    plan = compiler("AB", A=a, B=b).compile(doc)
    assert PortRef(node="A", port="out") in plan.must_available["e"]
    b["entries"]["direct"] = {}
    rejects(compiler("AB", A=a, B=b), doc, "OUTPUT_NOT_AVAILABLE")


def test_two_parallel_outputs_and_partial_side_path():
    edges = diamond(outer=True)
    edges[2]["from_port"]["port"] = "right"
    edges.extend([edge("side", "F", "C"), edge("note", "C", "C")])
    c = compiler("FABCD", F=contract("out", "right", mode="any"))
    doc = graph("FABCD", edges, joins=[MEAL])
    plan = c.compile(doc)
    g = plan.group_by_edge["ad"]
    assert g.producer_edges == {"ad": {"a", "ad"}, "bd": {"b", "bd"}}
    assert g.producers["bd"] == {PortRef(node="F", port="right"), PortRef(node="B", port="out")}
    assert any(w.code == "NO_END_PATH" and w.node_id == "C" for w in plan.warnings)


def test_no_fork_reentry_through_wrong_input_of_target():
    edges = diamond(edge("early", "A", "D", entry="alternate"), edge("back", "D", "F"), outer=True)
    d = contract()
    d["entries"]["alternate"] = {}
    rejects(compiler("FABD", D=d), graph("FABD", edges, joins=[MEAL]), "JOIN_REENTRY")


def test_second_lap_join_cannot_resurrect_sibling_snapshot():
    # The first fork activates A.first. Only after D.first can the graph reach
    # F.next and A.again. B then still carries A.old, killed on the A branch.
    f = contract("out", "next", outcomes=[["out"]])
    f["entries"]["again"] = {"outcomes": [["next"]]}
    a = contract("old", "new", outputs={"v": INT}, outcomes=[["old"]])
    a["entries"]["again"] = {"outcomes": [["new"]]}
    # Both alternatives merge before the outer slot. B never executes A.
    edges = [
        edge("sf", "S", "F"),
        edge("fa", "F", "A"),
        edge("next", "F", "A", port="next", entry="again"),
        edge("fb", "F", "B"),
        edge("fb2", "F", "B", port="next"),
        edge("am", "A", "M", port="old"),
        edge("am2", "A", "M", port="new"),
        edge("ad", "M", "D"),
        edge("bd", "B", "D"),
        edge("df", "D", "F", entry="again"),
        edge("e", "D", "E", {"x": output("A", "old")}),
    ]
    doc = graph("FABMD", edges, joins=[MEAL], end={"x": INT})
    rejects(compiler("FABMD", F=f, A=a), doc, "OUTPUT_NOT_AVAILABLE")


@pytest.mark.parametrize("source", ["edge", "start", "output"])
def test_plain_strings_are_not_files(source):
    mapping = {"source": source, "field": "v"}
    if source == "output":
        mapping.update(node="A", port="out")
    doc = graph(
        "A",
        [edge("s", "S", "A"), edge("e", "A", "E", {"x": mapping})],
        start={"v": STRING},
        end={"x": PATH},
    )
    rejects(compiler("A", A=contract(outputs={"v": STRING})), doc, "INVALID_MAPPING")


async def test_v2_workbench_routes(tmp_path, monkeypatch):
    from app.api.deps import require_login

    monkeypatch.setattr(settings.runtime, "mode", "workbench")
    monkeypatch.setattr(settings.runtime, "release_root", tmp_path / "release")
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    root = user_paths.user_home()
    for space, rid, value in [
        ("agents", "a", contract(required_tools=["send"])),
        ("tools", "send", contract()),
    ]:
        dest = root / space / "registry.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(
                [
                    {
                        "id": rid,
                        "owner": user_paths.current_uid(),
                        "role": "task",
                        "contract": value,
                        "governance": {},
                    }
                ]
            )
        )
    app = FastAPI()
    app.include_router(scheme_routes.router, prefix="/api/schemes")

    async def login():
        return None

    app.dependency_overrides[require_login] = login
    doc = graph(
        "A",
        [edge("s", "S", "A"), edge("t", "A", "T"), edge("end", "T", "E")],
        extra=[{"kind": "tool", "node_id": "T", "tool_id": "send"}],
        start={"x": STRING},
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/schemes", json=doc.model_dump())
        assert response.status_code == 200, response.text
        assert parse_scheme(response.json()) == doc
        assert (await client.post("/api/schemes/v2/enable")).json()["enabled"]
        row = (await client.get("/api/schemes")).json()["schemes"][0]
        assert row["schema_version"] == 2 and row["node_count"] == 4
        assert row["validation"]["valid"]
        invalid = doc.model_dump()
        invalid["edges"][0]["to_port"]["port"] = "missing"
        report = (await client.post("/api/schemes/v2/validate", json=invalid)).json()
        assert report["diagnostics"][0]["code"] == "UNKNOWN_PORT"
        invalid["enabled"] = True
        assert (await client.put("/api/schemes/v2", json=invalid)).status_code == 422
        assert (await client.get("/api/schemes/v2")).json()["enabled"]
        assert (await client.post("/api/schemes/v2/disable")).status_code == 200
        invalid["enabled"] = False
        assert (await client.put("/api/schemes/v2", json=invalid)).is_success
        assert (await client.post("/api/schemes/v2/enable")).status_code == 422
        assert (
            await client.post(
                "/api/schemes", json={"schema_version": 1, **v1().model_dump(), "enabled": False}
            )
        ).is_success
        assert (
            await client.post("/api/schemes", json={**invalid, "schema_version": 4})
        ).status_code == 422
