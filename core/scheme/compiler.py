"""Compile a V2 resource graph without loading or executing implementations."""

import re
from collections import defaultdict

from core.resource.contract import (
    EntryPortSpec,
    ExitPortSpec,
    FieldSpec,
    ResourceContract,
    is_field_compatible,
    validate_payload,
)
from core.scheme.graph_models import (
    END_PORT,
    START_PORT,
    CompileDiagnostic,
    ExecutionPlan,
    GraphScheme,
    PortRef,
    TriggerGroup,
)
from core.scheme.topology import Topology


class GraphCompileError(ValueError):
    def __init__(self, diagnostics):
        self.diagnostics = tuple(diagnostics)
        super().__init__(
            " / ".join(f"{d.code} {d.message}" for d in diagnostics if d.severity == "error")
        )


def pointer_tokens(pointer: str) -> tuple[str, ...]:
    """RFC 6901 string representation, not a URL fragment."""
    if not pointer:
        return ()
    if not pointer.startswith("/") or re.search(r"~(?![01])", pointer):
        raise ValueError(f"非法 JSON Pointer {pointer!r}")
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/"))


def pointer_field(field: FieldSpec, pointer: str) -> FieldSpec:
    required = field.required
    for key in pointer_tokens(pointer):
        if field.nullable:
            raise ValueError("JSON Pointer 穿过可空父字段")
        if field.type == "array":
            if not re.fullmatch(r"0|[1-9][0-9]*", key) or not field.items:
                raise ValueError(f"数组索引 {key!r} 无效或缺少 items")
            field = field.items
        elif field.type == "object" and key in (field.fields or {}):
            field = field.fields[key]
        else:
            raise ValueError(f"无法推导子字段 {key!r}，请检查 fields 和字段类型")
        required = required and field.required
    return field.model_copy(update={"required": required})


def _constant_paths(spec, value, path):
    # A literal path is an explicit configuration choice, unlike a plain string
    # wire. Existence is environment-dependent and belongs to runtime validation.
    if value is None:
        return
    if spec.semantic and not value.strip():
        raise ValueError(f"{path} 文件路径常量不能为空")
    if spec.fields:
        for key, child in spec.fields.items():
            if key in value:
                _constant_paths(child, value[key], f"{path}.{key}")
    if spec.items:
        for i, item in enumerate(value):
            _constant_paths(spec.items, item, f"{path}[{i}]")


class GraphCompiler:
    """The directory uses the same governance metadata as SchemeValidator."""

    def __init__(
        self,
        agents,
        tools,
        capabilities=(),
        services=(),
        *,
        agent_contracts=None,
        tool_contracts=None,
        agent_roles=None,
        resource_errors=None,
    ):
        self.agents = agents
        self.tools = tools
        self.capabilities = set(capabilities)
        self.services = {s if isinstance(s, str) else s.service_id for s in services}
        self.agent_contracts = agent_contracts or {}
        self.tool_contracts = tool_contracts or {}
        self.agent_roles = agent_roles or {}
        self.resource_errors = resource_errors or {}

    def contract(self, kind, rid):
        value = (self.agent_contracts if kind == "agent" else self.tool_contracts).get(rid)
        if isinstance(value, ResourceContract):
            value = value.model_dump(exclude_unset=True)
        if value is None:
            raise ValueError("缺少 V2 contract")
        return ResourceContract.parse(value, kind, role=self.agent_roles.get(rid))

    def compile(self, scheme: GraphScheme) -> ExecutionPlan:
        # Compilation is reentrant. Neither a later edit nor catalog mutation may
        # change the scheme or field specs of an already accepted plan.
        return _Compilation(self, scheme.model_copy(deep=True)).build()

    def diagnostics(self, scheme):
        try:
            return self.compile(scheme).warnings
        except GraphCompileError as exc:
            return exc.diagnostics


