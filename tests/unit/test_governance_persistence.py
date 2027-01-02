"""旧文档、表格编辑和代码反推不得覆盖已保存的治理值。"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.routes import agent_routes, tool_routes
from config.settings import settings
from core.resource import governance, paths, seed_catalog
from core.resource.governance import AgentGovernanceMeta, ToolGovernanceMeta
from core.runtime.release import LocalWorkspaceReleaseLoader
from tests.platform_base.mocks.release import Workspace

STALE = "---\ngovernance: {}\n---\n# original"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.runtime, "mode", "workbench")
    monkeypatch.setattr(paths, "resource_roots", lambda: [tmp_path])
    monkeypatch.setattr(paths, "private_root", lambda: tmp_path)
    # 隔离出厂种子目录：本测试只验证工作区 registry 的治理降级读取
    monkeypatch.setattr(seed_catalog, "SEED_ROOT", tmp_path / "_empty_seed")
    return tmp_path


@pytest.mark.parametrize(
    ("routes", "meta"),
    [(agent_routes, {"lifecycle": "resident"}), (tool_routes, {"execution_mode": "worker"})],
)
async def test_governance_only_then_regenerate(workspace, monkeypatch, routes, meta):
    agent = routes is agent_routes
    save = routes.save_agent_spec if agent else routes.save_spec
    rid = "roundtrip"
    await routes.registry.register({"id": rid, "raw_md": STALE, "visibility": "private"})
    if agent:
        path = routes.registry._get_spec_dir() / f"{rid}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(STALE, encoding="utf8")
    else:
        path = routes._write_def_text(rid, ".md", STALE)
    with pytest.raises(HTTPException) as exc:
        await save(rid, routes.SaveSpecRequest(spec_md=" "))
    assert exc.value.status_code == 400
    await save(rid, routes.SaveSpecRequest(spec_md="", governance=meta))
    assert path.read_text(encoding="utf8") == STALE
    entry = await routes.registry.get(rid)
    saved = entry["governance"]
    assert meta.items() <= saved.items()
    updated = STALE.replace("original", "updated")
    if agent:
        monkeypatch.setattr(routes.llm, "chat", AsyncMock(return_value=updated))
        await routes.sync_spec_from_code(
            rid, routes.SyncSpecRequest(agent_id=rid, code="pass", current_spec=STALE)
        )
    else:
        await routes._save_spec_deterministic(rid, updated, entry)
    assert (await routes.registry.get(rid))["governance"] == saved
    doc = path.read_text(encoding="utf8")
    assert "# updated" in doc and next(iter(meta.values())) in doc
    kwargs = {} if agent else {"resync_params": False}
    await save(rid, routes.SaveSpecRequest(spec_md=STALE, **kwargs))
    assert (await routes.registry.get(rid))["governance"] == saved


RESOURCES = [
    ("agent", agent_routes, AgentGovernanceMeta),
    ("tool", tool_routes, ToolGovernanceMeta),
]


@pytest.mark.parametrize(
    "model,old",
    [
        (AgentGovernanceMeta, {"decision_mode": "hybrid", "state_isolation": "stateful_resident"}),
        (ToolGovernanceMeta, {"allowed_callers": ["a"], "max_debug_rounds": 3,
                              "side_effect": "none", "retry_policy": "before_dispatch"}),
    ],
)
def test_partial_updates_preserve_latent_controls(model, old):
    prior = model(**old, trust_level="trusted_boundary").model_dump()
    assert prior["uses_llm"] is None
    patch = model(uses_llm=False)
    expected = {**prior, "uses_llm": False}
    updates = governance.spec_updates(STALE, patch, model, previous=prior)
    assert updates["governance"] == expected
    assert yaml.safe_load(updates["raw_md"].split("---")[1])["governance"] == expected
    assert governance.registration(STALE, patch, model, {"governance": prior}) == updates
    assert governance.registration(STALE, None, model, updates)["governance"] == expected
    cleared = governance.spec_updates(STALE, model(uses_llm=None), model, previous=expected)
    assert cleared["governance"] == prior


def test_partial_retry_policy_uses_existing_side_effect():
    patch = tool_routes.SaveSpecRequest(spec_md="", governance={"retry_policy": "before_dispatch"})
    for effect, expected in [("none", "before_dispatch"), ("unknown", "never")]:
        saved = governance.spec_updates("", patch.governance, ToolGovernanceMeta, previous={"side_effect": effect})
        assert saved["governance"]["retry_policy"] == expected


BROKEN = "---\ntitle: sample\ngovernance: [\n---\n# original"
OBSOLETE = "---\ntitle: sample\ngovernance:\n  obsolete_field: true\n---\n# original"


@pytest.mark.parametrize("kind,routes,model", RESOURCES)
def test_only_bad_rows_fall_back(workspace, caplog, kind, routes, model):
    registry = workspace / f"{kind}s" / "registry.json"
    registry.parent.mkdir()
    rows = [
        {"id": "unknown", "governance": {"trust_level": "trusted_boundary", "obsolete_field": 1}},
        {"id": "good", "governance": {"trust_level": "trusted_boundary"}},
        {"id": "enum", "governance": {"trust_level": "legacy_scope"}, "raw_md": STALE},
        {"id": "header", "raw_md": OBSOLETE},
        {"id": "syntax", "raw_md": BROKEN},
        {"id": "malformed", "raw_md": STALE.replace(": {}", ":{field: value}")},
    ]
    original = json.dumps(rows)
    registry.write_text(original)
    with caplog.at_level(logging.WARNING, logger=governance.__name__):
        entries = routes.registry._read()
    assert registry.read_text() == original
    assert [e["id"] for e in entries] == [r["id"] for r in rows]
    warnings = [r.message for r in caplog.records if r.name == governance.__name__]
    assert len(warnings) == 5
    assert "ValidationError" in warnings[0] and "Error" in warnings[-1]
    for entry in entries:
        if entry["id"] == "good":
            assert entry["governance"]["trust_level"] == "trusted_boundary"
            continue
        assert any(entry["id"] in message for message in warnings)
        if entry["id"] == "unknown":
            assert entry["governance"]["trust_level"] == "trusted_boundary"
            continue
        assert entry["governance"] == model().model_dump()
        if "raw_md" in entry:
            assert entry["raw_md"].endswith("# original")
            assert yaml.safe_load(entry["raw_md"].split("---")[1])["governance"] == model().model_dump()


@pytest.mark.parametrize("kind,routes,model", RESOURCES)
@pytest.mark.parametrize("sync", [False, True])
async def test_edit_repairs_disk_spec(workspace, monkeypatch, kind, routes, model, sync):
    rid = "sample"
    root = workspace / f"{kind}s"
    path = root / "definitions" / f"{rid}.md"
    impl = root / "implementations" / rid
    path.parent.mkdir(parents=True)
    impl.mkdir(parents=True)
    (impl / f"{kind}.py").write_text("pass")
    old = BROKEN if sync else OBSOLETE
    path.write_text(old)
    (impl / "spec.md").write_text(old)
    registry = root / "registry.json"
    row = {"id": rid, "visibility": "public", "governance": {"obsolete_field": True}}
    registry.write_text(json.dumps([row]))
    detail = await (routes.get_agent(rid) if kind == "agent" else routes.get_tool(rid))
    assert detail["governance"] == model().model_dump()
    edited = detail["spec_md"].replace("# original", "# edited")
    if sync:
        monkeypatch.setattr(routes.llm, "chat", AsyncMock(return_value=edited))
        req = routes.SyncSpecRequest(**{f"{kind}_id": rid}, code="pass", current_spec=old)
        result = await routes.sync_spec_from_code(rid, req)
        assert result["spec_md"] == path.read_text()
    elif kind == "agent":
        await routes.save_agent_spec(rid, routes.SaveSpecRequest(spec_md=edited))
    else:
        await routes.save_spec(rid, routes.SaveSpecRequest(spec_md=edited, resync_params=False))
    (saved,) = json.loads(registry.read_text())
    assert saved["governance"] == model().model_dump()
    assert saved["raw_md"] == path.read_text() == (impl / "spec.md").read_text()
    _, header, body = saved["raw_md"].split("---")
    assert yaml.safe_load(header) == {"title": "sample", "governance": model().model_dump()}
    assert body.strip() == "# edited"


@pytest.mark.parametrize("kind,routes,model", RESOURCES)
async def test_governance_only_repairs_embedded_header(workspace, kind, routes, model):
    registry = workspace / f"{kind}s" / "registry.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps([{"id": "sample", "visibility": "public", "raw_md": BROKEN}]))
    save = routes.save_agent_spec if kind == "agent" else routes.save_spec
    meta = {"lifecycle": "resident"} if kind == "agent" else {"execution_mode": "worker"}
    await save("sample", routes.SaveSpecRequest(spec_md="", governance=meta))
    (saved,) = json.loads(registry.read_text())
    assert saved["governance"] == model(**meta).model_dump()
    assert yaml.safe_load(saved["raw_md"].split("---")[1])["governance"] == saved["governance"]
    assert (await routes.registry.get("sample"))["governance"] == saved["governance"]


@pytest.mark.parametrize("kind,routes,model", RESOURCES)
async def test_invalid_writes_are_rejected(workspace, kind, routes, model):
    invalid = {"obsolete_field": 1}
    with pytest.raises(ValidationError):
        routes.SaveSpecRequest(spec_md=STALE, governance=invalid)
    for data in ({"governance": invalid}, {"raw_md": OBSOLETE, "governance": {}}):
        with pytest.raises(ValidationError):
            governance.normalize(data, model)
        with pytest.raises(ValidationError):
            governance.registration(data.get("raw_md", ""), data["governance"], model)
        with pytest.raises(ValidationError):
            await routes.registry.register({"id": "sample", "visibility": "private", **data})
        with pytest.raises(ValidationError):
            await routes.registry.update("sample", data)
    assert not (workspace / f"{kind}s" / "registry.json").exists()


@pytest.mark.parametrize("mode", ["onboard", "workbench"])
def test_scoped_reads_are_strict(monkeypatch, mode):
    scope = {"agents": ["sample"]}
    monkeypatch.setattr(settings.runtime, "mode", mode)
    monkeypatch.setenv("SOTABAND_RESOURCE_SCOPE", json.dumps(scope))
    previous = governance.active_release()
    governance.set_active_release(SimpleNamespace(scope=scope) if mode == "workbench" else None)
    try:
        for data, error in [
            ({"governance": {"trust_level": "legacy_scope"}}, ValidationError),
            ({"raw_md": BROKEN}, yaml.YAMLError),
        ]:
            with pytest.raises(error):
                governance.visible_entries([{"id": "sample", **data}], AgentGovernanceMeta)
            assert governance.visible_entries([{"id": "excluded", **data}], AgentGovernanceMeta) == []
    finally:
        governance.set_active_release(previous)


@pytest.mark.parametrize("source", ["registry", "definition", "embedded"])
def test_release_loader_rejects_invalid_governance(tmp_path, monkeypatch, source):
    w = Workspace(tmp_path, monkeypatch)
    if source == "registry":
        w.rows["agent"]["entry"]["governance"] = {"obsolete_field": True}
    else:
        path = w.root / "tools/definitions/compute.md"
        path.parent.mkdir()
        if source == "embedded":
            w.rows["tool"]["compute"]["raw_md"] = OBSOLETE
            path.write_text(STALE)
        else:
            path.write_text(OBSOLETE)
    w.save()
    with pytest.raises(ValidationError, match="obsolete_field"):
        LocalWorkspaceReleaseLoader(w.root).load()
