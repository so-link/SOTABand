"""工具层错误码与映射。

契约出处：《机器狗智能体工具ToolSchema规范(1).md》第 1.3 节。
规则：直接使用文档枚举，不自造新码；设备扩展错误放 data.raw_diagnostic。
"""
from __future__ import annotations

# 工具层 17 个统一错误码
TOOL_ERRORS = (
    "INVALID_PARAMS", "EXPIRED", "DUPLICATE_REQUEST", "RATE_LIMITED",
    "ACTION_UNSUPPORTED", "NOT_ONLINE", "CONTROL_REQUIRED", "CONTROL_OCCUPIED",
    "LOCAL_PRIORITY", "PRECONDITION_FAILED", "SDK_REJECTED", "TIMEOUT",
    "SUPERSEDED", "MEDIA_FAILED", "CONFIG_SCOPE_ERROR", "UNSUPPORTED_VERSION",
    "INTERNAL_ERROR",
)

# 设备扩展错误（放 data.raw_diagnostic，不吞掉）
DEVICE_ERRORS = (
    "INVALID_STATE", "DEVICE_AUTH_FAILED", "DEVICE_OFFLINE", "SDK_RESPONSE_ERROR",
)

# 真机 1.3.0 本地 HTTP 实测返回、但不在工具层 17 码内的网关错误码；
# 映射到语义最接近的工具层码，不新增自定义码。
# 出处：2026-12-24 板卡实测 —— 400 {"code":"INVALID_ID"}、401 UNAUTHORIZED、
# 404 {"code":"NOT_FOUND"}。
GATEWAY_CODE_MAP = {
    "INVALID_ID": "INVALID_PARAMS",
    "UNAUTHORIZED": "PRECONDITION_FAILED",
    "NOT_FOUND": "PRECONDITION_FAILED",
}

# 可重试的错误码（危险动作的 TIMEOUT 例外，由调用方覆盖为不可重试）
_RETRYABLE = frozenset({"EXPIRED", "RATE_LIMITED", "NOT_ONLINE", "MEDIA_FAILED"})


def is_retryable(code: str, *, dangerous: bool = False) -> bool:
    """按错误码判断是否可重试；危险动作的 TIMEOUT 一律不可重试。"""
    if code == "TIMEOUT":
        return not dangerous
    return code in _RETRYABLE


def map_http(status_code: int) -> tuple[str, bool]:
    """本地 HTTP 状态码 → (工具层错误码, 是否可重试)。"""
    if status_code == 400:
        return "INVALID_PARAMS", False
    if status_code == 401:
        return "PRECONDITION_FAILED", False   # 令牌无效，需人工修复
    if status_code == 403:
        return "PRECONDITION_FAILED", False   # 非本机访问，需检查部署位置
    if status_code == 404:
        return "PRECONDITION_FAILED", False   # 无该回执缓存
    if status_code == 413:
        return "INVALID_PARAMS", False        # 载荷过大
    if status_code == 415:
        return "INVALID_PARAMS", False        # 内容类型错误
    if status_code == 429:
        return "RATE_LIMITED", True           # 队列满
    if status_code == 503:
        return "NOT_ONLINE", True             # 网关关闭中
    if status_code == 504:
        return "TIMEOUT", False               # 分发超时，结果未知
    return "INTERNAL_ERROR", False


def normalize(code: str | None) -> str:
    """把网关返回的 code 归一化到工具层枚举；未知值归 INTERNAL_ERROR。"""
    if isinstance(code, str):
        if code in TOOL_ERRORS:
            return code
        if code in GATEWAY_CODE_MAP:
            return GATEWAY_CODE_MAP[code]
    return "INTERNAL_ERROR"
