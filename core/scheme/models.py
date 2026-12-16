from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from core.resource.governance import Isolation

Level = Literal["R0", "R1", "R2", "R3"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RoleBinding(Model):
    agent_id: str = Field(pattern=r"^[\w-]+$")
    state_isolation: Isolation = "per_mission"
    required: bool = True
    max_concurrency: int = Field(default=1, ge=1)
    allowed_tools: list[str] = []
    max_risk_level: Level = "R0"


class CollaborationEdge(Model):
    from_role: str
    to_role: str
    kind: Literal["rpc", "publish"] = "rpc"
    methods: list[str] = []
    channels: list[str] = []


class SchemePolicyCeiling(Model):
    max_risk_level: Level = "R1"
    forbidden_actions: list[str] = ["move_body", "leave_route"]
    mission_timeout_ms: int = Field(default=60000, gt=0)
    max_review_iterations: int = Field(default=2, ge=0)
    action_cooldowns: dict[str, NonNegativeInt] = {}


class TaskScheme(Model):
    scheme_id: str = Field(pattern=r"^[\w-]+$")
    name: str = ""
    version: str = "1"
    enabled: bool = False
    trigger_types: list[str]
    entry_role: str
    roles: dict[str, RoleBinding]
    edges: list[CollaborationEdge] = []
    infra_deps: list[str] = []
    policy_ceiling: SchemePolicyCeiling = SchemePolicyCeiling()
