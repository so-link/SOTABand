"""P0 contract, Markdown, registry and single-tool integration tests."""

import json
import logging

import pytest
import yaml
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.api.routes import agent_routes as agents
from app.api.routes import tool_routes as tools
from config.settings import settings
from core import user_paths
from core.resource import governance as gov
from core.resource.contract import (
    EntryPortSpec,
    FieldSpec,
    ResourceContract,
    is_field_compatible,
    validate_payload,
)
from core.resource.versioning import VersionStore

SIMPLE = {"entries": {"start": {}}, "exits": {"done": {}}}
PORTS = """---
title: hello
governance:
  side_effect: none
# don't stop here
  concurrency_limit: 3
# contract starts here
contract:
  version: 2
  protocol_mode: ports
  entries:
    yes:
      fields: {on: {type: integer}}
    no:
      exit_mode: single
      outcomes: [[off]]
      fields: {on: {type: integer}}
# still inside the contract
  exits:
    on: {fields: {yes: {type: number}}}
    off: {fields: {no: {type: boolean}}}
extra: {hello: world}
---
# body
"""
CODE = """def execute(*, entry_port, on):
    outputs = {'off': {'no': False}}
    if entry_port == 'yes' or on < 0:
        outputs['on'] = {'yes': on if on else True}
    return {'status': 'success', 'port_outputs': outputs}
"""


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.runtime, "mode", "workbench")
    monkeypatch.setattr(settings.runtime, "release_root", tmp_path / "release")
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    monkeypatch.setenv("SOTABAND_HOME", str(tmp_path))
    token = user_paths.set_exec_uid("1000")
    try:
        yield user_paths.user_home()
    finally:
        user_paths.reset_exec_uid(token)


def test_frontmatter_round_trip():
    data = gov.normalize({"raw_md": PORTS}, gov.ToolGovernanceMeta)
    assert data["governance"]["concurrency_limit"] == 3
    assert data["governance"]["side_effect"] == "none"
    assert set(data["contract"]["entries"]) == {"yes", "no"}
    assert set(data["contract"]["exits"]) == {"on", "off"}
    assert "yes" in data["contract"]["exits"]["on"]["fields"]
    updated = gov.spec_updates(
        data["raw_md"],
        {"execution_mode": "worker"},
        gov.ToolGovernanceMeta,
        previous=data["governance"],
    )
    assert updated["raw_md"].endswith(PORTS[PORTS.index("# contract starts") :])
    assert gov.frontmatter(updated["raw_md"])["extra"] == {"hello": "world"}
    assert updated["contract"] == data["contract"]
    assert yaml.safe_load("yes") is True
    assert gov.frontmatter("---\ncontract: {y: n, yes: true, off: false}\n---")["contract"] == {
        "y": "n",
        "yes": True,
        "off": False,
    }


@pytest.mark.parametrize(
    "patch",
    [
        {"version": 1},
        {"entries": {}},
        {"exits": {}},
        {"exits": {"": {}}},
        {"entries": {"bad name": {}}},
        {"entries": {"a": {"outcomes": []}}},
        {"entries": {"a": {"outcomes": [["missing"]]}}},
        {"entries": {"a": {"outcomes": [[]]}}},
        {"entries": {"a": {"outcomes": [["done", "done"]]}}},
        {"entries": {"a": {"outcomes": [["done"], ["done"]]}}},
        {
            "entries": {"a": {"exit_mode": "single", "outcomes": [["x", "y"]]}},
            "exits": {"x": {}, "y": {}},
        },
    ],
)
def test_malformed_contract(patch):
    with pytest.raises(ValueError):
        ResourceContract.parse({**SIMPLE, **patch}, "agent")


