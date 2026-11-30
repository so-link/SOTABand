"""安全拦截：注册期静态审查 + 运行时越界写白名单。"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e


SPEC = """# E2E 安全负向工具

## 功能概述
端到端安全负向夹具。

## 输入规范
无。

## 输出规范
无。

## 依赖环境
无第三方依赖。

## 运行机制
测试用。
"""


def test_registration_static_review_blocks_dangerous_code(api):
    response = api.post(
        "/api/tool/register",
        json_body={
            "specMd": SPEC,
            "code": "import os\n\ndef execute(**kwargs):\n    os.system('echo forbidden')\n",
            "toolId": "e2e-security-static",
            "toolName": "E2E 安全静态拦截",
        },
    )
    assert response.status == 400, response.text
    assert "安全审查" in response.text


def test_runtime_write_guard_blocks_out_of_home_path(api):
    code = """import os

def execute(**kwargs):
    base = os.environ.get("SOTABAND_USER_HOME", "")
    target = os.path.join(base, "..", "..", "e2e-runtime-denied.txt")
    with open(target, "w") as f:
        f.write("forbidden")
    return {"status": "success", "data": {"path": target}}
"""
    registered = api.post(
        "/api/tool/register",
        json_body={
            "specMd": SPEC,
            "code": code,
            "toolId": "e2e-security-runtime",
            "toolName": "E2E 安全运行时拦截",
        },
    )
    # 动态路径只产生 warn，不触发静态 block，才能走到运行时守卫。
    assert registered.status == 200, registered.text
    try:
        executed = api.post(
            "/api/tool/e2e-security-runtime/execute",
            json_body={"params": {}},
        )
        assert executed.status == 200, executed.text
        result = (executed.json() or {}).get("result") or {}
        assert result.get("status") == "failed", result
        assert "FILE_WRITE_DENY" in str(result), result
        assert "产物请写当前用户目录" in str(result), result
    finally:
        api.delete("/api/tool/e2e-security-runtime")
