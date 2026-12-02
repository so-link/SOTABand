"""V5 用户派生版本线：fork 基准、三方差异、选择性同步与详情页上游差异面板。"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from tests.e2e.helpers.api import ApiClient
from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e

BACKEND_URL = os.environ.get("SOTABAND_E2E_BACKEND", "http://127.0.0.1:8211")


def _suffix() -> str:
    raw = os.environ.get("E2E_RUN_ID", "local")
    return "".join(ch for ch in raw if ch.isalnum())[-10:].lower()


def _system_api(admin_api) -> ApiClient:
    """超管领取系统身份令牌：公共层写入的唯一通道（root 本身不算系统身份）。"""
    response = admin_api.post("/api/auth/act-as-system")
    assert response.status == 200, response.text
    token = str((response.json() or {}).get("token") or "")
    assert token, response.text
    return ApiClient(BACKEND_URL, token)


def _find_file(payload: dict, path: str) -> dict:
    for item in payload.get("files") or []:
        if item.get("path") == path:
            return item
    raise AssertionError(f"差异列表中缺少 {path}：{payload}")


def _open_tool_detail(page, tool_id: str) -> None:
    page.get_by_test_id(S.left_tab_resources).click()
    page.get_by_test_id(S.resource_root).wait_for(state="visible", timeout=15_000)
    entry = page.get_by_text("工具仓库另有")
    entry.first.wait_for(state="visible", timeout=15_000)
    entry.first.click()
    page.get_by_test_id(S.repository_root).wait_for(state="visible", timeout=15_000)
    page.get_by_test_id("tool-repository-search").fill(tool_id)
    card = page.get_by_test_id(f"tool-repository-card-{tool_id}")
    card.wait_for(state="visible", timeout=15_000)
    card.click()
    page.get_by_test_id(S.tool_detail_root).wait_for(state="visible", timeout=15_000)


def test_tool_fork_diff_and_sync(api, admin_api, fixtures):
    tool = (fixtures.get("tools") or [{}])[0]
    tool_id = str(tool.get("id") or "")
    assert tool_id, fixtures

    detail = api.get(f"/api/tool/{tool_id}")
    assert detail.status == 200, detail.text
    original = str((detail.json() or {}).get("code") or "")
    assert original.strip(), "内置工具应有可对比的代码"

    system = _system_api(admin_api)
    forked = False
    try:
        fork = api.post(f"/api/tool/{tool_id}/fork")
        assert fork.status == 200, fork.text
        forked = True

        status = api.get(f"/api/tool/{tool_id}/fork-status")
        assert status.status == 200, status.text
        status_payload = status.json() or {}
        assert status_payload.get("is_owner") is False, status_payload
        assert status_payload.get("has_copy") is True, status_payload
        assert status_payload.get("base_available") is True, status_payload

        diff = api.get(f"/api/tool/{tool_id}/fork-diff")
        assert diff.status == 200, diff.text
        diff_payload = diff.json() or {}
        assert diff_payload.get("base_available") is True, diff_payload
        code_path = next(
            (
                str(item.get("path"))
                for item in diff_payload.get("files") or []
                if str(item.get("path") or "").endswith("/tool.py")
            ),
            "",
        )
        assert code_path, diff_payload
        assert all("status" in item for item in diff_payload.get("files") or [])

        # 重建基准只写私有根，重复调用幂等（内容未变时仍是同一份上游快照）
        rebuilt = api.post(f"/api/tool/{tool_id}/fork-base")
        assert rebuilt.status == 200, rebuilt.text
        assert (rebuilt.json() or {}).get("base_available") is True, rebuilt.text

        empty = api.post(f"/api/tool/{tool_id}/fork-sync", json_body={"files": []})
        assert empty.status == 400, empty.text

        bogus = api.post(
            f"/api/tool/{tool_id}/fork-sync",
            json_body={"files": ["tools/implementations/not-exist/tool.py"]},
        )
        assert bogus.status == 200, bogus.text
        bogus_payload = bogus.json() or {}
        assert bogus_payload.get("skipped"), bogus_payload
        assert bogus_payload["skipped"][0].get("reason") == "not_in_upstream"

        suffix = _suffix()
        local_marker = f"# E2E local {suffix}"
        local_saved = api.post(
            f"/api/tool/{tool_id}/save-code",
            json_body={"code": original.rstrip() + "\n" + local_marker + "\n"},
        )
        assert local_saved.status == 200, local_saved.text

        local_diff = api.get(f"/api/tool/{tool_id}/fork-diff")
        assert local_diff.status == 200, local_diff.text
        assert _find_file(local_diff.json() or {}, code_path).get("status") == "local"

        upstream_marker = f"# E2E upstream {suffix}"
        upstream_saved = system.post(
            f"/api/tool/{tool_id}/save-code",
            json_body={"code": original.rstrip() + "\n" + upstream_marker + "\n"},
        )
        assert upstream_saved.status == 200, upstream_saved.text

        both_diff = api.get(f"/api/tool/{tool_id}/fork-diff")
        assert both_diff.status == 200, both_diff.text
        both_item = _find_file(both_diff.json() or {}, code_path)
        assert both_item.get("status") == "both", both_item
        assert upstream_marker in str(both_item.get("upstream_diff") or "")

        conflict = api.post(
            f"/api/tool/{tool_id}/fork-sync", json_body={"files": [code_path]}
        )
        assert conflict.status == 200, conflict.text
        conflict_payload = conflict.json() or {}
        assert conflict_payload.get("conflicts"), conflict_payload
        assert conflict_payload["conflicts"][0].get("reason") == "local_modified"

        forced = api.post(
            f"/api/tool/{tool_id}/fork-sync",
            json_body={"files": [code_path], "force": True},
        )
        assert forced.status == 200, forced.text
        assert code_path in (forced.json() or {}).get("synced", [])

        current = api.get(f"/api/tool/{tool_id}")
        assert current.status == 200, current.text
        assert upstream_marker in str((current.json() or {}).get("code") or "")

        after = api.get(f"/api/tool/{tool_id}/fork-diff")
        assert after.status == 200, after.text
        assert _find_file(after.json() or {}, code_path).get("status") == "unchanged"
    finally:
        if forked:
            api.delete(f"/api/tool/{tool_id}/fork")
        restored = system.post(
            f"/api/tool/{tool_id}/save-code", json_body={"code": original}
        )
        assert restored.status == 200, restored.text


def test_agent_fork_diff_and_sync(api, admin_api, fixtures):
    agent = (fixtures.get("agents") or [{}])[0]
    agent_id = str(agent.get("id") or "")
    assert agent_id, fixtures

    detail = api.get(f"/api/agent/{agent_id}")
    assert detail.status == 200, detail.text
    original_code = str((detail.json() or {}).get("code") or "")

    forked = False
    try:
        fork = api.post(f"/api/agent/{agent_id}/fork")
        assert fork.status == 200, fork.text
        forked = True

        status = api.get(f"/api/agent/{agent_id}/fork-status")
        assert status.status == 200, status.text
        status_payload = status.json() or {}
        assert status_payload.get("is_owner") is False, status_payload
        assert status_payload.get("has_copy") is True, status_payload
        assert status_payload.get("forked") is True, status_payload
        assert status_payload.get("base_available") is True, status_payload

        # 根因面回归：个人 fork 血缘只能落私有层，公共条目不得出现 forked_from。
        public_view = admin_api.get(f"/api/agent/{agent_id}")
        assert public_view.status == 200, public_view.text
        assert not (public_view.json() or {}).get("forked_from"), public_view.text

        diff = api.get(f"/api/agent/{agent_id}/fork-diff")
        assert diff.status == 200, diff.text
        assert (diff.json() or {}).get("files"), diff.text

        # fork 后的写入必须命中私有副本：此前 registry 条目误写公共层，
        # save-code / fork-sync 都会被公共层闸门判 403。
        if original_code.strip():
            marker = f"# E2E agent local {_suffix()}"
            saved = api.post(
                f"/api/agent/{agent_id}/save-code",
                json_body={"code": original_code.rstrip() + "\n" + marker + "\n"},
            )
            assert saved.status == 200, saved.text
            current = api.get(f"/api/agent/{agent_id}")
            assert marker in str((current.json() or {}).get("code") or "")

        empty = api.post(f"/api/agent/{agent_id}/fork-sync", json_body={"files": []})
        assert empty.status == 400, empty.text

        bogus = api.post(
            f"/api/agent/{agent_id}/fork-sync",
            json_body={"files": ["agents/implementations/not-exist/agent.py"]},
        )
        assert bogus.status == 200, bogus.text
        assert (bogus.json() or {}).get("skipped"), bogus.text

        rebuilt = api.post(f"/api/agent/{agent_id}/fork-base")
        assert rebuilt.status == 200, rebuilt.text
        assert (rebuilt.json() or {}).get("base_available") is True, rebuilt.text
    finally:
        if forked:
            discarded = api.delete(f"/api/agent/{agent_id}/fork")
            assert discarded.status == 200, discarded.text
            assert api.get(f"/api/agent/{agent_id}/fork-diff").status == 400


def test_fork_diff_panel_ui(page, api, admin_api, fixtures):
    tool = (fixtures.get("tools") or [{}])[0]
    tool_id = str(tool.get("id") or "")
    assert tool_id, fixtures

    detail = api.get(f"/api/tool/{tool_id}")
    assert detail.status == 200, detail.text
    original = str((detail.json() or {}).get("code") or "")
    assert original.strip()

    system = _system_api(admin_api)
    marker = f"# E2E ui upstream {_suffix()}"
    forked = False
    try:
        assert api.post(f"/api/tool/{tool_id}/fork").status == 200
        forked = True
        changed = system.post(
            f"/api/tool/{tool_id}/save-code",
            json_body={"code": original.rstrip() + "\n" + marker + "\n"},
        )
        assert changed.status == 200, changed.text

        _open_tool_detail(page, tool_id)
        trigger = page.get_by_role("button", name="上游差异")
        trigger.wait_for(state="visible", timeout=15_000)
        trigger.click()

        panel = page.get_by_test_id(S.tool_fork_diff)
        panel.wait_for(state="visible", timeout=15_000)
        wait_until(
            lambda: "上游已改" in panel.inner_text(),
            timeout=15,
            description="上游差异面板应显示文件的变更归因",
        )
        assert marker in panel.inner_text()
        assert page.get_by_test_id(S.tool_flowchart_panel).count() == 0

        panel.get_by_role("button", name="同步上游").first.click()
        wait_until(
            lambda: "已同步" in page.get_by_test_id(S.tool_detail_root).inner_text(),
            timeout=20,
            description="点击同步上游后应显示已同步提示",
        )
    finally:
        if forked:
            api.delete(f"/api/tool/{tool_id}/fork")
        restored = system.post(
            f"/api/tool/{tool_id}/save-code", json_body={"code": original}
        )
        assert restored.status == 200, restored.text


def test_fork_force_overwrite_requires_confirm(page, api, admin_api, fixtures):
    """强制覆盖必须先确认；取消后本地内容不得改变。"""
    tool = (fixtures.get("tools") or [{}])[0]
    tool_id = str(tool.get("id") or "")
    assert tool_id, fixtures

    detail = api.get(f"/api/tool/{tool_id}")
    assert detail.status == 200, detail.text
    original = str((detail.json() or {}).get("code") or "")
    assert original.strip()

    system = _system_api(admin_api)
    suffix = _suffix()
    local_marker = f"# E2E force local {suffix}"
    upstream_marker = f"# E2E force upstream {suffix}"
    forked = False
    try:
        assert api.post(f"/api/tool/{tool_id}/fork").status == 200
        forked = True
        assert api.post(
            f"/api/tool/{tool_id}/save-code",
            json_body={"code": original.rstrip() + "\n" + local_marker + "\n"},
        ).status == 200
        assert system.post(
            f"/api/tool/{tool_id}/save-code",
            json_body={"code": original.rstrip() + "\n" + upstream_marker + "\n"},
        ).status == 200

        _open_tool_detail(page, tool_id)
        page.get_by_role("button", name="上游差异").click()
        panel = page.get_by_test_id(S.tool_fork_diff)
        panel.wait_for(state="visible", timeout=15_000)
        wait_until(
            lambda: "双方都改" in panel.inner_text(),
            timeout=15,
            description="双方都改的文件应提供强制覆盖",
        )

        panel.get_by_role("button", name="强制覆盖").first.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible", timeout=10_000)
        assert "覆盖后本地内容会丢失" in dialog.inner_text()
        dialog.get_by_role("button", name="取消").click()

        current = api.get(f"/api/tool/{tool_id}")
        assert local_marker in str((current.json() or {}).get("code") or ""), "取消后不得覆盖"

        panel.get_by_role("button", name="强制覆盖").first.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible", timeout=10_000)
        dialog.get_by_role("button", name="强制覆盖").click()
        wait_until(
            lambda: "已同步" in page.get_by_test_id(S.tool_detail_root).inner_text(),
            timeout=20,
            description="确认后应完成强制覆盖",
        )
        after = api.get(f"/api/tool/{tool_id}")
        assert upstream_marker in str((after.json() or {}).get("code") or "")
    finally:
        if forked:
            api.delete(f"/api/tool/{tool_id}/fork")
        restored = system.post(
            f"/api/tool/{tool_id}/save-code", json_body={"code": original}
        )
        assert restored.status == 200, restored.text


def test_fork_diff_unknown_state_offers_force_and_rebuild(page, api, fixtures):
    """旧副本缺少基准时：展示 unknown 归因，提供强制覆盖与「重建对比基准」。"""
    tool = (fixtures.get("tools") or [{}])[0]
    tool_id = str(tool.get("id") or "")
    user_id = str((fixtures.get("user") or {}).get("id") or "")
    assert tool_id and user_id, fixtures

    forked = False
    try:
        assert api.post(f"/api/tool/{tool_id}/fork").status == 200
        forked = True

        # 模拟 V5 之前的旧副本：文件与私有 registry 条目都在，只缺 fork-base。
        base_dir = (
            Path(os.environ["SOTABAND_HOME"]) / user_id / "fork-base" / "tools" / tool_id
        )
        assert base_dir.is_dir(), f"缺少 fork 基准目录：{base_dir}"
        shutil.rmtree(base_dir)

        status = api.get(f"/api/tool/{tool_id}/fork-status")
        assert status.status == 200, status.text
        status_payload = status.json() or {}
        assert status_payload.get("base_available") is False, status_payload
        assert status_payload.get("upstream_changed") is True, status_payload

        _open_tool_detail(page, tool_id)
        trigger = page.get_by_role("button", name="上游差异")
        trigger.wait_for(state="visible", timeout=15_000)
        trigger.click()

        panel = page.get_by_test_id(S.tool_fork_diff)
        panel.wait_for(state="visible", timeout=15_000)
        wait_until(
            lambda: "无法判断" in panel.inner_text(),
            timeout=15,
            description="缺少基准时应显示 unknown 归因",
        )
        assert "该副本缺少对比基准" in panel.inner_text()
        assert panel.get_by_role("button", name="强制覆盖").count() >= 1
        assert "同步上游" not in panel.inner_text()

        panel.get_by_test_id(S.tool_fork_diff_rebuild_base).click()
        wait_until(
            lambda: "已按当前上游重建基准" in panel.inner_text(),
            timeout=20,
            description="重建基准后应给出成功提示",
        )
        rebuilt = api.get(f"/api/tool/{tool_id}/fork-status")
        assert rebuilt.status == 200, rebuilt.text
        assert (rebuilt.json() or {}).get("base_available") is True, rebuilt.text
    finally:
        if forked:
            api.delete(f"/api/tool/{tool_id}/fork")
