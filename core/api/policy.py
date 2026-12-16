"""系统 API 的执行权限。板端按实际主体和已知实现放行，未知 API 一律拒绝。"""

import logging
import os
import re
from contextvars import ContextVar

from config.settings import settings

logger = logging.getLogger("sotaband.core.policy")

denial_reporter = ContextVar("api_denial_reporter", default=None)

_READS = {
    "api-data-list": ("api_data", "ApiDataList"),
    "api-data-get": ("api_data", "ApiDataGet"),
    "api-model-get": ("api_model", "ApiModelGet"),
    "api-tool-list": ("api_tool", "ApiToolList"),
}


# 数据集枚举限设备宿主。业务 Agent 及其派生工具按名称读取，不需要全量目录。
_AGENT_READS = frozenset({"api-data-get", "api-model-get", "api-tool-list"})


def check_system_api_allowed(
    api_id: str, mode: str, caller_agent_id: str | None, *, spec: dict | None = None
) -> None:
    if mode == "workbench":
        return
    expected = _READS.get(api_id)

    if (
        mode == "onboard"
        and expected
        and (
            caller_agent_id is None
            or (api_id in _AGENT_READS and re.fullmatch(r"[a-zA-Z0-9_-]+", caller_agent_id))
        )
    ):
        module, cls = expected
        if spec is None or (
            spec.get("impl_module") == "core.api.implementations." + module
            and spec.get("impl_class") == cls
            and spec.get("impl_method") == "call"
        ):
            return
    logger.warning("system_api_denied mode=%s caller=%r api=%r", mode, caller_agent_id, api_id)
    if report := denial_reporter.get():
        report(api_id)
    raise PermissionError(f"{mode} 禁止调用系统 API {api_id}")


def authorize(spec: dict) -> None:
    check_system_api_allowed(
        spec.get("id", ""), settings.runtime.mode, os.getenv("SOTABAND_AGENT_ID"), spec=spec
    )