def test_modes_and_kind():
    raw = {**SIMPLE, "exits": {"a": {}, "b": {}}}
    for invalid in [
        raw,
        {**SIMPLE, "entries": {"a": {}, "b": {}}},
        {**SIMPLE, "required_tools": []},
    ]:
        with pytest.raises(ValueError):
            ResourceContract.parse(invalid, "tool")
    with pytest.raises(ValueError):
        ResourceContract.parse({**SIMPLE, "protocol_mode": "simple"}, "agent")
    contract = ResourceContract.parse(raw, "agent")
    contract.validate_outputs("start", {"a": {}, "b": {}})
    contract.validate_outputs("start", {"a": {}})
    with pytest.raises(ValueError):
        contract.validate_outputs("start", {})
    raw["entries"] = {"start": {"outcomes": [["b", "a"]]}}
    contract = ResourceContract.parse(raw, "agent")
    contract.validate_outputs("start", {"a": {}, "b": {}})
    with pytest.raises(ValueError, match="outcomes"):
        contract.validate_outputs("start", {"a": {}})
    single = ResourceContract.parse(gov.frontmatter(PORTS)["contract"], "tool")
    with pytest.raises(ValueError, match="single"):
        single.validate_outputs("no", {"on": {"yes": 1}, "off": {"no": False}})


@pytest.mark.parametrize(
    "kind,bad",
    [
        ("integer", True),
        ("integer", 1.0),
        ("number", False),
        ("number", float("nan")),
        ("number", float("inf")),
        ("number", -float("inf")),
        ("string", None),
        ("boolean", 0),
        ("object", []),
        ("array", {}),
        ("null", "null"),
    ],
)
def test_strict_json(kind, bad):
    port = EntryPortSpec(
        fields={
            "rows": {
                "type": "array",
                "items": {"type": "object", "fields": {"value": {"type": kind}}},
            }
        }
    )
    with pytest.raises(ValueError, match=r"rows\[0\]\.value"):
        validate_payload(port, {"rows": [{"value": bad}]})
    with pytest.raises(ValueError, match=r"rows\[0\]\.value"):
        validate_payload(port, {"rows": [{}]})


def test_defaults_and_nullable():
    port = EntryPortSpec(
        fields={
            "x": {"type": "number", "nullable": True},
            "y": {"type": "string", "required": False, "default": "a"},
        }
    )
    for x in [None, 2, 1.5]:
        validate_payload(port, {"x": x})
    with pytest.raises(ValueError, match="missing"):
        validate_payload(port, {})
    with pytest.raises(ValueError):
        FieldSpec(type="integer", default=True)
    with pytest.raises(ValueError):
        FieldSpec(type="object", semantic="file_path")
    with pytest.raises(ValueError, match="extra"):
        validate_payload(port, {"x": 0, "extra": [float("inf")]})
    assert gov.frontmatter("---\ncontract: {type: null}\n---")["contract"]["type"] == "null"


def test_compatibility():
    def string(semantic=None, **kw):
        return FieldSpec(type="string", semantic=semantic, **kw)

    for kind in ("image_path", "audio_path", "video_path", "file_path"):
        assert is_field_compatible(string(kind), string("file_path"))[0]
        assert is_field_compatible(string(kind), string())[0]
        assert not is_field_compatible(string(), string(kind))[0]
    assert not is_field_compatible(string("image_path"), string("audio_path"))[0]
    assert not is_field_compatible(string("file_path"), string("video_path"))[0]
    assert not is_field_compatible(string(required=False), string())[0]
    assert not is_field_compatible(string(nullable=True), string())[0]
    assert is_field_compatible(FieldSpec(type="integer"), FieldSpec(type="number"))[0]
    assert not is_field_compatible(FieldSpec(type="number"), FieldSpec(type="integer"))[0]
    assert not is_field_compatible(
        FieldSpec(type="array", items=string()), FieldSpec(type="array", items=string("image_path"))
    )[0]
    assert not is_field_compatible(
        FieldSpec(type="object"), FieldSpec(type="object", fields={"x": string()})
    )[0]


