"""V4 资源版本历史：agent/tool 版本列表、预览、pin、rollback 与详情页入口。"""

from __future__ import annotations

import os

import pytest

from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e


def _suffix() -> str:
    raw = os.environ.get("E2E_RUN_ID", "local")
    return "".join(ch for ch in raw if ch.isalnum())[-10:].lower()


def _spec() -> str:
    return """# E2E 版本历史工具

## 功能概述
端到端测试临时工具，用于验证代码版本历史。

## 输入规范
| 参数名 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| x | float | 否 | 1 | 输入值 |

## 输出规范
返回版本号。

## 依赖环境
无第三方依赖。

## 运行机制
直接返回。
"""


def _code(version: int) -> str:
    return (
        "def execute(**kwargs):\n"
        f"    return {{'status': 'success', 'data': {{'version': {version}}}}}\n"
    )


def _register_tool(api, suffix: str, tool_id: str = "") -> str:
    # 删除工具是「取消注册、不删盘」，同 id 复用会继承旧版本库（seq/置顶状态），
    # 需要独立版本历史的用例必须换 id。
    tool_id = tool_id or f"e2e_ver_{suffix}"
    response = api.post(
        "/api/tool/register",
        json_body={
            "specMd": _spec(),
            "code": _code(0),
            "toolId": tool_id,
            "toolName": "E2E 版本历史工具",
            "version": "0.1.0",
            "tags": ["E2E"],
        },
    )
    assert response.status == 200, response.text
    return tool_id


def _make_two_versions(api, tool_id: str) -> None:
    for version in (1, 2):
        response = api.post(
            f"/api/tool/{tool_id}/save-code",
            json_body={"code": _code(version)},
        )
        assert response.status == 200, response.text


def test_tool_version_api_lifecycle(api):
    suffix = _suffix()
    tool_id = _register_tool(api, suffix)
    try:
        _make_two_versions(api, tool_id)

        versions = api.get(f"/api/tool/{tool_id}/versions")
        assert versions.status == 200, versions.text
        items = (versions.json() or {}).get("versions") or []
        assert len(items) >= 2, items
        assert all("seq" in item and "sha256" in item for item in items)

        first_seq = int(items[0]["seq"])
        detail = api.get(f"/api/tool/{tool_id}/versions/{first_seq}")
        assert detail.status == 200, detail.text
        payload = detail.json() or {}
        assert payload.get("seq") == first_seq
        assert "version': 0" in str(payload.get("code") or "")

        pinned = api.post(
            f"/api/tool/{tool_id}/versions/{first_seq}/pin",
            json_body={"pinned": True},
        )
        assert pinned.status == 200, pinned.text
        assert (pinned.json() or {}).get("pinned") is True

        rolled = api.post(f"/api/tool/{tool_id}/versions/{first_seq}/rollback")
        assert rolled.status == 200, rolled.text
        current = api.get(f"/api/tool/{tool_id}")
        assert current.status == 200, current.text
        assert "version': 0" in str((current.json() or {}).get("code") or "")
    finally:
        api.delete(f"/api/tool/{tool_id}")


