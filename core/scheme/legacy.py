"""Compatibility at the document boundary only. Never revive the old policy engine."""

from dataclasses import dataclass
from typing import Literal

from pydantic import Field, NonNegativeInt

from core.scheme.models import Model, RoleBinding, TaskScheme

Level = Literal["R0", "R1", "R2", "R3"]
DEFAULT_ACTIONS = ("move_body", "leave_route")


class LegacyPolicy(Model):
    max_risk_level: Level = "R1"
    forbidden_actions: list[str] = Field(default_factory=lambda: list(DEFAULT_ACTIONS))
    mission_timeout_ms: int = Field(default=60000, gt=0, strict=True)
    max_review_iterations: int = Field(default=2, ge=0, strict=True)
    action_cooldowns: dict[str, NonNegativeInt] = Field(default_factory=dict)


class LegacyRole(RoleBinding):
    state_isolation: Literal["stateless_shared", "per_mission", "stateful_resident"] = "per_mission"
    max_risk_level: Level = "R0"


@dataclass(frozen=True)
class MigrationReport:
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    policy: LegacyPolicy | None = None
    roles: dict[str, LegacyRole] | None = None


def migrate_legacy_scheme(data):
    roles = data.get("roles")
    if not isinstance(roles, dict):
        return TaskScheme.model_validate(data)
    if "policy_ceiling" not in data and not any(
        isinstance(b, dict) and ("max_risk_level" in b or b.get("state_isolation") == "per_mission")
        for b in roles.values()
    ):
        return TaskScheme.model_validate(data)
    if "execution_limits" in data:
        raise ValueError("旧版方案不能同时声明 execution_limits，请核对超时配置")
    body = dict(data)
    policy = LegacyPolicy.model_validate(body.pop("policy_ceiling", {}))
    bindings = {key: LegacyRole.model_validate(b) for key, b in roles.items()}
    body["roles"] = {
        key: {
            **b.model_dump(exclude={"max_risk_level"}),
            "state_isolation": "per_run"
            if b.state_isolation == "per_mission"
            else b.state_isolation,
        }
        for key, b in bindings.items()
    }
    body["execution_limits"] = {"timeout_ms": policy.mission_timeout_ms}
    scheme = TaskScheme.model_validate(body)
    errors = []
    actions = set(policy.forbidden_actions)
    bound = {tid for b in bindings.values() for tid in b.allowed_tools}
    if (actions and actions != set(DEFAULT_ACTIONS)) or bound.intersection(actions):
        errors.append("请人工迁移 forbidden_actions 动作限制")
    if policy.action_cooldowns:
        errors.append("请人工迁移 action_cooldowns 冷却规则")
    if policy.max_risk_level != "R1" or any(b.max_risk_level != "R0" for b in bindings.values()):
        errors.append("请人工核对 max_risk_level 风险上限")
    if policy.max_review_iterations != 2:
        errors.append("请人工迁移 max_review_iterations 复核规则")
    scheme._migration = MigrationReport(
        ("旧 V1 已转换为 Run 格式，请核对工具、审批与服务依赖",), tuple(errors), policy, bindings
    )
    return scheme


def preserve_policy(scheme):
    """Keep a blocked draft editable without discarding its original restrictions."""
    report = scheme._migration
    body = scheme.model_dump()
    timeout = body.pop("execution_limits")["timeout_ms"]
    body["policy_ceiling"] = {**report.policy.model_dump(), "mission_timeout_ms": timeout}
    for role, binding in body["roles"].items():
        if binding["state_isolation"] == "per_run":
            binding["state_isolation"] = "per_mission"
        if role in report.roles:
            binding["max_risk_level"] = report.roles[role].max_risk_level
    return body