def assert_synced(root, kind, rid, contract):
    folder = root / (kind + "s")
    md = (folder / "definitions" / f"{rid}.md").read_bytes()
    assert (folder / "implementations" / rid / "spec.md").read_bytes() == md
    assert gov.frontmatter(md.decode())["contract"] == contract
    entries = json.loads((folder / "registry.json").read_text())
    row = next(e for e in entries if e["id"] == rid)
    assert row["contract"] == {"version": 2, **contract}
    if kind == "agent":
        assert row["tools"] == contract["required_tools"]


@pytest.mark.parametrize("kind", ["agent", "tool"])
async def test_three_copies_save_code_snapshot_and_rollback(workspace, kind):
    rid = "example"
    if kind == "agent":
        routes, save, rollback = agents, agents.save_agent_spec, agents.rollback_agent_version
        initial = {**SIMPLE, "required_tools": ["first"]}
        await agents.register_agent(
            agents.RegisterAgentRequest(
                agent_id=rid, spec_md="# doc", contract=initial, code="class Demo: pass"
            )
        )
    else:
        routes, save, rollback = tools, tools.save_spec, tools.rollback_tool_version
        initial = {**SIMPLE, "protocol_mode": "simple"}
        await tools.register_tool(
            tools.RegisterToolRequest(tool_id=rid, spec_md="# doc", contract=initial, code=CODE)
        )
    assert_synced(workspace, kind, rid, initial)
    impl = routes.registry._get_impl_dir() / rid
    store = VersionStore(impl, kind + ".py")
    original = (impl / "spec.md").read_text()
    key = "first" if kind == "agent" else "done"
    changed = original.replace(key, "second")
    await save(rid, routes.SaveSpecRequest(spec_md=changed))
    assert_synced(workspace, kind, rid, gov.frontmatter(changed)["contract"])
    assert store.read_spec(1) == original
    assert store.snapshot("spec-only", "me")["seq"] == 2
    assert store.snapshot("same", "me") is None
    master = workspace / (kind + "s") / "definitions" / f"{rid}.md"
    edited = changed.replace("second", "third")
    master.write_text(edited)
    if kind == "agent":
        await agents.save_agent_code(rid, agents.SaveCodeRequest(code="class Changed: pass"))
    else:
        await tools.save_code(rid, {"code": CODE + "\n# v2"})
    assert_synced(workspace, kind, rid, gov.frontmatter(edited)["contract"])
    await rollback(rid, 1)
    assert_synced(workspace, kind, rid, initial)
    assert master.read_text() == original
    with pytest.raises(HTTPException) as exc:
        await save(rid, routes.SaveSpecRequest(spec_md="---\ncontract: {}\n---\n"))
    assert exc.value.status_code == 422
    assert_synced(workspace, kind, rid, initial)
    await save(rid, routes.SaveSpecRequest(spec_md="", governance={"uses_llm": False}))
    assert_synced(workspace, kind, rid, initial)
    assert gov.frontmatter(master.read_text())["governance"]["uses_llm"] is False


async def test_interactive_and_invalid_registration(workspace, caplog):
    with pytest.raises(HTTPException) as exc:
        await agents.register_agent(
            agents.RegisterAgentRequest(
                agent_id="chat", role="interactive", spec_md="# chat", contract=SIMPLE
            )
        )
    assert exc.value.status_code == 422
    await agents.registry.register({"id": "chat", "role": "interactive", "visibility": "private"})
    with pytest.raises(HTTPException):
        await agents.save_agent_spec(
            "chat", agents.SaveSpecRequest(spec_md="# doc", contract=SIMPLE)
        )
    for bad in ("contract:", "contract: [", "contract: {}", "contract: {}\ncontract: {}"):
        with pytest.raises(HTTPException) as exc:
            await tools.register_tool(
                tools.RegisterToolRequest(tool_id="bad", spec_md=f"---\n{bad}\n---", code=CODE)
            )
        assert exc.value.status_code == 422
    with caplog.at_level(logging.WARNING):
        rows = gov.visible_entries(
            [{"id": "bad", "contract": {}}, {"id": "old"}], gov.ToolGovernanceMeta
        )
    assert len(rows) == 2 and "contract" not in rows[0] and "bad" in caplog.text


