"""Transport-independent invocation facts. Only a confirmed non-send permits fallback."""

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator

DispatchState = Literal["not_dispatched", "dispatched", "completed", "unknown"]
InvocationStatus = Literal["succeeded", "failed", "rejected", "unknown"]
_params = TypeAdapter(dict[str, JsonValue])


def params_digest(params: dict) -> str:
    """Hash JSON values, never a repr or a lossy conversion of non-JSON keys."""
    values = _params.validate_python(params, strict=True)
    canonical = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


class InvocationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    dispatch_state: DispatchState
    status: InvocationStatus
    code: str
    message: str = ""
    data: Any = None
    port_outputs: Any = None
    artifacts: list[dict] = Field(default_factory=list)
    timing: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def consistent(self):
        allowed = {
            "not_dispatched": {"rejected", "failed"},
            "dispatched": {"unknown"},
            "unknown": {"unknown"},
            "completed": {"succeeded", "failed", "rejected"},
        }
        if self.status not in allowed[self.dispatch_state]:
            raise ValueError("inconsistent dispatch state and result")
        return self
