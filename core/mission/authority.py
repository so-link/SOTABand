from abc import ABC, abstractmethod

from core.mission.models import AuthorityState


class AuthorityProvider(ABC):
    def __init__(self):
        self.state = AuthorityState()

    @abstractmethod
    def ready(self): ...
    @abstractmethod
    def acquire(self, mission_id): ...
    @abstractmethod
    def revoke(self, reason): ...
    @abstractmethod
    def release(self): ...
    @abstractmethod
    async def on_offer(self, offer): ...
    @abstractmethod
    async def on_already_transferred(self, event): ...
    @abstractmethod
    async def query_remote_authority(self): ...
    @abstractmethod
    async def submit_handback(self, result): ...


class LocalDefaultAuthorityProvider(AuthorityProvider):
    def _transition(self, status, holder=None, reason=None):
        self.state = AuthorityState(
            authority_epoch=self.state.authority_epoch + 1,
            status=status,
            holder_mission_id=holder,
            yield_reason=reason,
        )
        return self.state

    def ready(self):
        if self.state.holder_mission_id:
            raise RuntimeError("CONTROL_OCCUPIED")
        return self._transition("LOCAL_HELD")

    def acquire(self, mission_id):
        if self.state.status != "LOCAL_HELD" or self.state.holder_mission_id:
            raise RuntimeError("CONTROL_OCCUPIED")
        return self._transition("LOCAL_HELD", mission_id)

    def release(self):
        if self.state.status != "LOCAL_HELD":
            raise RuntimeError("CONTROL_REQUIRED")
        return self._transition("LOCAL_HELD")

    def revoke(self, reason):
        return self._transition(
            "YIELDED_LOCAL_PRIORITY"
            if reason in {"CONTROL_OCCUPIED", "LOCAL_PRIORITY"}
            else "REVOKED",
            reason=reason,
        )

    async def on_offer(self, offer):
        raise NotImplementedError("local only")

    async def on_already_transferred(self, event):
        raise NotImplementedError("local only")

    async def query_remote_authority(self):
        raise NotImplementedError("local only")

    async def submit_handback(self, result):
        raise NotImplementedError("local only")
