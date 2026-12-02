"""数据集查找：平台 get_dataset_info 对应 id 命中和未知 id 的明确失败。

name/id 精确匹配的核心实现由 `tests/test_dataset_lookup_exact.py` 覆盖；
平台 `get_dataset_info` 只接受资源 id，因此这里不伪造 name 查询成功。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e


def _platform_call(api, tool: str, args: dict, session_id: str = "e2e-dataset-lookup"):
    response = api.post(
        "/api/chat/platform-call",
        json_body={"tool": tool, "args": args, "session_id": session_id},
    )
    assert response.status == 200, response.text
    payload = response.json() or {}
    if payload.get("status") == "pending":
        confirm = payload.get("confirm") or {}
        confirmed = api.post(
            "/api/chat/platform-call/confirm",
            json_body={
                "opId": confirm.get("op_id"),
                "token": confirm.get("token"),
                "fingerprint": confirm.get("fingerprint"),
            },
        )
        assert confirmed.status == 200, confirmed.text
        return confirmed.json() or {}
    return payload


def test_platform_dataset_lookup_by_id_and_unknown(api, fixtures):
    dataset = (fixtures.get("datasets") or [])[0]
    dataset_id = dataset["id"]

    found = _platform_call(api, "get_dataset_info", {"resource_id": dataset_id})
    assert dataset_id in str(found), found

    missing = _platform_call(
        api, "get_dataset_info", {"resource_id": "e2e-not-exists-dataset"}
    )
    assert "error" in str(missing).lower() or "不存在" in str(missing), missing
