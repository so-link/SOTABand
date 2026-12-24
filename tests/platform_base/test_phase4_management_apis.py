"""工作台管理契约，临时用户目录、真实鉴权中间件和 SQLite。"""

import json
import sys
from pathlib import Path

import httpx
import pytest

if sys.platform != "linux":
    pytest.skip("platform_base requires Linux onboard runtime", allow_module_level=True)

from app.api.routes import run_routes
from app.main import app
from config.settings import settings
from core import user_paths
from core.auth import create_user, issue_token, superuser
from core.observability.run_audit import RunAuditStore
from core.run.manager import RunManager
from core.run.models import ArtifactRef
from core.run.store import RunStore
from core.scheme.models import TaskScheme


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr("core.auth.USERS_FILE", tmp_path / "users.json")
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    monkeypatch.setenv("SOTABAND_ROOT_PASSWORD", "")
    monkeypatch.delenv("SOTABAND_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(settings.runtime, "release_root", tmp_path / "release")
    home = user_paths.user_home("0")
    for kind, rows in [
        ("agents", [("entry", {}), ("worker", {})]),
        ("tools", [("compute", {"allowed_callers": ["worker"], "requires_capabilities": ["cpu"]})]),
    ]:
        directory = home / kind
        directory.mkdir(parents=True)
        (directory / "registry.json").write_text(
            json.dumps([{"id": key, "owner": "0", "governance": meta} for key, meta in rows])
        )
    settings.runtime.release_root.mkdir()
    (settings.runtime.release_root / "deployment.json").write_text('{"capabilities":["cpu"]}')
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as c:
        yield c


def draft(sid="s"):
    return TaskScheme(
        scheme_id=sid,
        name="核验",
        trigger_types=["compute"],
        entry_role="entry",
        roles={
            "entry": {"agent_id": "entry"},
            "worker": {"agent_id": "worker", "allowed_tools": ["compute"]},
        },
        edges=[{"from_role": "entry", "to_role": "worker", "methods": ["collect"]}],
    ).model_dump()


async def test_scheme_lifecycle(client):
    url = "/api/schemes"
    s = draft()
    assert (await client.post(url, json=s)).json() == s
    assert (await client.post(url, json=s)).status_code == 409
    assert (await client.get(url + "/s")).json() == s
    assert (await client.post(url + "/s/validate")).json() == {
        "valid": True,
        "errors": [],
        "warnings": [],
    }
    s["version"] = "2"
    assert (await client.put(url + "/s", json=s)).json() == s
    assert (await client.post(url + "/s/enable")).json()["enabled"]
    row = (await client.get(url)).json()["schemes"][0]
    assert (
        row["version"] == "2"
        and row["validation"]["valid"]
        and row["role_count"] == 2
        and row["edge_count"] == 1
    )
    assert (await client.delete(url + "/s")).status_code == 409
    assert (await client.post(url, json=draft("other"))).is_success
    assert (await client.post(url + "/other/enable")).status_code == 422
    assert (await client.post(url, json=draft("bad") | {"enabled": True})).status_code == 422
    s["roles"]["entry"]["allowed_tools"] = ["compute"]
    s["edges"][0]["to_role"] = "missing"
    s["enabled"] = True
    report = (await client.post(url + "/s/validate", json=s)).json()
    assert not report["valid"] and len(report["errors"]) >= 2
    assert (await client.put(url + "/s", json=s)).status_code == 422
    assert (await client.post(url + "/s/disable")).json()["enabled"] is False
    assert (await client.put(url + "/s", json=s | {"enabled": False})).is_success
    errors = (await client.post(url + "/s/enable")).json()["detail"]["errors"]
    assert any("调用者未授权" in reason for reason in errors)
    assert (await client.delete(url + "/s")).is_success
    assert (await client.get(url + "/s")).status_code == 404
    (settings.runtime.release_root / "deployment.json").write_text("{}")
    assert "ACTION_UNSUPPORTED" in (await client.post(url + "/other/enable")).text


@pytest.mark.parametrize(
    "path,meta",
    [
        ("/api/agent/entry", {"lifecycle": "resident", "decision_mode": "hybrid"}),
        ("/api/tool/compute", {"side_effect": "none", "concurrency_limit": 3}),
    ],
)
async def test_governance_round_trip(client, path, meta):
    assert (await client.post(path + "/save-spec", json={"spec_md": " "})).status_code == 400
    data = {"spec_md": "", "governance": meta}
    if "tool" in path:
        data["resync_params"] = False
    assert (await client.post(path + "/save-spec", json=data)).is_success
    saved = (await client.get(path)).json()["governance"]
    assert all(saved[k] == v for k, v in meta.items())
    data["spec_md"] = "# 核验"
    assert (await client.post(path + "/save-spec", json=data)).is_success
    assert (await client.get(path)).json()["governance"] == saved
    if "tool" in path:
        assert saved["retry_policy"] == "never"


async def test_auth_and_isolation(client, monkeypatch):
    assert (await client.post("/api/schemes", json=draft())).is_success
    monkeypatch.setenv("SOTABAND_ROOT_PASSWORD", "test-only")
    for path in ["/api/schemes", "/api/runs/m/cancel"]:
        assert (await client.post(path, json={})).status_code == 401
    user = create_user("member4", "testPass-12345")
    client.headers["Authorization"] = "Bearer " + issue_token(user)
    assert (await client.get("/api/schemes")).json()["schemes"] == []
    assert (await client.delete("/api/schemes/s")).status_code == 404
    assert (await client.post("/api/schemes", json=draft())).is_success
    assert (await client.post("/api/runs/m/cancel")).status_code == 403


async def test_empty_runtime(client):
    url = "/api/runs"
    info = (await client.get(url + "/runtime-overview")).json()
    assert not info["host"]["alive"] and not info["active_runs"]
    assert (await client.get(url)).json()["total"] == 0
    assert (await client.get(url + "/absent/audit")).json()["events"] == []
    assert (await client.get(url + "/absent")).status_code == 404
    assert (await client.post(url + "/m/cancel")).status_code == 403
    assert not (user_paths.user_home("0") / "run.db").exists()


async def test_readonly_runtime(client):
    url = "/api/runs"
    audit = RunAuditStore()
    store = RunStore()
    manager = RunManager(store, audit=audit)
    try:
        manager.startup()
        rid = manager.start_run(
            event_id="id",
            event_type="compute",
            payload={},
            trigger_source="test",
            initiator="test",
            scheme_id="scheme",
            scheme_version="1",
            release_id="r",
            timeout_ms=5000,
        )["run_id"]
        manager.mark_running(rid)
        manager.dispatch(rid, "op", "compute", "worker", {}, lambda op: None)
        manager.artifacts.register(
            ArtifactRef(
                run_id=rid, artifact_id="file", name="x", sha256="1" * 64, media_type="text/plain"
            )
        )
        manager.finish(rid)
        await manager.wait_stopped(rid)
        listing = (await client.get(url + "?phase=COMPLETED&scheme_id=scheme&page_size=1")).json()
        assert listing["total"] == 1 and listing["runs"][0]["run_id"] == rid
        detail = (await client.get(url + "/" + rid)).json()
        assert detail["artifacts"][0]["name"] == "x"
        assert detail["operations"][0]["operation_id"] == "op"
        assert (await client.get(url + "/" + rid + "/audit?page_size=1")).json()["has_more"]
        events = (await client.get(url + "/" + rid + "/audit?actor=test&source=host")).json()[
            "events"
        ]
        assert [e["event_type"] for e in events] == ["run_created"]
    finally:
        store.close()
        audit.close()


async def test_cancel_requires_live_host_and_confirmation(client, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setenv("SOTABAND_ROOT_PASSWORD", "test-only")
    client.headers["Authorization"] = "Bearer " + issue_token(superuser())
    monkeypatch.setattr(settings.runtime, "ops_token", "unit-token")
    live = {"host": {"alive": True}, "active_runs": [{"run_id": "r"}]}
    proxy = AsyncMock(side_effect=[live, None, live, {"accepted": True, "dispatch_blocked": True}])
    monkeypatch.setattr(run_routes, "ops", proxy)
    assert (await client.post("/api/runs/r/cancel")).json()["code"] == "CANCEL_UNCONFIRMED"
    assert (await client.post("/api/runs/r/cancel")).json()["dispatch_blocked"]
    proxy.assert_awaited_with("POST", "runs/r/cancel")


def test_inventory_matches_openapi():
    inventory = json.loads((Path(__file__).parents[1] / "e2e/route-inventory.json").read_text())
    rows = [
        {
            "key": f"{method.upper()} {path}",
            "method": method.upper(),
            "path": path,
            "tags": op.get("tags", []),
            "summary": op.get("summary", ""),
            "operation_id": op["operationId"],
        }
        for path, methods in sorted(app.openapi()["paths"].items())
        for method, op in sorted(methods.items())
        if method in {"get", "post", "put", "delete", "patch"}
    ]
    assert inventory["routes"] == rows and inventory["count"] == len(rows)
