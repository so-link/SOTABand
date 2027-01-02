"""Real 3ee6339 TaskScheme.model_dump_json archive, with entirely disposable resources."""

import json
from pathlib import Path

import httpx
import pytest
import yaml

from app.api.routes.scheme_routes import revision
from app.main import app
from config.settings import settings
from core import user_paths
from core.agent.tool_runtime import ToolRuntime
from core.executor.tool_executor import ToolExecutor
from core.resource import paths
from core.resource.governance import AgentGovernanceMeta, ToolGovernanceMeta, visible_entries
from core.resource.legacy_governance import MigrationRequired, execution_meta, stored_entry
from core.runtime.deployment import load_deployment
from core.runtime.release import LocalWorkspaceReleaseLoader
from core.runtime.workbench_manager import workbench_validator
from core.scheme.models import TaskScheme, parse_scheme, parse_scheme_with_report
from core.scheme.store import SchemeStore
from core.scheme.validator import SchemeValidator
from scripts.migrate_onboard_v1 import Migration, main
from tests.platform_base.mocks.release import AGENT, Workspace

ARCHIVE = Path(__file__).parents[1] / "fixtures/scheme_3ee6339.json"
OLD = {
    "risk_level": "R0",
    "tool_class": "software",
    "requires_authority": False,
    "retryable": True,
    "cooldown_ms": 0,
    "rate_limit_per_min": 0,
    "param_bounds": {},
}


@pytest.fixture
def w(tmp_path, monkeypatch):
    workspace = Workspace(tmp_path, monkeypatch)
    workspace.scheme = json.loads(ARCHIVE.read_bytes())
    workspace.add("agent", "a1", AGENT, boundary_role="none", state_isolation="per_mission")
    workspace.rows["agent"]["a1"]["owner"] = "0"
    workspace.rows["tool"]["compute"]["governance"] = OLD.copy()
    workspace.save()
    monkeypatch.setattr(settings.runtime, "mode", "workbench")
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path / "users")
    monkeypatch.setattr(paths, "resource_roots", lambda: [workspace.root])
    monkeypatch.setenv("SOTABAND_ROOT_PASSWORD", "")
    monkeypatch.delenv("SOTABAND_RUNTIME_DIR", raising=False)
    return workspace


def loader(w):
    return LocalWorkspaceReleaseLoader(w.root).load()


async def test_archive_store_release_and_http(w):
    raw = ARCHIVE.read_bytes()
    original = json.loads(raw)
    scheme, report = parse_scheme_with_report(original)
    assert isinstance(parse_scheme(original), TaskScheme)
    assert report.warnings and not report.errors
    assert scheme.roles["a"].state_isolation == "per_run"
    assert scheme.execution_limits.timeout_ms == 60000
    assert "policy_ceiling" not in scheme.model_dump()
    directory = user_paths.user_home("0") / "schemes"
    directory.mkdir(parents=True)
    path = directory / "demo.json"
    path.write_bytes(raw)
    assert SchemeStore(directory).load() == [scheme]
    (directory / "broken.yaml").write_text("bad: [")
    release = loader(w)
    assert release.schemes[0] == scheme
    assert release.tools["compute"].retry_policy == "never"
    assert release.agents["a1"].state_isolation == "per_run"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as c:
        listing = (await c.get("/api/schemes")).json()
        assert listing["schemes"][0]["validation"]["valid"] and listing["warnings"], listing
        assert (await c.get("/api/runs/runtime-overview")).json()["enabled_scheme_count"] == 1
        assert path.read_bytes() == raw
        doc = (await c.get("/api/schemes/demo")).json()
        changed = json.loads(raw)
        changed["policy_ceiling"]["action_cooldowns"] = {"compute": 1}
        assert (await c.put("/api/schemes/demo", json=changed)).status_code == 422
        assert path.read_bytes() == raw
        assert (await c.put("/api/schemes/demo", json=doc)).is_success
        assert json.loads(path.read_bytes()) == doc == scheme.model_dump()
        original["policy_ceiling"]["action_cooldowns"] = {"compute": 5}
        path.write_text(json.dumps(original))
        assert (await c.put("/api/schemes/demo", json=doc)).status_code == 422
        assert (await c.post("/api/schemes/demo/disable")).is_success
        assert json.loads(path.read_bytes())["policy_ceiling"]["action_cooldowns"]
        assert (await c.post("/api/schemes/demo/enable")).status_code == 422


