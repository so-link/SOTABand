import math

from core.mission.models import now_ms
from core.policy.models import PolicyDecision
from core.user_db import sqlite3


def allow(params=None):
    return PolicyDecision(allowed=True, code="OK", sanitized_params=params or {})


def deny(code="POLICY_FORBIDDEN", reason=""):
    return PolicyDecision(allowed=False, code=code, reason=reason or code)


def _valid(value, rule, model):
    if isinstance(rule, list):
        if len(rule) == 2 and all(type(x) in (int, float) for x in rule):
            rule = {"min": rule[0], "max": rule[1]}
        else:
            rule = {"enum": rule}
    if not isinstance(rule, dict) or not rule:
        return False
    if "by_model" in rule:
        return _valid(value, rule["by_model"].get(model), model)
    if "enum" in rule:
        return any(type(value) is type(v) and value == v for v in rule["enum"])
    if not set(rule).intersection({"min", "max", "minimum", "maximum"}):
        return model in rule and _valid(value, rule[model], model)
    return (
        type(value) in (int, float)
        and math.isfinite(value)
        and rule.get("min", rule.get("minimum", -math.inf))
        <= value
        <= rule.get("max", rule.get("maximum", math.inf))
    )


def _params(tool, params, meta, model):
    bounds = dict(meta.param_bounds)
    if meta.controlled and params.keys() & {
        "mission_id",
        "authority_epoch",
        "request_id",
        "step_id",
        "raw_binding",
        "command",
        "topic",
    }:
        return False
    if "by_model" in bounds:
        by_model = bounds.pop("by_model")
        if model not in by_model:
            return False
        bounds.update(by_model[model])
    for name, rule in bounds.items():
        if name in params and not _valid(params[name], rule, model):
            return False
        if name not in params and isinstance(rule, dict) and rule.get("required"):
            return False
    if tool in {"ptz_move", "ptz_zoom", "ptz_position_set", "ptz_center"}:
        fields = {
            "ptz_move": {"direction", "duration_ms", "speed"},
            "ptz_zoom": {"direction", "duration_ms"},
            "ptz_position_set": {"p", "t", "z"},
            "ptz_center": set(),
        }
        if params.keys() - {"channel", "sn"} - fields[tool]:
            return False
        ch = params.get("channel")
        if type(ch) is not int or ch not in (1, 2, 3):
            return False
        if tool == "ptz_position_set":
            if not (params.keys() & {"p", "t", "z"}):
                return False
            if model == "K40T":
                ranges = {"p": [-180, 180], "t": [-90, 30], "z": [1, 160]}
            elif model in ("HM", "HM2", "HM3"):
                ranges = {"p": [0, 360], "t": [-90, 90], "z": [1, 32]}
                if (ch == 3 or model == "HM3") and "z" in params:
                    return False
            else:
                ranges = bounds
            return all(
                _valid(params[k], ranges.get(k), model) for k in ("p", "t", "z") if k in params
            )
        if tool in {"ptz_move", "ptz_zoom"}:
            directions = (
                ["up", "down", "left", "right"] if tool == "ptz_move" else ["in", "out", "stop"]
            )
            return (
                params.get("direction") in directions
                and (tool != "ptz_zoom" or ch != 3)
                and type(params.get("duration_ms")) is int
                and 100 <= params["duration_ms"] <= 500
                and type(params.get("speed", 20)) is int
                and 1 <= params.get("speed", 20) <= 100
            )
    return True


