"""旧文档、表格编辑和代码反推不得覆盖已保存的治理值。"""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.routes import agent_routes, tool_routes
from core.resource import paths

STALE = "---\ngovernance: {}\n---\n# original"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "resource_roots", lambda: [tmp_path])
    monkeypatch.setattr(paths, "private_root", lambda: tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    ("routes", "meta"),
    [(agent_routes, {"lifecycle": "resident"}), (tool_routes, {"risk_level": "R1"})],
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