def test_yaml_and_conflicts(w):
    w.scheme["policy_ceiling"]["mission_timeout_ms"] = 1234
    w.scheme["infra_deps"] = ["a"]
    path = w.root / "schemes/demo.json"
    path.rename(path.with_suffix(".yaml"))
    path.with_suffix(".yaml").write_text(yaml.safe_dump(w.scheme))
    scheme = loader(w).schemes[0]
    assert scheme.execution_limits.timeout_ms == 1234 and scheme.infra_deps == []
    for patch in [
        {"unknown": 1},
        {"schema_version": True},
        {"execution_limits": {"timeout_ms": 100}},
    ]:
        with pytest.raises(ValueError):
            parse_scheme({**w.scheme, **patch})


@pytest.mark.parametrize(
    "patch",
    [
        {"action_cooldowns": {"compute": 1}},
        {"forbidden_actions": ["custom"]},
        {"max_risk_level": "R2"},
        {"max_review_iterations": 3},
    ],
)
def test_block_old_policy(w, patch):
    w.scheme["policy_ceiling"].update(patch)
    w.save()
    assert parse_scheme_with_report(w.scheme)[1].errors
    with pytest.raises(ValueError, match="人工"):
        loader(w)


def test_alias_only_within_legacy_binding(w):
    w.rows["tool"]["compute"]["governance"]["allowed_callers"] = ["a"]
    w.config = {
        "services": [{"service_id": "svc", "agent_id": "a1"}],
        "tool_acl": [{"tool_id": "compute", "allowed_services": ["svc"]}],
    }
    w.scheme["infra_deps"] = ["a"]
    w.save()
    with pytest.raises(PermissionError):
        loader(w)
    w.approve("agent", "a1", "tool:compute")
    w.approve("tool", "compute", "restricted")
    w.save()
    release = loader(w)
    assert release.schemes[0].infra_deps == ["svc"]
    assert release.tools["compute"].allowed_callers == ["a"]
    guard = SchemeValidator(release.agents, release.tools, services=release.services)
    with pytest.raises(ValueError, match="allowed_callers"):
        guard.validate([parse_scheme(release.schemes[0].model_dump())])
    w.scheme["scheme_id"] = "two"
    w.scheme["trigger_types"] = ["other"]
    w.scheme["roles"]["a"]["agent_id"] = "entry"
    other = parse_scheme(w.scheme)
    with pytest.raises(ValueError, match="allowed_callers"):
        guard.validate([release.schemes[0], other])


@pytest.mark.parametrize(
    "patch",
    [
        {"tool_class": "hardware_exclusive"},
        {"requires_authority": True},
        {"risk_level": "R2"},
        {"cooldown_ms": 42},
        {"param_bounds": {"x": [1, 2]}},
        {"rate_limit_per_min": 1},
        {"unexpected": True},
        {"allowed_callers": 123},
        {"trust_level": "invalid"},
    ],
)
async def test_unsafe_governance_blocked_at_all_gates(w, patch):
    row = w.rows["tool"]["compute"]
    row["governance"].update(patch)
    w.save()
    with pytest.raises(ValueError):
        loader(w)
    assert "compute" not in (await workbench_validator()).tools
    assert (await ToolRuntime(w.root)._start_one("compute"))["status"] == "blocked"
    assert (await ToolExecutor.execute("compute", {}))["code"] == "ACCESS_DENIED"
    assert ToolExecutor.execute_sync("compute", {})["code"] == "ACCESS_DENIED"


