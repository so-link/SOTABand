"""真实工作台 HTTP 契约。只操作本用例创建的方案和不存在的任务 ID。"""

from uuid import uuid4

import pytest

pytestmark = pytest.mark.e2e


def test_scheme_management(api):
    sid = "e2e_" + uuid4().hex
    agents = api.get("/api/agent/list").json()["agents"]
    aid = next(
        a["id"]
        for a in agents
        if a.get("status", "active") == "active"
        and not a.get("governance", {}).get("capabilities_required")
    )
    draft = {
        "scheme_id": sid,
        "trigger_types": [sid],
        "entry_role": "entry",
        "roles": {"entry": {"agent_id": aid}},
    }
    path = "/api/schemes/" + sid
    assert api.post("/api/schemes", json_body=draft).ok
    try:
        assert any(s["scheme_id"] == sid for s in api.get("/api/schemes").json()["schemes"])
        assert api.get(path).json()["enabled"] is False
        assert api.put(path, json_body=draft | {"version": "2"}).json()["version"] == "2"
        assert api.post(path + "/validate").json()["valid"]
        assert api.post(path + "/enable").json()["enabled"]
        assert api.delete(path).status == 409
    finally:
        assert api.post(path + "/disable").json()["enabled"] is False
        assert api.delete(path).ok


def test_deployment_preview(admin_api):
    listing = admin_api.get("/api/schemes").json()
    deployment = listing["deployment"]
    assert deployment["revision"]
    response = admin_api.post("/api/schemes/deployment/preview", json_body={
        "revision": deployment["revision"],
        "capabilities": listing["capabilities"],
        "services": deployment["services"],
    })
    assert response.ok, response.text
    report = response.json()
    assert report["document"]["capabilities"] == listing["capabilities"]
    assert isinstance(report["warnings"], list) and isinstance(report["errors"], list)
    assert admin_api.get("/api/schemes").json()["deployment"] == deployment


def test_run_monitor(admin_api):
    base = "/api/runs"
    missing = base + "/e2e_" + uuid4().hex
    info = admin_api.get(base + "/runtime-overview").json()
    assert "services" in info and "ready" in info["host"]
    assert "runs" in admin_api.get(base, params={"phase": "RUNNING"}).json()
    assert admin_api.get(missing).status == 404
    assert admin_api.get(missing + "/audit").json()["events"] == []
    result = admin_api.post(missing + "/cancel", json_body={}).json()
    assert not result["accepted"] and result["code"] in {"HOST_OFFLINE", "NOT_ACTIVE"}
