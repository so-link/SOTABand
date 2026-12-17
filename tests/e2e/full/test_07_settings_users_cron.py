"""设置/用户管理/定时任务：管理员页面与列表渲染。"""

from __future__ import annotations

import re

import pytest

from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e


def test_admin_settings_and_users_pages(page_factory, admin_token, fixtures):
    page = page_factory(admin_token)
    page.get_by_test_id(S.open_settings).click()
    page.get_by_test_id(S.settings_root).wait_for(state="visible", timeout=15_000)

    page.get_by_test_id(S.open_users).click()
    users_root = page.get_by_test_id(S.users_root)
    users_root.wait_for(state="visible", timeout=15_000)
    user = (fixtures.get("user") or {}).get("username") or ""
    if user:
        wait_until(
            lambda: user in users_root.inner_text(),
            timeout=15,
            description="用户列表应加载出 E2E 普通用户",
        )


def test_settings_max_tokens_fields_from_api(page_factory, admin_token):
    """最大输出 tokens 上限 / 生成模型上限由 GET /api/config/llm 回显到表单。"""
    page = page_factory(admin_token)
    with page.expect_response(
        lambda r: r.url.endswith("/api/config/llm") and r.request.method == "GET",
        timeout=15_000,
    ) as resp_info:
        page.get_by_test_id(S.open_settings).click()
    page.get_by_test_id(S.settings_root).wait_for(state="visible", timeout=15_000)
    assert resp_info.value.status == 200, resp_info.value.status
    cfg = resp_info.value.json()
    assert "max_tokens" in cfg and "max_tokens_override" in (cfg.get("gen") or {}), cfg

    limit_input = page.locator(
        "label", has_text=re.compile(r"^最大输出 tokens 上限$")
    ).locator("xpath=following-sibling::input")
    gen_input = page.locator(
        "label", has_text=re.compile(r"^生成模型最大输出 tokens（可选）$")
    ).locator("xpath=following-sibling::input")
    wait_until(
        lambda: limit_input.count() == 1
        and limit_input.input_value() == str(cfg["max_tokens"]),
        timeout=10,
        description="全局上限输入框应回显 max_tokens",
    )
    expected_gen = (
        str(cfg["gen"]["max_tokens_override"])
        if cfg["gen"].get("max_tokens_override")
        else ""
    )
    wait_until(
        lambda: gen_input.count() == 1 and gen_input.input_value() == expected_gen,
        timeout=10,
        description="生成模型上限输入框应回显 max_tokens_override",
    )
    settings_text = page.get_by_test_id(S.settings_root).inner_text()
    assert "LLM_MAX_TOKENS" in settings_text, settings_text[:800]
    assert "LLM_GEN_MAX_TOKENS" in settings_text, settings_text[:800]


def test_cron_view_opens_and_lists(page):
    page.get_by_test_id(S.left_tab_resources).click()
    page.get_by_test_id(S.resource_root).wait_for(state="visible", timeout=15_000)
    entry = page.get_by_test_id("cron-jobs-entry")
    entry.wait_for(state="visible", timeout=15_000)
    entry.click()
    root = page.get_by_test_id(S.cron_root)
    root.wait_for(state="visible", timeout=15_000)
    assert "定时任务" in root.inner_text()