def test_preserve_valid_fields_and_no_view_metadata(w):
    gov = {**OLD, "trust_level": "trusted_boundary", "allowed_callers": ["judge"]}
    for patch in ({}, {"obsolete": 1}, {"cooldown_ms": 30}):
        row = {"id": "x", "governance": {**gov, **patch}}
        (view,) = visible_entries([row], ToolGovernanceMeta)
        assert view.keys() == row.keys()
        assert view["governance"]["trust_level"] == "trusted_boundary"
        assert view["governance"]["allowed_callers"] == ["judge"]
    with pytest.raises(MigrationRequired):
        stored_entry({"governance": {"access_mode": "boundary"}}, AgentGovernanceMeta)
    spec = w.root / "tools/implementations/compute/spec.md"
    spec.write_text("---\ngovernance: {allowed_callers: [judge]}\n---\n")
    assert execution_meta("tool", "compute").restricted
    spec.write_text("---\ngovernance: {risk_level: R2}\n---\n")
    with pytest.raises(MigrationRequired):
        execution_meta("tool", "compute")


def test_capabilities_and_revision(w, caplog):
    path = w.root / "deployment.json"
    path.unlink()
    device = w.root / "device.json"
    device.write_text('{"model":"old","capabilities":["camera"]}')
    first = loader(w)
    assert "device.json" in caplog.text
    assert first.capabilities == {"camera"}
    path.write_text('{"capabilities":["camera"]}')
    assert loader(w).release_id == first.release_id
    assert revision(load_deployment(w.root)) == revision(first.deployment)
    path.write_text('{"capabilities":[]}')
    assert not loader(w).capabilities
    path.write_text('{"capabilities":null}')
    with pytest.raises(ValueError):
        loader(w)
    path.write_text("{}")
    device.write_text('{"capabilities":["camera","camera"]}')
    with pytest.raises(ValueError):
        loader(w)


