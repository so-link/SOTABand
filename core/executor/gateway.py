"""主进程工具门面和 ToolSchema 结果归一化。"""

import logging
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from core.executor.tool_executor import ToolExecutor
from core.mission.models import now_ms


class ToolResult(BaseModel):
    request_id: str
    mission_id: str
    step_id: str
    tool: str
    phase: Literal["ACCEPTED", "RUNNING", "SUCCEEDED", "FAILED", "REJECTED", "DUPLICATE"]
    final: bool
    code: str
    message: str | None = None
    evidence: Literal["gateway", "sdk", "telemetry", "server"] | None = None
    observed_at: int
    data: Any = {}
    quality: dict = {"status": "WAITING"}
    retryable: bool = False
    warnings: list[str] = []

    @classmethod
    def normalize(cls, tool, env, raw, *, controlled=False):
        raw = raw if isinstance(raw, dict) else {}
        success = raw.get("status") == "success" or raw.get("code") == "OK"
        phase = raw.get("phase") or (
            ("ACCEPTED" if controlled else "SUCCEEDED") if success else "FAILED"
        )
        final = (
            phase not in {"ACCEPTED", "RUNNING"}
            and raw.get("final", not controlled or phase != "SUCCEEDED") is True
        )
        code = raw.get("code") or ("INTERNAL_ERROR" if phase in {"FAILED", "REJECTED"} else "OK")
        if phase in {"SUCCEEDED", "ACCEPTED", "RUNNING"} and code != "OK":
            phase, final = "FAILED", True
        if code == "TIMEOUT":
            final = False
        if (
            controlled
            and phase == "SUCCEEDED"
            and (not final or raw.get("evidence") not in {"server", "telemetry"})
        ):
            phase, final = "RUNNING", False
        if (
            tool == "photo_capture"
            and phase == "SUCCEEDED"
            and (not isinstance(raw.get("data"), dict) or not raw["data"].get("file_id"))
        ):
            phase, final = "RUNNING", False
        if tool == "thermal_measure_once" and (
            not isinstance(raw.get("quality"), dict) or raw["quality"].get("status") != "LIVE"
        ):
            raw = {**raw, "data": None}
            if phase == "SUCCEEDED":
                phase, final = "RUNNING", False
        ids = {
            "tool": tool,
            "request_id": env.get("request_id") or uuid4().hex,
            "mission_id": env.get("mission_id", ""),
            "step_id": env.get("step_id") or env.get("req_id", ""),
        }
        try:
            return cls(
                **ids,
                phase=phase,
                final=final,
                code=code,
                message=raw.get("message"),
                observed_at=raw.get("observed_at", now_ms()),
                data=raw.get("data", {}),
                evidence=raw.get("evidence"),
                quality=raw.get("quality") or {"status": "WAITING"},
                retryable=not controlled and raw.get("retryable", False),
                warnings=raw.get("warnings", []),
            )
        except ValidationError:
            return cls(
                **ids, phase="FAILED", final=True, code="INTERNAL_ERROR", observed_at=now_ms()
            )


class ToolGateway:
    def __init__(self, policy, *, release=None, audit=None, coordinator=None, executor=None):
        self.policy = policy
        self.release = release
        self.audit = audit
        self.coordinator = coordinator
        self.executor = executor

    async def call(
        self, caller_agent_id, caller_role, tool_id, params, envelope, device_capabilities
    ):
        env = dict(envelope)
        env.setdefault("request_id", uuid4().hex)
        decision = self.policy.authorize_tool_call(
            caller_agent_id, caller_role, tool_id, params, env, device_capabilities
        )
        if not decision.allowed:
            return ToolResult.normalize(
                tool_id,
                env,
                {"phase": "REJECTED", "code": decision.code, "message": decision.reason},
            )
        meta = self.policy.tools[tool_id]
        params = decision.sanitized_params

        async def execute():
            if meta.risk_level != "SAFE" and set(meta.requires_capabilities) - set(
                device_capabilities
            ):
                return {"code": "ACTION_UNSUPPORTED", "phase": "REJECTED"}
            if self.executor:
                return await self.executor(tool_id, params, env)
            raw = await ToolExecutor._execute_approved(
                self.release,
                tool_id,
                params,
                env,
                caller_agent_id=caller_agent_id,
                caller_role=caller_role,
            )
            # 子进程只报告被拒的 API，审计归属始终取自本次宿主授权。
            denied = raw.pop("_sb_api_denials", []) if isinstance(raw, dict) else []
            if self.audit and isinstance(denied, list):
                for api_id in denied[:16]:
                    self.audit.record(
                        "policy_denied",
                        env.get("mission_id"),
                        env.get("alert_id"),
                        caller=caller_agent_id,
                        caller_role=caller_role,
                        tool_id=tool_id,
                        api_id=str(api_id)[:128],
                        request_id=env["request_id"],
                        code="POLICY_FORBIDDEN",
                    )
            return raw

        try:
            if meta.risk_level != "SAFE" and (
                meta.requires_authority or meta.tool_class == "hardware_exclusive"
            ):
                if not self.coordinator:
                    raise PermissionError("missing dog coordinator")
                result = await self.coordinator.dispatch(
                    tool_id, params, env, execute, policy=self.policy
                )
            else:
                result = ToolResult.normalize(
                    tool_id, env, await execute(), controlled=meta.controlled
                )
        except TimeoutError:
            result = ToolResult.normalize(tool_id, env, {"code": "TIMEOUT"})
        except Exception as exc:
            logging.getLogger(__name__).exception("工具执行失败")
            result = ToolResult.normalize(
                tool_id, env, {"code": "INTERNAL_ERROR", "message": str(exc)}
            )
        if self.coordinator and not (
            meta.requires_authority or meta.tool_class == "hardware_exclusive"
        ):
            await self.coordinator.report_signal(result.code)
        if not meta.retryable:
            result.retryable = False
        if self.audit:
            self.audit.record(
                "tool_executed",
                result.mission_id,
                env.get("alert_id"),
                tool=tool_id,
                request_id=result.request_id,
                step_id=result.step_id,
                code=result.code,
                phase=result.phase,
                final=result.final,
            )
        return result
