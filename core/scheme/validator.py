class SchemeValidator:
    """接收已经定位到实现文件的 Agent / Tool 元数据映射。"""

    def __init__(self, agents, tools, capabilities=()):
        self.agents = agents
        self.tools = tools
        self.capabilities = set(capabilities)

    def validate(self, schemes):
        errors = list(self.issues(schemes))
        if errors:
            raise ValueError(" / ".join(errors))

    def issues(self, schemes):
        """按方案、角色汇总所有错误，启用与板端加载共用同一套检查。"""
        triggers, ids, dogs = set(), set(), set()
        for s in schemes:
            if not s.enabled:
                continue
            if (
                not all(t.strip() for t in s.trigger_types)
                or len(set(s.trigger_types)) != len(s.trigger_types)
                or not s.trigger_types
                or triggers.intersection(s.trigger_types)
                or s.scheme_id in ids
            ):
                yield f"方案或触发类型冲突 {s.scheme_id} {s.trigger_types}"
            triggers.update(s.trigger_types)
            ids.add(s.scheme_id)
            if s.entry_role not in s.roles or len({b.agent_id for b in s.roles.values()}) != len(
                s.roles
            ):
                yield f"{s.scheme_id} 入口缺失或角色身份不唯一"
            for edge in s.edges:
                if edge.from_role not in s.roles or edge.to_role not in s.roles:
                    yield f"协作边引用未知角色 {edge.from_role} → {edge.to_role}"
                elif not (edge.methods if edge.kind == "rpc" else edge.channels):
                    yield f"协作边缺少方法或频道 {edge.from_role} → {edge.to_role}"
            available = set(s.roles)
            for role, b in s.roles.items():
                agent = self.agents.get(b.agent_id)
                if not agent:
                    yield f"缺失 Agent {b.agent_id}"
                    continue
                if agent.boundary_role != "none":
                    available.add(agent.boundary_role)
                if agent.boundary_role == "dog_coordinator":
                    dogs.add(b.agent_id)
                required = set(agent.capabilities_required)
                for tid in b.allowed_tools:
                    t = self.tools.get(tid)
                    if not t:
                        yield f"缺失 Tool {tid}"
                        continue
                    required.update(t.requires_capabilities)
                    if (
                        t.tool_class == "hardware_exclusive"
                        and agent.boundary_role != "dog_coordinator"
                    ):
                        yield f"{role} 的硬件工具必须绑定狗端协调边界 {tid}"
                    if t.risk_level != "SAFE" and t.risk_level > min(
                        b.max_risk_level, s.policy_ceiling.max_risk_level
                    ):
                        yield f"{role} 工具风险越界 {tid}"
                    if (
                        t.risk_level != "SAFE"
                        and (t.allowed_callers or t.risk_level in {"R1", "R2"})
                        and not {role, b.agent_id}.intersection(t.allowed_callers)
                    ):
                        yield f"动作调用者未授权 {role} / {tid}"
                if missing := required - self.capabilities:
                    yield f"{role} ACTION_UNSUPPORTED {sorted(missing)}"
            if set(s.infra_deps) - available:
                yield f"缺失基础设施角色 {sorted(set(s.infra_deps) - available)}"
        if len(dogs) > 1:
            yield "整机仅允许一个狗端协调边界"
