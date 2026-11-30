"""Web 服务式 Agent：三态服务徽章与 /service 契约。"""

from __future__ import annotations

import pytest

from tests.e2e.helpers.selectors import S

pytestmark = pytest.mark.e2e


def _web_service_agent(api) -> dict:
    body = api.get("/api/agent/list").json() or {}
    for agent in body.get("agents") or []:
        if agent.get("role") == "web-service":
            return agent
    return {}


def test_web_service_agent_badge_and_service_contract(page, api):
    agent = _web_service_agent(api)
    if not agent:
        pytest.skip("seed 中没有 web-service Agent")

    service = api.get(f"/api/agent/{agent['id']}/service")
    assert service.status == 200, service.text
    payload = service.json() or {}
    assert isinstance(payload.get("running"), bool)
    assert isinstance(payload.get("starting"), bool)
    assert isinstance(payload.get("process_running"), bool)
    if payload["running"] is False:
        assert payload["starting"] == payload["process_running"]

    page.get_by_test_id(S.left_tab_resources).click()
    row = page.get_by_test_id(S.resource_row("agent", agent["id"]))
    row.wait_for(state="visible", timeout=15_000)
    row.click()

    page.get_by_test_id(S.agent_detail_root).wait_for(state="visible", timeout=15_000)
    badge = page.get_by_test_id(S.agent_service_badge)
    badge.wait_for(state="visible", timeout=15_000)
    text = badge.inner_text().strip()
    assert any(label in text for label in ("运行中", "启动中", "未运行")), text
