import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


def now_ms():
    return time.time_ns() // 1_000_000


class AuthorityState(BaseModel):
    model_config = ConfigDict(frozen=True)
    authority_epoch: int = 0
    status: Literal["LOCAL_HELD", "YIELDED_LOCAL_PRIORITY", "REVOKED", "SUSPENDED"] = "SUSPENDED"
    holder_mission_id: str | None = None
    yield_reason: str | None = None


class MissionState(BaseModel):
    mission_id: str = Field(default_factory=lambda: uuid4().hex)
    alert_id: str
    scheme_id: str
    trigger_type: str
    phase: Literal[
        "CREATED",
        "RUNNING",
        "CANCELLING",
        "COMPLETED",
        "FAILED",
        "INTERRUPTED",
        "TIMED_OUT",
        "HUMAN_REVIEW",
        "INTERRUPTED_AFTER_RESTART",
    ] = "CREATED"
    authority_epoch: int
    deadline_ms: int
    review_count: int = 0
    disposition: str = ""


class OutboxRecord(BaseModel):
    outbox_id: str = Field(default_factory=lambda: uuid4().hex)
    idempotency_key: str = Field(min_length=1)
    target: str = "archive"
    kind: Literal["progress", "result", "evidence", "human_review", "intent_fact"]
    payload_json: dict
    status: Literal["PENDING", "RETRYING", "DELIVERED", "EXPIRED_HUMAN_REVIEW"] = "PENDING"
    ttl_ms: int = Field(default=86400000, ge=0)
    created_ms: int = Field(default_factory=now_ms)
    attempt_count: int = 0


class ArtifactRef(BaseModel):
    file_id: str
    file_name: str
    media_type: str
    upload_state: str
    sha256: str
    quality: dict
    mission_id: str
    alert_id: str