class PolicyEngine:
    def __init__(
        self, scheme, tools, authority, cooldown, *, device_model="", global_max="R1", audit=None
    ):
        self.scheme = scheme
        self.tools = tools
        self.authority = authority
        self.cooldown = cooldown
        self.device_model = device_model
        self.global_max = global_max
        self.audit = audit

    def _bound(self, agent, role):
        binding = self.scheme.roles.get(role)
        return binding and binding.agent_id == agent

    def _record(self, result, env, **details):
        if self.audit:
            self.audit.record(
                "policy_allowed" if result.allowed else "policy_denied",
                env.get("mission_id"),
                env.get("alert_id"),
                code=result.code,
                **details,
            )
        return result

    def authorize_bus_call(
        self, caller_agent_id, caller_role, target_agent_id, target_role, method, kind, envelope
    ):
        valid = (
            self._bound(caller_agent_id, caller_role)
            and self._bound(target_agent_id, target_role)
            and envelope.get("scheme_id", self.scheme.scheme_id) == self.scheme.scheme_id
            and any(
                edge.from_role == caller_role
                and edge.to_role == target_role
                and edge.kind == kind
                and method in (edge.methods if kind == "rpc" else edge.channels)
                for edge in self.scheme.edges
            )
        )
        return self._record(
            allow() if valid else deny(),
            envelope,
            caller=caller_role,
            target=target_role,
            method=method,
            kind=kind,
        )

    def authorize_tool_call(
        self, caller_agent_id, caller_role, tool_id, params, envelope, device_capabilities
    ):
        decision = self._tool(
            caller_agent_id, caller_role, tool_id, dict(params), envelope, device_capabilities
        )
        return self._record(decision, envelope, caller=caller_role, tool_id=tool_id)

    def _tool(self, agent, role, tid, params, env, capabilities):
        meta = self.tools.get(tid)
        if not meta:
            return deny()
        if meta.risk_level == "SAFE":
            return allow(params)
        if (
            not self._bound(agent, role)
            or env.get("scheme_id", self.scheme.scheme_id) != self.scheme.scheme_id
        ):
            return deny()
        b = self.scheme.roles[role]
        ceiling = self.scheme.policy_ceiling
        if (
            tid not in b.allowed_tools
            or meta.risk_level == "R3"
            or meta.risk_level > min(self.global_max, b.max_risk_level, ceiling.max_risk_level)
        ):
            return deny()
        if (meta.allowed_callers or meta.risk_level in {"R1", "R2"}) and not {
            agent,
            role,
        }.intersection(meta.allowed_callers):
            return deny()
        if meta.requires_authority:
            check = self.authorize_action_dispatch(
                tid,
                params,
                env.get("authority_epoch"),
                mission_id=env.get("mission_id"),
                deadline_ms=env.get("deadline_ms"),
            )
            if not check.allowed or not env.get("mission_id"):
                return check if not check.allowed else deny("CONTROL_REQUIRED")
        forbidden = {
            "move_body",
            "leave_route",
            *ceiling.forbidden_actions,
            *env.get("forbidden_actions", []),
        }
        if tid in forbidden or str(params.get("action")) in forbidden:
            return deny()
        if set(meta.requires_capabilities) - set(capabilities):
            return deny("ACTION_UNSUPPORTED")
        if tid in {"ptz_move", "ptz_zoom"}:
            params.setdefault("duration_ms", 300)
        try:
            if not _params(tid, params, meta, self.device_model):
                return deny("INVALID_PARAMS")
        except (ValueError, TypeError, OverflowError, AttributeError):
            return deny("INVALID_PARAMS")
        if (
            meta.controlled
            or meta.cooldown_ms
            or meta.rate_limit_per_min
            or tid in ceiling.action_cooldowns
        ):
            try:
                if not self.cooldown.consume(
                    tid,
                    max(meta.cooldown_ms, ceiling.action_cooldowns.get(tid, 0)),
                    meta.rate_limit_per_min,
                ):
                    return deny("RATE_LIMITED")
            except (OSError, sqlite3.Error):
                return deny("STORAGE_FAILURE")
        return allow(params)

    def authorize_action_dispatch(
        self, tool_id, params, authority_epoch, *, mission_id=None, deadline_ms=None
    ):
        meta = self.tools.get(tool_id)
        if not meta:
            return deny()
        if meta.risk_level == "SAFE":
            return allow(params)
        state = self.authority.state
        if state.yield_reason == "ESTOP":
            return deny("ESTOP")
        if deadline_ms is not None and deadline_ms <= now_ms():
            return deny("EXPIRED")
        if (
            state.status != "LOCAL_HELD"
            or type(authority_epoch) is not int
            or state.authority_epoch != authority_epoch
            or not state.holder_mission_id
            or (mission_id is not None and mission_id != state.holder_mission_id)
        ):
            return deny("CONTROL_REQUIRED")
        return allow(params)
