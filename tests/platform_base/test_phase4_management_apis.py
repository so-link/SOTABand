"""工作台管理契约，临时用户目录、真实鉴权中间件和 SQLite。"""

import json
import sys
from pathlib import Path

import httpx
import pytest

if sys.platform != "linux":
    pytest.skip("platform_base requires Linux onboard runtime", allow_module_level=True)

from app.api.routes import mission_routes
from app.main import app
from config.settings import settings
from core import user_paths
from core.auth import create_user, issue_token, superuser
from core.mission.manager import MissionManager
from core.mission.models import ArtifactRef, OutboxRecord
from core.mission.store import MissionStore
from core.observability.mission_audit import MissionAuditStore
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
        ("agents", [("entry", {}), ("dog", {"boundary_role": "dog_coordinator"})]),
        (
            "tools",
            [
                (
                    "capture",
                    {
                        "risk_level": "R1",
                        "tool_class": "hardware_exclusive",
                        "allowed_callers": ["dog"],
                        "requires_capabilities": ["camera"],
                    },
                )
            ],
        ),
    ]:
        directory = home / kind
        directory.mkdir(parents=True)
        (directory / "registry.json").write_text(
            json.dumps([{"id": key, "owner": "0", "governance": meta} for key, meta in rows])
        )
    (home / "device.json").write_text('{"capabilities":["camera"]}')
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as c:
        yield c