async def test_legacy_approval_never_grants(w, capsys):
    from app.api.routes.scheme_routes import validator

    w.approve("tool", "compute")
    del w.approvals[0]["resource_kind"]
    w.save()
    path = w.root / "trusted_boundaries.json"
    before = path.read_bytes()
    with pytest.raises(ValueError, match="第 1 条.*compute.*resource_kind"):
        loader(w)
    guard = await validator()
    assert any("resource_kind" in msg for msg in guard.notes(parse_scheme(w.scheme)))
    assert main(["--root", str(w.root), "--approval-draft"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["requires_manual_approval"][0]["current_sha256"]["tool"] == w.approvals[0]["sha256"]
    assert path.read_bytes() == before


def test_cli_read_only_backup_and_idempotence(w):
    device = w.root / "device.json"
    device.write_text('{"capabilities":["cpu"]}')
    spec = w.root / "tools/implementations/compute/spec.md"
    spec.write_bytes(b"---\r\ngovernance: {risk_level: R0}\r\n---\r\nbody")
    args = ["--root", str(w.root)]

    def snapshot():
        return {p: p.read_bytes() for p in w.root.rglob("*") if p.is_file()}

    before = snapshot()
    assert main(args) == 0 and snapshot() == before
    assert main([*args, "--apply"]) == 0
    assert loader(w).capabilities == {"cpu"}
    assert spec.read_bytes().endswith(b"---\r\nbody")
    assert b"risk_level" not in spec.read_bytes()
    assert b"policy_ceiling" not in (w.root / "schemes/demo.json").read_bytes()
    (backup,) = w.root.glob(".v1-backup-*")
    assert (backup / "schemes/demo.json").read_bytes() == before[w.root / "schemes/demo.json"]
    after = snapshot()
    assert main([*args, "--apply"]) == 0 and snapshot() == after


def test_cli_refuses_drift_and_old_hardware(w):
    plan = Migration(w.root)
    plan.plan()
    w.rows["tool"]["compute"]["governance"]["risk_level"] = "R1"
    w.save()
    with pytest.raises(ValueError, match="文件已变化"):
        plan.apply()
    assert main(["--root", str(w.root), "--apply"]) == 1
    assert not list(w.root.glob(".v1-backup-*"))


def test_ambiguous_infra_and_caller_do_not_grant(w):
    w.scheme["infra_deps"] = ["a"]
    w.service()
    w.config["services"][0]["service_id"] = "a"
    w.save()
    with pytest.raises(ValueError, match="同名"):
        loader(w)
    w.scheme["infra_deps"] = []
    w.add("agent", "a", AGENT)
    w.rows["tool"]["compute"]["governance"]["allowed_callers"] = ["a"]
    w.save()
    with pytest.raises(ValueError, match="allowed_callers"):
        loader(w)


def test_cli_rolls_back_if_replace_fails(w, monkeypatch):
    from scripts import migrate_onboard_v1 as cli

    (w.root / "device.json").write_text('{"capabilities":["gpu"]}')
    (w.root / "deployment.json").unlink()
    plan = Migration(w.root)
    plan.plan()
    original = cli.replace
    calls = []

    def fail_second(path, data):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("injected failure")
        original(path, data)

    monkeypatch.setattr(cli, "replace", fail_second)
    with pytest.raises(OSError, match="injected"):
        plan.apply()
    for path, before in plan.before.items():
        assert (path.read_bytes() if path.exists() else None) == before


def test_legacy_agent_and_nested_policy(w):
    w.rows["agent"]["a1"]["governance"]["boundary_role"] = "dog_coordinator"
    w.save()
    with pytest.raises(MigrationRequired, match="boundary_role"):
        execution_meta("agent", "a1")
    with pytest.raises(MigrationRequired, match="boundary_role"):
        loader(w)
    w.scheme["roles"]["a"]["allowed_tools"] = ["move_body"]
    assert parse_scheme_with_report(w.scheme)[1].errors


async def test_editor_cannot_overwrite_known_control(w, monkeypatch):
    from core.resource.registry.tool_registry import ToolRegistry

    monkeypatch.setattr(paths, "private_root", lambda: w.root)
    registry = ToolRegistry()
    w.rows["tool"]["compute"]["governance"]["requires_authority"] = True
    w.save()
    path = w.root / "tools/registry.json"
    before = path.read_bytes()
    with pytest.raises(MigrationRequired):
        await registry.update("compute", {"governance": {"execution_mode": "worker"}})
    assert path.read_bytes() == before


async def test_partial_save_preserves_legacy_callers_and_trust(w, monkeypatch):
    from core.resource.registry.tool_registry import ToolRegistry

    monkeypatch.setattr(paths, "private_root", lambda: w.root)
    registry = ToolRegistry()
    w.rows["tool"]["compute"]["governance"].update(
        allowed_callers=["judge"], trust_level="trusted_boundary"
    )
    w.save()
    (w.root / "tools/implementations/compute/spec.md").write_text(
        "---\ngovernance: {execution_mode: one_shot}\n---\n"
    )
    await registry.update("compute", {"governance": {"execution_mode": "worker"}})
    meta = execution_meta("tool", "compute")
    assert meta.execution_mode == "worker"
    assert meta.allowed_callers == ["judge"] and meta.trust_level == "trusted_boundary"
    await registry.register({"id": "compute", "governance": {"uses_llm": False}})
    meta = execution_meta("tool", "compute")
    assert meta.allowed_callers == ["judge"] and meta.trust_level == "trusted_boundary"


def test_strict_specs_and_scope_isolation(w, tmp_path, monkeypatch):
    w.rows["tool"]["compute"]["governance"]["trust_level"] = "trusted_boundary"
    w.save()
    assert execution_meta("tool", "compute").trust_level == "trusted_boundary"
    other = tmp_path / "other"
    (other / "tools").mkdir(parents=True)
    (other / "tools/registry.json").write_text(
        '[{"id":"compute","governance":{"risk_level":"R2"}}]'
    )
    monkeypatch.setattr(paths, "resource_roots", lambda: [other, w.root])
    with pytest.raises(MigrationRequired, match="risk_level"):
        execution_meta("tool", "compute")
    monkeypatch.setattr(paths, "resource_roots", lambda: [w.root])
    assert execution_meta("tool", "compute").trust_level == "trusted_boundary"
    (w.root / "tools/implementations/compute/spec.md").write_text(
        "---\ngovernance: {trust_level: standard}\n---\n"
    )
    with pytest.raises(MigrationRequired, match="冲突"):
        execution_meta("tool", "compute")


@pytest.mark.parametrize("kind", ["tool", "agent"])
@pytest.mark.parametrize("operation", ["update", "register"])
async def test_body_only_preserves_spec_governance(w, monkeypatch, kind, operation):
    from core.resource.governance import frontmatter
    from core.resource.registry.agent_registry import AgentRegistry
    from core.resource.registry.tool_registry import ToolRegistry

    monkeypatch.setattr(paths, "private_root", lambda: w.root)
    rid = "t1" if kind == "tool" else "a2"
    registry = ToolRegistry() if kind == "tool" else AgentRegistry()
    spec = w.add(kind, rid, "pass").with_name("spec.md")
    w.rows[kind][rid] = {"id": rid, "name": rid, "owner": "0"}
    w.save()
    legacy = (
        {"allowed_callers": ["judge"], "risk_level": "R0"}
        if kind == "tool"
        else {"capabilities_required": ["camera"], "boundary_role": "none"}
    )
    legacy["trust_level"] = "trusted_boundary"
    spec.write_text(f"---\ngovernance: {json.dumps(legacy)}\n---\n# old")
    expected = execution_meta(kind, rid).model_dump()
    assert expected["trust_level"] == "trusted_boundary"
    if kind == "tool":
        assert expected["allowed_callers"] == ["judge"]
    else:
        assert expected["capabilities_required"] == ["camera"]

    body = "# new body only"
    if operation == "update":
        await registry.update(rid, {"raw_md": body})
    else:
        await registry.register({"id": rid, "visibility": "private", "raw_md": body})

    base = w.root / f"{kind}s"
    rows = json.loads((base / "registry.json").read_bytes())
    assert next(row for row in rows if row["id"] == rid)["governance"] == expected
    for path in (spec, base / "definitions" / f"{rid}.md"):
        text = path.read_text(encoding="utf8")
        assert text.endswith(body)
        assert frontmatter(text)["governance"] == expected
    assert execution_meta(kind, rid).model_dump() == expected


@pytest.mark.parametrize("kind", ["tool", "agent"])
async def test_untyped_approval_rejected_in_workbench(w, kind):
    from core.agent.factory import AgentFactory
    from core.security.trusted_boundary import scan_registered

    rid = "legacy"
    code = "import socket\n"
    governance = {"trust_level": "trusted_boundary"}
    path = w.add(kind, rid, code, **governance)
    w.approve(kind, rid, imports=["socket"])
    del w.approvals[0]["resource_kind"]
    w.save()

    scan = scan_registered(code, rid, governance, resource_kind=kind)
    assert not scan.ok
    if kind == "tool":
        result = ToolExecutor._registry_gate(rid, code)
        assert result["status"] == "failed"
        message = result["message"]
    else:
        result = await AgentFactory().start(rid, impl_path=str(path.parent))
        assert result["status"] == "failed" and not result["running"]
        message = result["error"]
    for reason in (" ".join(scan.errors), message):
        assert "resource_kind" in reason and rid in reason and "重新签审" in reason
