import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from core.executor.invocation import DispatchState, InvocationStatus


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RunState(Record):
    run_id: str = Field(default_factory=lambda: uuid4().hex)
    release_id: str
    scheme_id: str
    scheme_version: str
    trigger_id: str = Field(min_length=1)
    trigger_type: str = Field(min_length=1)
    trigger_source: str = Field(min_length=1)
    initiator: str
    phase: Literal[
        "CREATED",
        "RUNNING",
        "CANCELLING",
        "CANCELLED",
        "COMPLETED",
        "FAILED",
        "TIMED_OUT",
        "INTERRUPTED",
    ] = "CREATED"
    created_ms: int = Field(default_factory=now_ms)
    updated_ms: int = Field(default_factory=now_ms)
    deadline_ms: int
    termination_reason: str = ""
    result_summary: str = ""
    result: dict[str, JsonValue] | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class ArtifactRef(Record):
    run_id: str
    artifact_id: str = Field(min_length=1)
    name: str
    media_type: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class OperationRecord(Record):
    operation_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    run_id: str | None
    tool_id: str
    actor: str
    params_digest: str
    dispatch_state: DispatchState = "not_dispatched"
    status: InvocationStatus = "unknown"
    code: str = "PENDING"
    updated_ms: int = Field(default_factory=now_ms)
