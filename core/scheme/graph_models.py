"""V2 graph documents and the in-memory interface between compiler and scheduler."""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_serializer,
    field_validator,
)

from core.resource.contract import (
    EntryPortSpec,
    ExitPortSpec,
    FieldName,
    FieldSpec,
    PortName,
    ResourceContract,
)

START_PORT = "out"
END_PORT = "in"
Identifier = Annotated[str, Field(pattern=r"^[\w-]+$")]


class GraphModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class ExecutionLimits(GraphModel):
    timeout_ms: int = Field(default=60000, gt=0)
    dispatch_rate_per_sec: float = Field(default=10.0, gt=0)
    dispatch_burst: int = Field(default=20, gt=0)
    max_activations: int = Field(default=1_000_000, gt=0)


class Position(GraphModel):
    x: float
    y: float


class Node(GraphModel):
    position: Position | None = None
    node_id: Identifier
    alias: str = ""

    @property
    def label(self) -> str:
        return self.alias or self.node_id


class BoundaryNode(Node):
    fields: dict[FieldName, FieldSpec] = Field(default_factory=dict)

    @field_serializer("fields")
    def dump_fields(self, fields, info):
        # Missing default and explicit default: null have different contract semantics.
        return {k: v.model_dump(exclude_unset=True, mode=info.mode) for k, v in fields.items()}


class StartNode(BoundaryNode):
    kind: Literal["start"] = "start"


class EndNode(BoundaryNode):
    kind: Literal["end"] = "end"


class AgentNode(Node):
    kind: Literal["agent"] = "agent"
    agent_id: Identifier


class ToolNode(Node):
    kind: Literal["tool"] = "tool"
    tool_id: Identifier


GraphNode = Annotated[StartNode | EndNode | AgentNode | ToolNode, Field(discriminator="kind")]


class PortRef(GraphModel):
    node: Identifier
    port: PortName


class FieldSource(GraphModel):
    field: FieldName
    pointer: str = ""


class EdgeSource(FieldSource):
    source: Literal["edge"] = "edge"


class StartSource(FieldSource):
    source: Literal["start"] = "start"


class OutputSource(FieldSource):
    source: Literal["output"] = "output"
    node: Identifier
    port: PortName

    @property
    def ref(self) -> PortRef:
        return PortRef(node=self.node, port=self.port)


class ConstantSource(GraphModel):
    source: Literal["constant"] = "constant"
    value: JsonValue


ValueSource = Annotated[
    EdgeSource | StartSource | OutputSource | ConstantSource, Field(discriminator="source")
]


class GraphEdge(GraphModel):
    edge_id: Identifier
    from_port: PortRef = Field(validation_alias=AliasChoices("from_port", "from"))
    to_port: PortRef = Field(validation_alias=AliasChoices("to_port", "to"))
    mapping: dict[FieldName, ValueSource] = Field(default_factory=dict)


class JoinGroup(GraphModel):
    join_id: Identifier
    target_node: Identifier
    target_port: PortName
    edge_ids: list[Identifier] = Field(min_length=2)


class GraphScheme(GraphModel):
    schema_version: Literal[2] = 2
    scheme_id: Identifier
    name: str = ""
    version: str = "1"
    enabled: bool = False
    trigger_types: list[str] = Field(default_factory=list)
    infra_deps: list[str] = Field(default_factory=list)
    execution_limits: ExecutionLimits = Field(default_factory=ExecutionLimits)
    nodes: list[GraphNode]
    edges: list[GraphEdge] = Field(default_factory=list)
    joins: list[JoinGroup] = Field(default_factory=list)

    @field_validator("trigger_types")
    @classmethod
    def check_triggers(cls, values):
        if any(not t.strip() for t in values) or len(set(values)) != len(values):
            raise ValueError("trigger_types 不允许空白项或重复项")
        return values


class CompileDiagnostic(GraphModel):
    severity: Literal["error", "warning"]
    code: str
    message: str
    node_id: str | None = None
    port: str | None = None
    edge_id: str | None = None
    field: str | None = None


class TriggerGroup(GraphModel):
    target: PortRef
    edge_ids: tuple[str, ...]
    join_id: str | None = None
    fork_anchor: str | None = None
    # Keys are slot edge IDs. Check input ports before execution and exits at dispatch.
    producers: dict[str, frozenset[PortRef]] = Field(default_factory=dict)
    producer_edges: dict[str, frozenset[str]] = Field(default_factory=dict)
    producer_entries: dict[str, frozenset[PortRef]] = Field(default_factory=dict)
    # Only this slot may replace snapshots of a node inside the fork region.
    snapshot_owner: dict[str, str] = Field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionPlan:
    scheme: GraphScheme
    start_id: str
    end_id: str
    nodes: dict[str, GraphNode]
    edges: dict[str, GraphEdge]
    contracts: dict[str, ResourceContract]
    entries: dict[PortRef, EntryPortSpec]
    exits: dict[PortRef, ExitPortSpec]
    outgoing: dict[PortRef, tuple[str, ...]]
    groups: tuple[TriggerGroup, ...]
    group_by_edge: dict[str, TriggerGroup]
    forks: dict[str, tuple[TriggerGroup, ...]]
    must_available: dict[str, frozenset[PortRef]]
    required_agents: frozenset[str]
    required_tools: frozenset[str]
    agent_nodes: dict[str, str]
    tool_nodes: dict[str, str]
    resident_nodes: frozenset[str]
    warnings: tuple[CompileDiagnostic, ...]