async def test_ports_real_subprocess_and_sse(workspace):
    await tools.register_tool(
        tools.RegisterToolRequest(tool_id="switcher", spec_md=PORTS, code=CODE)
    )
    app = FastAPI()
    app.include_router(tools.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = tools.router.prefix + "/switcher/execute"
        response = await client.post(url, json={"entry_port": "yes", "params": {"on": 2}})
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert result.get("port_outputs") == {"off": {"no": False}, "on": {"yes": 2}}, result
        for body in (
            {"params": {"on": 2}},
            {"entry_port": "yes", "params": {"on": True}},
            {"entry_port": "bad"},
            {"entry_port": "no", "params": {"on": 2, "entry_port": "yes"}},
        ):
            assert (await client.post(url, json=body)).status_code == 422
        bad = await client.post(url, json={"entry_port": "yes", "params": {"on": 0}})
        assert bad.json()["result"]["code"] == "OUTPUT_CONTRACT_VIOLATION"
        assert "exits.on.yes" in bad.json()["result"]["message"]
        for number, success in ((2, True), (-1, False)):
            stream = await client.post(
                tools.router.prefix + "/test",
                data={
                    "spec_md": PORTS,
                    "tool_id": "switcher",
                    "code": CODE,
                    "entry_port": "no",
                    "test_input_json": json.dumps({"on": number}),
                },
            )
            assert stream.status_code == 200, stream.text
            data = json.loads(
                next(line[6:] for line in stream.text.splitlines() if line.startswith("data: "))
            )
            assert data["success"] is success, data
            out = json.loads(data["stdout"])
            if success:
                assert out["port_outputs"] == {"off": {"no": False}}
            else:
                assert out["code"] == "OUTPUT_CONTRACT_VIOLATION"


@pytest.mark.parametrize("contract", [None, SIMPLE])
async def test_legacy_and_simple_unchanged(workspace, contract):
    code = "def execute(**params): return {'status': 'success', 'data': {'outputs': params}}"
    await tools.registry.register(
        {"id": "plain", "raw_md": "# body", "code": code, "contract": contract}
    )
    response = await tools.execute_tool("plain", tools.ExecuteToolRequest(params={"x": 1}))
    assert response["result"]["data"] == {"outputs": {"x": 1}}


@pytest.mark.parametrize("kind", ["agent", "tool"])
async def test_fork_and_sync_spec_pair(workspace, kind):
    rid = "public-doc"
    if kind == "agent":
        routes, fork, sync, request = (
            agents,
            agents.fork_agent,
            agents.agent_fork_sync,
            agents.AgentForkSyncRequest,
        )
        initial = {**SIMPLE, "required_tools": ["first"]}
        changed = {**initial, "required_tools": ["new"]}
    else:
        routes, fork, sync, request = (
            tools,
            tools.fork_tool,
            tools.tool_fork_sync,
            tools.ForkSyncRequest,
        )
        initial = {**SIMPLE, "protocol_mode": "simple"}
        changed = {**initial, "exits": {"new": {}}}

    async def upload(contract):
        token = user_paths.set_exec_uid(user_paths.SYSTEM_UID)
        try:
            await routes.registry.register(
                {
                    "id": rid,
                    "raw_md": gov.with_contract("# title", contract),
                    "code": CODE,
                    "visibility": "public",
                }
            )
        finally:
            user_paths.reset_exec_uid(token)

    await upload(initial)
    await fork(rid)
    assert_synced(workspace, kind, rid, initial)
    await upload(changed)
    runtime = f"{kind}s/implementations/{rid}/spec.md"
    report = await sync(rid, request(files=[runtime]))
    assert runtime in report["synced"], report
    assert_synced(workspace, kind, rid, changed)
    await upload(initial)
    master = workspace / (kind + "s") / "definitions" / f"{rid}.md"
    local = master.read_text() + "\n# local edits"
    master.write_text(local)
    report = await sync(rid, request(files=[runtime]))
    assert report["conflicts"] and not report["synced"]
    assert master.read_text() == local
    await sync(rid, request(files=[runtime], force=True))
    assert_synced(workspace, kind, rid, initial)


async def test_legacy_snapshot_and_contract_removal(workspace):
    rid = "legacy"
    await tools.registry.register({"id": rid, "code": CODE})
    impl = tools.registry._get_impl_dir() / rid
    store = VersionStore(impl)
    old = store.snapshot("legacy", "author")
    assert store.read_spec(old["seq"]) is None
    await tools.save_spec(rid, tools.SaveSpecRequest(spec_md=PORTS))
    await tools.rollback_tool_version(rid, old["seq"])
    assert_synced(workspace, "tool", rid, gov.frontmatter(PORTS)["contract"])
    await tools.save_spec(rid, tools.SaveSpecRequest(spec_md="# V1 again", resync_params=False))
    assert not (await tools.registry.get(rid)).get("contract")
    assert "contract:" not in (impl / "spec.md").read_text()


async def test_contract_only_patch_and_index_failure(workspace, monkeypatch):
    rid = "content"
    initial = {**SIMPLE, "required_tools": ["read"]}
    await agents.registry.register(
        {
            "id": rid,
            "visibility": "private",
            "role": "web-service",
            "raw_md": "# keep body",
            "contract": initial,
        }
    )
    next_contract = {**SIMPLE, "required_tools": ["write"]}
    await agents.save_agent_spec(rid, agents.SaveSpecRequest(contract=next_contract))
    assert_synced(workspace, "agent", rid, next_contract)
    master = workspace / "agents" / "definitions" / "content.md"
    assert master.read_text().endswith("# keep body")

    def fail(*args):
        raise OSError("index unavailable")

    monkeypatch.setattr(agents.registry, "_write_scope", fail)
    with pytest.raises(OSError, match="index unavailable"):
        await agents.registry.update(rid, {"contract": initial})
    assert_synced(workspace, "agent", rid, next_contract)


@pytest.mark.parametrize(
    "broken", ["---\ncontract: {}\n", "---\ncontract: [\n---\n", "---\ncontract: null\n---\n"]
)
async def test_governance_changes_cannot_hide_bad_contract(workspace, broken):
    await tools.registry.register({"id": "switcher", "raw_md": PORTS, "code": CODE})
    with pytest.raises(HTTPException) as exc:
        await tools.save_spec(
            "switcher", tools.SaveSpecRequest(spec_md=broken, governance={"uses_llm": True})
        )
    assert exc.value.status_code == 422
    assert_synced(workspace, "tool", "switcher", gov.frontmatter(PORTS)["contract"])


def test_single_entry_ports_and_unknown_outputs():
    contract = ResourceContract.parse({**SIMPLE, "protocol_mode": "ports"}, "tool")
    assert contract.tool_params(None, {}) == {"entry_port": "start"}
    with pytest.raises(ValueError, match="unknown exit"):
        contract.validate_outputs("start", {"other": {}})
    with pytest.raises(ValueError, match="port_outputs"):
        contract.validate_outputs("start", None)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_block_scalar_before_contract_keeps_separator(newline):
    md = """---
governance:
  allowed_callers:
    - |-
      example
contract:
  entries: {go: {}}
  exits: {done: {}}
---
# keep""".replace("\n", newline)
    normalized = gov.normalize({"raw_md": md}, gov.ToolGovernanceMeta)
    assert normalized["raw_md"].endswith(md[md.index(newline + "contract:"):])
    assert gov.frontmatter(normalized["raw_md"])["governance"]["allowed_callers"] == ["example"]


def test_recursive_governance_does_not_hang_repair():
    with pytest.raises(ValueError, match="recursive"):
        gov.spec_updates("---\ngovernance: &self\n  loop: *self\n---", {}, gov.ToolGovernanceMeta)
