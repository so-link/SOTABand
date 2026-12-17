"""目标人证据补全 03 模块接口文档契约测试。

校验 docs/person-evidence-03-api.md：
- 所有 ```json 示例块可被标准 JSON 解析；
- 不引入设备标识字段（本阶段固定为璇玑）；
- 三个对外端点、预警状态、关键原因码与配置项存在。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

DOC_PATH = Path(__file__).resolve().parents[1] / "docs" / "person-evidence-03-api.md"


@pytest.fixture(scope="module")
def doc_text() -> str:
    return DOC_PATH.read_text(encoding="utf-8")


def _json_blocks(text: str) -> list[str]:
    return re.findall(r"```json\n(.*?)\n```", text, re.S)


def test_doc_exists_and_json_examples_are_valid(doc_text: str):
    blocks = _json_blocks(doc_text)
    assert len(blocks) >= 10, f"接口文档中的 JSON 示例过少: {len(blocks)}"
    errors: list[str] = []
    for idx, block in enumerate(blocks, start=1):
        try:
            json.loads(block)
        except Exception as exc:  # noqa: BLE001 - 汇总后统一断言
            errors.append(f"json block #{idx}: {exc}")
    assert not errors, "\n".join(errors)


def test_doc_has_no_device_identifier_fields(doc_text: str):
    assert "robot_id" not in doc_text
    assert not re.search(r"(?<![A-Za-z0-9_])sn(?![A-Za-z0-9_])", doc_text, re.IGNORECASE), (
        "接口文档不应出现设备标识字段 sn，本版默认固定为璇玑"
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "POST /api/v1/alerts",
        "/api/v1/alerts/{alert_id}/evidence",
        "GET /api/v1/alerts/{alert_id}",
        "/api/v1/robot/control/leases",
        "/api/v1/actions",
    ],
)
def test_doc_declares_endpoints(doc_text: str, endpoint: str):
    assert endpoint in doc_text


@pytest.mark.parametrize(
    "state",
    [
        "RECEIVED",
        "JUDGING",
        "CONTROL_REQUESTING",
        "DISPATCHED",
        "REEVALUATING",
        "EVIDENCE_COMPLETE",
        "MANUAL_REVIEW",
    ],
)
def test_doc_declares_alert_states(doc_text: str, state: str):
    assert f"`{state}`" in doc_text


@pytest.mark.parametrize(
    "reason_code",
    [
        "BODY_PARTIAL",
        "OFF_CENTER",
        "STALE_FRAME",
        "RECAPTURE_SUCCEEDED",
        "TARGET_NOT_CONFIRMED",
        "TARGET_MISMATCH",
        "MAX_RECAPTURE_REACHED",
        "VLM_UNAVAILABLE",
        "CONTROL_OCCUPIED",
        "LOCAL_PRIORITY",
        "ACTION_UNSUPPORTED",
        "ACTION_RESULT_TIMEOUT",
        "EVIDENCE_INTEGRITY_FAILED",
    ],
)
def test_doc_declares_reason_codes(doc_text: str, reason_code: str):
    assert reason_code in doc_text


def test_doc_declares_stage0_sync_items(doc_text: str):
    # 路径参数权威值 & 迟到回调返回终态
    assert "路径中的 `alert_id` 为权威值" in doc_text
    assert "统一返回 `code=0` + 当前终态 `disposition`" in doc_text
    # 可选 VLM 端点配置
    for key in (
        "EVIDENCE_VLM_BASE_URL",
        "EVIDENCE_VLM_API_KEY",
        "PERSON_EVIDENCE_04_BASE_URL",
        "PERSON_EVIDENCE_CALLBACK_BASE_URL",
    ):
        assert f"`{key}`" in doc_text
    # 持久化路径约定
    assert "person-evidence/alerts.json" in doc_text
    assert "person-evidence/<alert_id>/" in doc_text