def test_tool_version_history_ui(page, api):
    suffix = _suffix()
    tool_id = _register_tool(api, suffix, f"e2e_ver_ui_{suffix}")
    try:
        _make_two_versions(api, tool_id)

        page.get_by_test_id(S.left_tab_resources).click()
        entry = page.get_by_text("工具仓库另有")
        entry.wait_for(state="visible", timeout=15_000)
        entry.click()
        page.get_by_test_id(S.repository_root).wait_for(state="visible", timeout=15_000)
        page.get_by_test_id("tool-repository-search").fill(tool_id)
        card = page.get_by_test_id(f"tool-repository-card-{tool_id}")
        card.wait_for(state="visible", timeout=15_000)
        card.click()

        page.get_by_test_id(S.tool_detail_root).wait_for(state="visible", timeout=15_000)
        page.get_by_test_id(S.tool_code_toggle).click()

        # 给网络加 1.5s 延迟，让首次加载态可观察：必须显示「加载中…」，
        # 不能误报「暂无历史版本」。
        cdp = page.context.new_cdp_session(page)
        cdp.send("Network.enable")
        cdp.send(
            "Network.emulateNetworkConditions",
            {
                "offline": False,
                "latency": 1500,
                "downloadThroughput": -1,
                "uploadThroughput": -1,
            },
        )
        try:
            page.get_by_test_id(S.tool_versions_toggle).click()
            panel = page.get_by_test_id(S.tool_versions_panel)
            panel.wait_for(state="visible", timeout=15_000)
            wait_until(
                lambda: "正在加载历史版本…" in panel.inner_text(),
                timeout=10,
                description="版本列表首次加载应显示加载态",
            )
            assert "暂无历史版本" not in panel.inner_text()
            assert "加载中…" in panel.inner_text()
        finally:
            cdp.send(
                "Network.emulateNetworkConditions",
                {
                    "offline": False,
                    "latency": 0,
                    "downloadThroughput": -1,
                    "uploadThroughput": -1,
                },
            )
            cdp.detach()

        wait_until(
            lambda: "v000001" in panel.inner_text(),
            timeout=15,
            description="历史版本列表应加载出 v000001",
        )
        assert "暂无历史版本" not in panel.inner_text()

        panel.get_by_role("button", name="查看").first.click()
        page.get_by_test_id(S.tool_version_preview).wait_for(state="visible", timeout=15_000)
        assert "version" in page.get_by_test_id(S.tool_version_preview).inner_text()

        # pin：保留后出现「取消保留」入口与「保留」标记，再取消
        versions = api.get(f"/api/tool/{tool_id}/versions").json().get("versions") or []
        first_seq = int(versions[0]["seq"])
        pin_button = panel.get_by_test_id(f"tool-version-pin-{first_seq}")
        pin_button.click()
        wait_until(
            lambda: "取消保留" in panel.inner_text(),
            timeout=15,
            description="保留后应出现取消保留入口",
        )
        pinned_versions = api.get(f"/api/tool/{tool_id}/versions").json().get("versions") or []
        pinned_item = next(v for v in pinned_versions if int(v["seq"]) == first_seq)
        assert pinned_item.get("pinned") is True, pinned_item

        panel.get_by_role("button", name="取消保留").first.click()
        wait_until(
            lambda: "取消保留" not in panel.inner_text(),
            timeout=15,
            description="取消保留后入口应恢复为「保留」",
        )
        unpinned_versions = api.get(f"/api/tool/{tool_id}/versions").json().get("versions") or []
        unpinned_item = next(v for v in unpinned_versions if int(v["seq"]) == first_seq)
        assert unpinned_item.get("pinned") is False, unpinned_item
    finally:
        api.delete(f"/api/tool/{tool_id}")


def test_agent_version_api_lifecycle(api, fixtures):
    agent = (fixtures.get("agents") or [])[0]
    agent_id = agent["id"]
    fork = api.post(f"/api/agent/{agent_id}/fork")
    assert fork.status in {200, 400}, fork.text
    forked = fork.status == 200
    try:
        if forked:
            saved = api.post(
                f"/api/agent/{agent_id}/save-code",
                json_body={
                    "code": "def run(inputs, ctx):\n    return {'status': 'success', 'data': {}}\n"
                },
            )
            # 代码可能被安全审查或公共资源权限拒绝；无论成功与否，版本读取路由都要可达。
            assert saved.status in {200, 400, 403}, saved.text

        versions = api.get(f"/api/agent/{agent_id}/versions")
        assert versions.status == 200, versions.text
        items = (versions.json() or {}).get("versions") or []

        if items:
            seq = int(items[0]["seq"])
            detail = api.get(f"/api/agent/{agent_id}/versions/{seq}")
            assert detail.status == 200, detail.text
            assert (detail.json() or {}).get("seq") == seq

            pinned = api.post(
                f"/api/agent/{agent_id}/versions/{seq}/pin",
                json_body={"pinned": True},
            )
            assert pinned.status == 200, pinned.text
            assert (pinned.json() or {}).get("pinned") is True

            rolled = api.post(f"/api/agent/{agent_id}/versions/{seq}/rollback")
            assert rolled.status in {200, 400}, rolled.text
        else:
            # 没有历史时也要命中单版本/pin/rollback 的 404 分支。
            missing = 999999
            assert api.get(f"/api/agent/{agent_id}/versions/{missing}").status == 404
            # 公共 Agent 的写入口会先被权限闸门拦下（403），私有/可写资源才会返回 404。
            assert api.post(
                f"/api/agent/{agent_id}/versions/{missing}/pin",
                json_body={"pinned": True},
            ).status in {403, 404}
            assert api.post(
                f"/api/agent/{agent_id}/versions/{missing}/rollback"
            ).status in {403, 404}
    finally:
        if forked:
            api.delete(f"/api/agent/{agent_id}/fork")