class _Compilation:
    def __init__(self, catalog, scheme):
        self.catalog = catalog
        self.scheme = scheme
        self.nodes = {}
        self.edges = {}
        self.entries = {}
        self.exits = {}
        self.contracts = {}
        self.agent_nodes = {}
        self.tool_nodes = {}
        self.resident = set()
        self.tools = set()
        self.messages = []

    def report(self, code, message, *, node=None, port=None, edge=None, field=None, warning=False):
        label = self.nodes[node].label if node in self.nodes else node
        location = ".".join(p for p in (label, port, field) if p)
        if edge:
            location += f" [{edge}]"
        self.messages.append(
            CompileDiagnostic(
                severity="warning" if warning else "error",
                code=code,
                message=f"{location or self.scheme.scheme_id} · {message}",
                node_id=node,
                port=port,
                edge_id=edge,
                field=field,
            )
        )

    def check(self):
        if any(d.severity == "error" for d in self.messages):
            raise GraphCompileError(self.messages)

    def capabilities(self, node, rid, capabilities):
        if missing := set(capabilities) - self.catalog.capabilities:
            self.report("ACTION_UNSUPPORTED", f"{rid} 缺少能力 {sorted(missing)}", node=node)

    def tool(self, node, tid, caller=None):
        self.tools.add(tid)
        meta = self.catalog.tools.get(tid)
        if meta is None:
            self.report("MISSING_TOOL", self.catalog.resource_errors.get(("tool", tid), f"缺失 Tool {tid}"), node=node)
            return False
        self.capabilities(node, tid, meta.requires_capabilities)
        if caller and meta.allowed_callers and caller not in meta.allowed_callers:
            self.report("CALLER_DENIED", f"工具 {tid} 不允许 {caller} 调用", node=node)
        return True

    def bind(self):
        resident_agents = set()
        for node in self.scheme.nodes:
            nid = node.node_id
            if nid in self.nodes:
                self.report("DUPLICATE_NODE", f"重复 node_id {nid}", node=nid)
                continue
            self.nodes[nid] = node
            if node.kind == "start":
                self.exits[PortRef(node=nid, port=START_PORT)] = ExitPortSpec(fields=node.fields)
                continue
            if node.kind == "end":
                self.entries[PortRef(node=nid, port=END_PORT)] = EntryPortSpec(fields=node.fields)
                continue
            if node.kind == "agent":
                rid = node.agent_id
                self.agent_nodes[nid] = rid
                agent = self.catalog.agents.get(rid)
                if agent is None:
                    self.report("MISSING_AGENT", self.catalog.resource_errors.get(("agent", rid), f"缺失 Agent {rid}"), node=nid)
                    continue
                if self.catalog.agent_roles.get(rid) == "interactive":
                    self.report("INTERACTIVE_AGENT", f"interactive 智能体 {rid} 不可入图", node=nid)
                    continue
                if agent.lifecycle == "resident":
                    if rid in resident_agents:
                        self.report(
                            "RESIDENT_DUPLICATE", f"常驻智能体 {rid} 只能绑定一次", node=nid
                        )
                    self.resident.add(nid)
                    resident_agents.add(rid)
                self.capabilities(nid, rid, agent.capabilities_required)
            else:
                rid = node.tool_id
                self.tool_nodes[nid] = rid
                if not self.tool(nid, rid):
                    continue
            try:
                contract = self.catalog.contract(node.kind, rid)
            except ValueError as exc:
                self.report("INVALID_CONTRACT", f"{rid} · {exc}", node=nid)
                continue
            self.contracts[nid] = contract
            for tid in contract.required_tools:
                self.tool(nid, tid, rid)
            for name, spec in contract.entries.items():
                self.entries[PortRef(node=nid, port=name)] = spec
            for name, spec in contract.exits.items():
                self.exits[PortRef(node=nid, port=name)] = spec
        for kind in ("start", "end"):
            if sum(n.kind == kind for n in self.nodes.values()) != 1:
                self.report("BOUNDARY_COUNT", f"必须且只能有一个 {kind} 节点")
        if missing := set(self.scheme.infra_deps) - self.catalog.services:
            self.report("MISSING_SERVICE", f"缺失部署服务 {sorted(missing)}")
        self.check()

    def connect(self):
        for edge in self.scheme.edges:
            eid = edge.edge_id
            if eid in self.edges:
                self.report("DUPLICATE_EDGE", "重复 edge_id", edge=eid)
            self.edges[eid] = edge
            for ref, ports, label in (
                (edge.from_port, self.exits, "出口"),
                (edge.to_port, self.entries, "入口"),
            ):
                if ref not in ports:
                    self.report(
                        "UNKNOWN_PORT", f"不存在该{label}", node=ref.node, port=ref.port, edge=eid
                    )
        groups, assigned, ids = [], set(), set()
        for join in self.scheme.joins:
            target = PortRef(node=join.target_node, port=join.target_port)
            if join.join_id in ids:
                self.report("DUPLICATE_JOIN", f"重复 join_id {join.join_id}", node=target.node)
            ids.add(join.join_id)
            for eid in join.edge_ids:
                if eid in assigned or eid not in self.edges or self.edges[eid].to_port != target:
                    self.report(
                        "INVALID_JOIN_EDGE",
                        f"拼盘 {join.join_id} 的边重复、缺失或未指向同一入口",
                        node=target.node,
                        port=target.port,
                        edge=eid,
                    )
                assigned.add(eid)
            groups.append(
                TriggerGroup(target=target, edge_ids=tuple(join.edge_ids), join_id=join.join_id)
            )
        groups.extend(
            TriggerGroup(target=e.to_port, edge_ids=(e.edge_id,))
            for e in self.edges.values()
            if e.edge_id not in assigned
        )
        self.check()
        return groups

    def mapping(self, edge, key, source, target, available):
        if source.source == "constant":
            validate_payload(EntryPortSpec(fields={key: target}), {key: source.value})
            _constant_paths(target, source.value, key)
            return
        ref = edge.from_port
        if source.source == "start":
            ref = PortRef(node=self.start, port=START_PORT)
        elif source.source == "output":
            ref = source.ref
            if ref not in self.exits:
                raise ValueError(f"未知跨步出口 {ref.node}.{ref.port}")
            if ref not in available:
                self.report(
                    "OUTPUT_NOT_AVAILABLE",
                    f"并非所有路径都有 {self.nodes[ref.node].label}.{ref.port}.{source.field}",
                    node=edge.to_port.node,
                    port=edge.to_port.port,
                    field=key,
                    edge=edge.edge_id,
                )
                return
        spec = self.exits[ref].fields.get(source.field)
        path = f"{self.nodes[ref.node].label}.{ref.port}.{source.field}{source.pointer}"
        if spec is None:
            raise ValueError(f"未知来源字段 {path}")
        leaf = pointer_field(spec, source.pointer)
        ok, reason = is_field_compatible(leaf, target)
        if not ok:
            raise ValueError(f"{path} · {reason}")

    def validate_group(self, group, available):
        fields = self.entries[group.target].fields
        mapped = set()
        location = {"node": group.target.node, "port": group.target.port}
        for eid in group.edge_ids:
            edge = self.edges[eid]
            for key, source in edge.mapping.items():
                if key in mapped:
                    self.report(
                        "DUPLICATE_MAPPING",
                        f"拼盘 {group.join_id} 重复赋值",
                        **location,
                        edge=eid,
                        field=key,
                    )
                elif key not in fields:
                    self.report(
                        "UNKNOWN_TARGET_FIELD", "入口没有该字段", **location, edge=eid, field=key
                    )
                else:
                    try:
                        self.mapping(edge, key, source, fields[key], available)
                    except ValueError as exc:
                        self.report("INVALID_MAPPING", str(exc), **location, edge=eid, field=key)
                mapped.add(key)
        for key, spec in fields.items():
            if spec.required and key not in mapped:
                self.report(
                    "MISSING_REQUIRED",
                    f"触发组 {group.join_id or group.edge_ids[0]} 缺少必填字段",
                    **location,
                    edge=group.edge_ids[0],
                    field=key,
                )

    def build(self):
        self.bind()
        self.start = next(k for k, n in self.nodes.items() if n.kind == "start")
        end = next(k for k, n in self.nodes.items() if n.kind == "end")
        groups = self.connect()
        topology = Topology(self.start, end, self.edges, self.entries, self.exits, self.report)
        if not topology.analyze(self.nodes, groups):
            raise GraphCompileError(self.messages)
        facts = topology.must_available()
        forks = defaultdict(list)
        for group in topology.groups:
            if group.fork_anchor:
                forks[group.fork_anchor].append(group)
            self.validate_group(group, topology.merge(group, facts))
        self.check()
        return ExecutionPlan(
            scheme=self.scheme,
            start_id=self.start,
            end_id=end,
            nodes=self.nodes,
            edges=self.edges,
            contracts=self.contracts,
            entries=self.entries,
            exits=self.exits,
            outgoing={ref: tuple(topology.outgoing[ref]) for ref in self.exits},
            groups=topology.groups,
            group_by_edge=topology.by_edge,
            forks={n: tuple(gs) for n, gs in forks.items()},
            must_available=facts,
            required_agents=frozenset(self.agent_nodes.values()),
            required_tools=frozenset(self.tools),
            agent_nodes=self.agent_nodes,
            tool_nodes=self.tool_nodes,
            resident_nodes=frozenset(self.resident),
            warnings=tuple(self.messages),
        )
