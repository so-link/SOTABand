class SchemeValidator:
    """接收已经定位到实现文件的 Agent / Tool 元数据映射。"""

    def __init__(self, agents, tools, capabilities=(), services=()):
        self.services = {s.service_id for s in services}
        self.agents = agents
        self.tools = tools
        self.capabilities = set(capabilities)

    def validate(self, schemes):
        errors = list(self.issues(schemes))
        if errors:
            raise ValueError(" / ".join(errors))

    def issues(self, schemes):
        """按方案、角色汇总所有错误，启用与板端加载共用同一套检查。"""
        triggers, ids = set(), set()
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
                yield f"{s.scheme_id} 入口缺失或同方案重复绑定 agent_id"
            for edge in s.edges:
                if edge.from_role not in s.roles or edge.to_role not in s.roles:
                    yield f"协作边引用未知角色 {edge.from_role} → {edge.to_role}"
                elif not (edge.methods if edge.kind == "rpc" else edge.channels):
                    yield f"协作边缺少方法或频道 {edge.from_role} → {edge.to_role}"
            for role, b in s.roles.items():
                agent = self.agents.get(b.agent_id)
                if not agent:
                    yield f"缺失 Agent {b.agent_id}"
                    continue
                required = set(agent.capabilities_required)
                for tid in b.allowed_tools:
                    t = self.tools.get(tid)
                    if not t:
                        yield f"缺失 Tool {tid}"
                        continue
                    required.update(t.requires_capabilities)
                    if t.allowed_callers and b.agent_id not in t.allowed_callers:
                        yield f"工具调用者未授权 {b.agent_id} / {tid}"
                if missing := required - self.capabilities:
                    yield f"{role} ACTION_UNSUPPORTED {sorted(missing)}"
            if missing := set(s.infra_deps) - self.services:
                yield f"缺失部署服务 {sorted(missing)}"
