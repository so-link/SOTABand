from pydantic import BaseModel


class PolicyDecision(BaseModel):
    allowed: bool
    code: str
    reason: str = ""
    sanitized_params: dict = {}
