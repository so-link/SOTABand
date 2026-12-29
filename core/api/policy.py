"""系统 API 的执行权限。无头模式按实际主体和已知实现放行，未知 API 一律拒绝。"""

import json
import logging
import os
import re
import sys
from contextvars import ContextVar

from config.settings import settings

logger = logging.getLogger("sotaband.core.api.policy")

denial_reporter = ContextVar("api_denial_reporter", default=None)

_READS = {
    "api-data-list": ("api_data", "ApiDataList"),
    "api-data-get": ("api_data", "ApiDataGet"),
    "api-model-get": ("api_model", "ApiModelGet"),
    "api-tool-list": ("api_tool", "ApiToolList"),
}


_AGENT_READS = frozenset({"api-data-get", "api-model-get", "api-tool-list"})


def deployment_apis(deployment, agent_id=None, *, tool=False):
    """A configured list replaces defaults. Child tools never inherit service grants."""
    if "api_permissions" not in deployment.model_fields_set:
        return sorted(_AGENT_READS if agent_id or tool else _READS)
    policy = deployment.api_permissions
    if set(policy.host).union(*policy.services.values()) - _READS.keys():
        raise ValueError("unsupported system API")
    if tool:
        return []
    if agent_id is None:
        return list(policy.host)
    sid = next((s.service_id for s in deployment.services if s.agent_id == agent_id), None)
    return list(policy.services.get(sid, ()))


def _allowed(caller):
    from core.resource.governance import active_release

    if _child and caller == _caller() and caller.startswith("tool_node:"):
        ids = json.loads(os.getenv("SOTABAND_API_PERMISSIONS", "[]"))
        return ids if isinstance(ids, list) else ()
    if caller is not None and not re.fullmatch(r"[a-zA-Z0-9_-]+", caller):
        return ()
    if release := active_release():
        return release.api_ids(caller)
    if caller is not None and "SOTABAND_API_PERMISSIONS" in os.environ:
        if not _child or caller != _caller():
            return ()
        ids = json.loads(os.environ["SOTABAND_API_PERMISSIONS"])
        return ids if isinstance(ids, list) else ()
    return _READS if caller is None else _AGENT_READS


# 无头模式身份属于进程，不随请求或线程改变。空字符串表示无权调用，只有宿主返回 None。
_host_pid = None
_child = None
_protected = (
    "SOTABAND_AGENT_ID",
    "SOTABAND_TOOL_CONTEXT",
    "SOTABAND_MODE",
    "SOTABAND_RESOURCE_SCOPE",
    "SOTABAND_API_PERMISSIONS",
)


def bind_host(active: bool):
    global _host_pid
    if active and (_child or _child_marked()):
        raise PermissionError("子进程不能声明宿主身份")
    _host_pid = os.getpid() if active else None


def _child_marked():
    return any(
        k in os.environ
        for k in (
            "SOTABAND_AGENT_ID",
            "SOTABAND_TOOL_CONTEXT",
            "TOOL_DIR",
            "SOTABAND_CHILD_PROCESS",
        )
    )


def _env_caller(tool_id=None):
    aid = os.getenv("SOTABAND_AGENT_ID", "")
    if tool_id or "SOTABAND_TOOL_CONTEXT" in os.environ or "TOOL_DIR" in os.environ:
        try:
            ctx = json.loads(os.getenv("SOTABAND_TOOL_CONTEXT", ""))
        except ValueError:
            return ""
        if (
            not isinstance(ctx, dict)
            or ctx.get("caller_agent_id") != aid
            or not isinstance(ctx.get("tool_id"), str)
            or not ctx["tool_id"].strip()
            or not isinstance(ctx.get("caller_role"), str)
            or (tool_id and ctx["tool_id"] != tool_id)
        ):
            return ""
        if ctx.get("caller_kind") == "tool_node":
            if aid or not ctx.get("run_id") or not ctx.get("node_id"):
                return ""
            return "tool_node:" + ctx["tool_id"]
    return aid if re.fullmatch(r"[a-zA-Z0-9_-]+", aid) else ""


def bind_child(agent_id: str, tool_id: str | None = None):
    """在加载业务代码前只绑定一次，并保护授权依赖的进程环境。"""
    global _child
    if not agent_id and tool_id:
        agent_id = "tool_node:" + tool_id
    if _child or _host_pid or not agent_id or _env_caller(tool_id) != agent_id:
        raise PermissionError("无头模式子进程身份无效")
    _child = (agent_id, tuple(os.getenv(k) for k in _protected))

    def guard(event, args):
        if event in ("os.putenv", "os.unsetenv") and os.fsdecode(args[0]) in _protected:
            raise PermissionError("禁止修改无头模式身份与运行模式")

    sys.addaudithook(guard)


def _caller():
    if _child:
        aid, values = _child
        return aid if tuple(os.getenv(k) for k in _protected) == values else ""
    if _child_marked():
        return _env_caller()
    return None if _host_pid == os.getpid() else ""


def check_system_api_allowed(
    api_id: str, mode: str, caller_agent_id: str | None, *, spec: dict | None = None
) -> None:
    if mode == "workbench":
        return
    expected = _READS.get(api_id)

    if mode == "onboard" and expected and api_id in _allowed(caller_agent_id):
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
    mode = "onboard" if _child else settings.runtime.mode
    if mode != "workbench":
        check_system_api_allowed(spec.get("id", ""), mode, _caller(), spec=spec)