def draft(sid="s"):
    return TaskScheme(
        scheme_id=sid,
        name="核验",
        trigger_types=["garbage"],
        entry_role="entry",
        roles={
            "entry": {"agent_id": "entry"},
            "dog": {"agent_id": "dog", "allowed_tools": ["capture"], "max_risk_level": "R1"},
        },
        edges=[{"from_role": "entry", "to_role": "dog", "methods": ["collect"]}],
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
    s["roles"]["entry"]["allowed_tools"] = ["capture"]
    s["edges"][0]["to_role"] = "missing"
    s["enabled"] = True
    report = (await client.post(url + "/s/validate", json=s)).json()
    assert not report["valid"] and len(report["errors"]) >= 2
    assert (await client.put(url + "/s", json=s)).status_code == 422
    assert (await client.post(url + "/s/disable")).json()["enabled"] is False
    assert (await client.put(url + "/s", json=s | {"enabled": False})).is_success
    errors = (await client.post(url + "/s/enable")).json()["detail"]["errors"]
    assert any("硬件工具" in reason for reason in errors)
    assert (await client.delete(url + "/s")).is_success
    assert (await client.get(url + "/s")).status_code == 404
    (user_paths.user_home("0") / "device.json").write_text("{}")
    assert "ACTION_UNSUPPORTED" in (await client.post(url + "/other/enable")).text


@pytest.mark.parametrize(
    "path,meta",
    [
        ("/api/agent/entry", {"lifecycle": "resident", "decision_mode": "hybrid"}),
        ("/api/tool/capture", {"risk_level": "R1", "param_bounds": {"duration_ms": [100, 500]}}),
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
        assert saved["requires_authority"] and not saved["retryable"]


async def test_auth_and_isolation(client, monkeypatch):
    assert (await client.post("/api/schemes", json=draft())).is_success
    monkeypatch.setenv("SOTABAND_ROOT_PASSWORD", "test-only")
    for path in ["/api/schemes", "/api/missions/m/abort"]:
        assert (await client.post(path, json={})).status_code == 401
    user = create_user("member4", "testPass-12345")
    client.headers["Authorization"] = "Bearer " + issue_token(user)
    assert (await client.get("/api/schemes")).json()["schemes"] == []
    assert (await client.delete("/api/schemes/s")).status_code == 404
    assert (await client.post("/api/schemes", json=draft())).is_success
    assert (await client.post("/api/missions/m/abort?authority_epoch=1")).status_code == 403


async def test_empty_runtime(client):
    url = "/api/missions"
    info = (await client.get(url + "/runtime-overview")).json()
    assert not info["host"]["alive"] and info["authority"]["status"] == "SUSPENDED"
    assert (await client.get(url)).json()["total"] == 0
    assert (await client.get(url + "/outbox")).json()["outbox"] == []
    assert (await client.get(url + "/absent/audit")).json()["events"] == []
    assert (await client.get(url + "/absent")).status_code == 404
    assert (await client.post(url + "/m/abort")).status_code == 422
    assert (await client.post(url + "/m/abort", json={"authority_epoch": 1})).json()[
        "code"
    ] == "HOST_OFFLINE"
    assert not (user_paths.user_home("0") / "mission.db").exists()


async def test_readonly_runtime(client):
    url = "/api/missions"
    audit = MissionAuditStore()
    store = MissionStore()
    manager = MissionManager(store, audit=audit)
    manager.startup(dog_ready=True)
    try:
        scheme = TaskScheme.model_validate(draft() | {"enabled": True})
        old = manager.create(scheme, "garbage")
        manager.finish(old.mission_id)
        m = manager.create(scheme, "garbage")
        mid = m.mission_id
        manager.artifacts.register(
            ArtifactRef(
                mission_id=mid,
                alert_id=m.alert_id,
                file_id="file",
                file_name="file.jpg",
                media_type="visible",
                upload_state="LOCAL_ONLY",
                sha256="abc",
                quality={"status": "LIVE"},
            )
        )
        audit.record("policy_denied", mid, m.alert_id, code="POLICY_FORBIDDEN")
        fact = manager.outbox.enqueue(
            OutboxRecord(idempotency_key="a:b", kind="progress", payload_json={"mission_id": mid})
        )
        manager.outbox.acknowledge(fact.outbox_id, False)
        expired = manager.outbox.enqueue(
            OutboxRecord(
                idempotency_key="a:c",
                kind="progress",
                ttl_ms=0,
                payload_json={"mission_id": old.mission_id},
            )
        )
        manager.outbox.acknowledge(expired.outbox_id, False)
        info = (await client.get(url + "/runtime-overview")).json()
        assert (
            info["authority"]["holder_mission_id"] == mid
            and info["active_mission"]["mission_id"] == mid
        )
        assert info["outbox"] == {"pending": 2, "expired": 1}
        data = (await client.get(url + "?phase=RUNNING&scheme_id=s")).json()
        assert (
            data["total"] == 1
            and data["missions"][0]["holding"]
            and data["missions"][0]["sync_status"] == "RETRYING"
        )
        assert (await client.get(url + "?page=2&page_size=1")).json()["missions"][0][
            "mission_id"
        ] == old.mission_id
        detail = (await client.get(f"{url}/{mid}")).json()
        assert detail["artifacts"][0]["file_id"] == "file" and len(detail["outbox"]) == 1
        assert detail["authority_snapshot"]["authority_epoch"] == m.authority_epoch
        events = (await client.get(f"{url}/{mid}/audit?event_type=policy_denied")).json()["events"]
        assert len(events) == 1 and events[0]["details"]["code"] == "POLICY_FORBIDDEN"
        assert (await client.get(url + "/outbox?status=RETRYING")).json()["outbox"][0][
            "outbox_id"
        ] == fact.outbox_id
        assert store.get(mid).phase == "RUNNING"
    finally:
        manager.revoke("OPS_ABORT")
        store.close()
        audit.close()


async def test_abort_to_host(client, monkeypatch, tmp_path):
    from app.onboard import create_ops_app
    from config.settings import RuntimeConfig
    from core.runtime.host import DefaultOnboardRuntimeHost

    runtime = RuntimeConfig(
        mode="onboard",
        runtime_dir=tmp_path / "board",
        release_root=tmp_path / "release",
        ops_token="test-ops",
    )
    host = DefaultOnboardRuntimeHost(runtime)
    host.store = MissionStore(runtime.runtime_dir / "mission.db")
    host.audit = MissionAuditStore(runtime.runtime_dir / "audit.db")
    host.manager = MissionManager(host.store, audit=host.audit)
    host.manager.startup(dog_ready=True)
    host.supervisor.alive = True
    m = host.manager.create(TaskScheme.model_validate(draft() | {"enabled": True}), "garbage")
    with monkeypatch.context() as patch:
        patch.setattr(settings, "runtime", runtime)
        ops = create_ops_app(host)
    monkeypatch.setenv("SOTABAND_RUNTIME_DIR", str(runtime.runtime_dir))
    monkeypatch.setattr(settings.runtime, "runtime_dir", runtime.runtime_dir)
    monkeypatch.setattr(settings.runtime, "ops_token", runtime.ops_token)
    original = httpx.AsyncClient
    monkeypatch.setattr(
        mission_routes.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.ASGITransport(app=ops), **kw),
    )
    try:
        url = f"/api/missions/{m.mission_id}/abort"
        assert (
            await client.post(url, json={"authority_epoch": m.authority_epoch})
        ).status_code == 403
        assert host.manager.active == m
        monkeypatch.setenv("SOTABAND_ROOT_PASSWORD", "test-only")
        client.headers["Authorization"] = "Bearer " + issue_token(superuser())
        info = (await client.get("/api/missions/runtime-overview")).json()
        assert info["host"]["alive"] and info["can_abort"] and info["source"] == "onboard"
        assert info["active_mission"]["mission_id"] == m.mission_id
        assert (await client.post(url, json={"authority_epoch": 0})).json()["code"] == "SUPERSEDED"
        assert (await client.post(url, json={"authority_epoch": m.authority_epoch})).json()["ok"]
        assert host.store.get(m.mission_id).phase == "INTERRUPTED"
        assert host.audit.query(event_type="abort_requested", mission_id=m.mission_id)
    finally:
        host.store.close()
        host.audit.close()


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
