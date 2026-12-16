"""单宿主事件循环内，同步切换代次，再异步收尾。"""

import asyncio
import logging
from uuid import uuid4

from core.mission.artifacts import ArtifactStore
from core.mission.authority import LocalDefaultAuthorityProvider
from core.mission.models import AuthorityState, MissionState, OutboxRecord, now_ms
from core.mission.outbox import Outbox
from core.user_db import sqlite3


class MissionManager:
    def __init__(self, store, provider=None, *, cancel=None, audit=None):
        self.store = store
        self.provider = provider or LocalDefaultAuthorityProvider()
        self.audit = audit
        self.cancel = cancel
        self.outbox = Outbox(store, audit)
        self.artifacts = ArtifactStore(store)
        self.active = None
        self.watchdog = None
        self.healthy = True
        self.draining = None

    @property
    def authority(self):
        return self.provider.state

    def _save(self, missions=(), facts=(), *, observation_id=None):
        try:
            self.store.save(self.authority, missions, facts, observation_id=observation_id)
        except (OSError, sqlite3.Error):
            self.healthy = False
            logging.getLogger(__name__).exception("任务库写入失败，暂停接单")
            return False
        return True

    def record_audit(self, event, m=None, **details):
        if (
            self.audit
            and self.audit.record(
                event, m.mission_id if m else None, m.alert_id if m else None, **details
            )
            is False
        ):
            self.healthy = False

    @staticmethod
    def _fact(m):
        kind = "result" if m.phase == "COMPLETED" else "human_review"
        return OutboxRecord(
            kind=kind,
            idempotency_key=f"{m.alert_id}:{m.mission_id}-finish",
            payload_json={
                "mission_id": m.mission_id,
                "alert_id": m.alert_id,
                "phase": m.phase,
                "disposition": m.disposition,
            },
        )

    def startup(self, *, dog_ready=False):
        if self.active or self.draining:
            raise RuntimeError("CONTROL_OCCUPIED")
        old = self.store.authority()
        self.provider.state = AuthorityState(
            authority_epoch=old.authority_epoch + 1, yield_reason=old.yield_reason
        )
        residual = self.store.unfinished()
        for m in residual:
            m.phase = "INTERRUPTED_AFTER_RESTART"
            m.disposition = "HUMAN_REVIEW"
        if old.status in {"REVOKED", "YIELDED_LOCAL_PRIORITY"}:
            self.provider.revoke(old.yield_reason)
        elif dog_ready:
            self.provider.ready()
        if not self._save(residual, [self._fact(m) for m in residual]):
            self.provider.revoke("STORAGE_FAILURE")
            return
        self.record_audit("authority_changed", **self.authority.model_dump())
        for m in residual:
            self.record_audit("outbox_enqueued", m)
            self.record_audit("mission_finished", m, phase=m.phase)

    def local_ready(self):
        if not self.healthy or self.draining:
            raise RuntimeError("NOT_READY")
        self.provider.ready()
        if not self._save():
            self.provider.revoke("STORAGE_FAILURE")
        self.record_audit("authority_changed", **self.authority.model_dump())

    def create(self, scheme, trigger_type, alert_id=None, *, observation_id=None):
        if not self.healthy or self.draining:
            raise RuntimeError("NOT_READY")
        if self.active:
            raise RuntimeError("CONTROL_OCCUPIED")
        if not scheme.enabled or trigger_type not in scheme.trigger_types:
            raise RuntimeError("NO_MATCHING_SCHEME")
        loop = asyncio.get_running_loop()
        timeout = scheme.policy_ceiling.mission_timeout_ms
        m = MissionState(
            alert_id=alert_id or uuid4().hex,
            scheme_id=scheme.scheme_id,
            trigger_type=trigger_type,
            phase="RUNNING",
            authority_epoch=self.authority.authority_epoch + 1,
            deadline_ms=now_ms() + timeout,
        )
        m.authority_epoch = self.provider.acquire(m.mission_id).authority_epoch
        if not self._save([m], observation_id=observation_id):
            self.provider.revoke("STORAGE_FAILURE")
            raise RuntimeError("STORAGE_FAILURE")
        self.active = m
        self.watchdog = loop.call_later(timeout / 1000, self._timeout, m)
        self.record_audit("scheme_matched", m, scheme_id=scheme.scheme_id)
        self.record_audit("authority_changed", m, **self.authority.model_dump())
        self.record_audit("mission_created", m, deadline_ms=m.deadline_ms)
        if not self.healthy:
            self.revoke("STORAGE_FAILURE")
            raise RuntimeError("STORAGE_FAILURE")
        return m

    def record_review(self, mission_id, scheme):
        """入口角色登记一次复审。越过方案上限立即停止后续取证。"""
        m = self.active
        if not m or m.mission_id != mission_id or m.scheme_id != scheme.scheme_id:
            raise RuntimeError("SUPERSEDED")
        if m.review_count >= scheme.policy_ceiling.max_review_iterations:
            self.revoke("REVIEW_LIMIT")
            return False
        m.review_count += 1
        if not self._save([m]):
            self.revoke("STORAGE_FAILURE")
            return False
        return True

    def _timeout(self, m):
        if self.active is m:
            self.revoke("TIMEOUT")

    def revoke(self, reason):
        self.provider.revoke(reason)
        if reason == "TIMEOUT":
            phase = "TIMED_OUT"
        elif reason in {"ESTOP", "CONTROL_OCCUPIED", "LOCAL_PRIORITY", "OPS_ABORT", "PROCESS_EXIT"}:
            phase = "INTERRUPTED"
        else:
            phase = "HUMAN_REVIEW"
        return self._terminal(phase, reason)

    def finish(self, mission_id, disposition="COMPLETED"):
        if not self.active or self.active.mission_id != mission_id:
            raise RuntimeError("SUPERSEDED")
        if now_ms() >= self.active.deadline_ms:
            return self.revoke("TIMEOUT")
        self.provider.release()
        return self._terminal("COMPLETED", disposition)

    def _terminal(self, phase, reason):
        m, self.active = self.active, None
        if self.watchdog:
            self.watchdog.cancel()
        if m:
            m.phase = phase
            m.disposition = reason
            # 先提交取消，不在路由回调里等待自己被取消。
            if self.cancel:
                self.draining = asyncio.create_task(self._drain(m.mission_id))
        saved = self._save([m] if m else [], [self._fact(m)] if m else [])
        self.record_audit("authority_changed", m, **self.authority.model_dump())
        if m:
            if saved:
                self.record_audit("outbox_enqueued", m)
            self.record_audit("mission_finished", m, phase=phase, reason=reason)
        return self.draining

    async def _drain(self, mid):
        try:
            await self.cancel(mid)
        except Exception:
            self.healthy = False
            logging.getLogger(__name__).exception("取消未确认，禁止接单")
        finally:
            self.draining = None
