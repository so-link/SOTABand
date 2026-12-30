"""Single host admission and dispatch. State transitions contain no suspension points."""

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from threading import RLock
from uuid import uuid4

from core.executor.invocation import InvocationResult, params_digest
from core.run.artifacts import ArtifactStore
from core.run.models import OperationRecord, RunState, now_ms
from core.run.store import RunStore
from core.user_db import sqlite3

logger = logging.getLogger(__name__)


class RunManager:
    max_active_runs = 1

    def __init__(
        self,
        store: RunStore,
        *,
        cleanup: Callable[[str], Awaitable] | None = None,
        cleanup_timeout=10,
        audit=None,
    ):
        self.store = store
        self.audit = audit
        self.cleanup = cleanup
        self.cleanup_timeout = cleanup_timeout
        self._healthy = True
        self.active_runs: dict[str, RunState] = {}
        self.artifacts = ArtifactStore(store)
        self._lock = RLock()
        self._run_cleanups: dict[str, Callable[[], Awaitable]] = {}
        self._draining: dict[str, asyncio.Task] = {}

    @property
    def healthy(self):
        return self._healthy and self.store.healthy

    def mark_unhealthy(self):
        """Fence new work until recovery without disabling cancellation."""
        with self._lock:
            self._healthy = False

    def _persist(self, fn, *args):
        try:
            return fn(*args)
        except (OSError, sqlite3.Error):
            self.mark_unhealthy()
            logger.exception("Run store unavailable")
            raise

    def startup(self):
        with self._lock:
            if self.active_runs or self._draining:
                raise RuntimeError("RUN_BUSY")
            self._persist(self.store.recover)
            self.store.healthy = True
            self._healthy = True

    def _record(self, run):
        self.active_runs[run.run_id] = run
        try:
            self._persist(self.store.update, run)
        except (OSError, sqlite3.Error):
            # In-memory revocation and cleanup must survive storage failures.
            pass
        if self.audit:
            self.audit.record("run_" + run.phase.lower(), run.run_id, reason=run.termination_reason)

    def start_run(
        self,
        *,
        event_id,
        event_type,
        payload,
        trigger_source,
        initiator,
        release_id,
        scheme_id,
        scheme_version,
        timeout_ms,
        metadata=None,
    ):
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        digest = params_digest({"type": event_type, "payload": payload})
        with self._lock:
            if not self.healthy:
                return {"accepted": False, "code": "STORAGE_FAILURE"}
            run = RunState(
                release_id=release_id,
                scheme_id=scheme_id,
                scheme_version=scheme_version,
                trigger_id=event_id,
                trigger_type=event_type,
                trigger_source=trigger_source,
                initiator=initiator,
                deadline_ms=now_ms() + timeout_ms,
                metadata=metadata or {},
            )
            try:
                code, run = self._persist(self.store.admit, run, digest, self.max_active_runs)
            except (OSError, sqlite3.Error):
                return {"accepted": False, "code": "STORAGE_FAILURE"}
            if run is None:
                return {"accepted": False, "code": code}
            if code == "CREATED":
                self.active_runs[run.run_id] = run
                if self.audit:
                    self.audit.record("run_created", run.run_id, actor=initiator)
            return {"accepted": True, "code": code, "run_id": run.run_id, "phase": run.phase}

    def mark_running(self, run_id):
        with self._lock:
            run = self.active_runs.get(run_id)
            if not run or run.phase != "CREATED" or not self.healthy or now_ms() >= run.deadline_ms:
                return False
            self._record(run.model_copy(update={"phase": "RUNNING", "updated_ms": now_ms()}))
            return self.healthy

    def can_dispatch(self, run_id):
        with self._lock:
            run = self.active_runs.get(run_id)
            return bool(
                self.healthy and run and run.phase == "RUNNING" and now_ms() < run.deadline_ms
            )

    def dispatch(self, run_id, operation_id, tool_id, actor, params, submit, *, service_valid=None):
        """submit(op) must synchronously hand off once, never enqueue an unchecked later send.

        The journal commits before handoff. A duplicate is observable, never a second send.
        """
        if inspect.iscoroutinefunction(submit):
            raise TypeError("dispatch requires a synchronous handoff")

        def valid():
            if run_id is None:
                return self.healthy and service_valid is not None and service_valid()
            return self.can_dispatch(run_id)

        digest = params_digest(params)
        with self._lock:
            if not valid():
                raise PermissionError("DISPATCH_BLOCKED")
            op = OperationRecord(
                operation_id=operation_id,
                request_id=uuid4().hex,
                run_id=run_id,
                tool_id=tool_id,
                actor=actor,
                params_digest=digest,
            )
            existing = self._persist(self.store.reserve_operation, op)
            if existing:
                return existing
            if not valid():
                raise PermissionError("DISPATCH_BLOCKED")
            try:
                handoff = submit(op)
                if inspect.isawaitable(handoff):
                    if inspect.iscoroutine(handoff):
                        handoff.close()
                    raise TypeError("dispatch requires a synchronous handoff")
            except (Exception, asyncio.CancelledError):
                self._persist(
                    self.store.save_operation,
                    op.model_copy(
                        update={
                            "dispatch_state": "unknown",
                            "code": "UNKNOWN",
                            "updated_ms": now_ms(),
                        }
                    ),
                )
                raise
            op = op.model_copy(update={"dispatch_state": "dispatched", "updated_ms": now_ms()})
            self._persist(self.store.save_operation, op)
            return op

    def record_result(self, result: InvocationResult):
        with self._lock:
            op = self._persist(self.store.operation, result.operation_id)
            if (
                not op
                or op.request_id != result.request_id
                or op.dispatch_state != "dispatched"
                or result.dispatch_state not in ("completed", "unknown")
            ):
                raise ValueError("INVALID_OPERATION_RESULT")
            op = op.model_copy(
                update={
                    "dispatch_state": result.dispatch_state,
                    "status": result.status,
                    "code": result.code,
                    "updated_ms": now_ms(),
                }
            )
            self._persist(self.store.save_operation, op)
            return op

    def cancel_run(self, run_id, reason="CANCELLED"):
        """Call on the host loop. Fence immediately, return without waiting for cleanup."""
        return self._stop(run_id, "CANCELLED", reason)

    def attach_cleanup(self, run_id, cleanup):
        """Bind graph-owned tasks to this Run's cancellation fence before dispatch."""
        with self._lock:
            if not self.can_dispatch(run_id) or run_id in self._run_cleanups:
                raise RuntimeError("DISPATCH_BLOCKED")
            self._run_cleanups[run_id] = cleanup

    def finish(self, run_id, *, succeeded=True, summary="", result=None, reason=""):
        if result is not None and not summary:
            summary = json.dumps(result, ensure_ascii=False, allow_nan=False)
        return self._stop(
            run_id, "COMPLETED" if succeeded else "FAILED", reason, summary[:2048], result
        )

    async def watch_deadline(self, run_id):
        """Loop timers can wake early. Only the Run clock can expire this Run."""
        while True:
            with self._lock:
                run = self.active_runs.get(run_id)
                if not run or run.phase == "CANCELLING":
                    return
                remaining = run.deadline_ms - now_ms()
                if remaining <= 0:
                    self._stop(run_id, "TIMED_OUT", "DEADLINE")
                    return
            await asyncio.sleep(remaining / 1000)

    def expire_due(self):
        with self._lock:
            for run in list(self.active_runs.values()):
                if now_ms() >= run.deadline_ms and run.phase != "CANCELLING":
                    self._stop(run.run_id, "TIMED_OUT", "DEADLINE")

    def _stop(self, run_id, terminal, reason, summary="", result=None):
        loop = asyncio.get_running_loop()
        with self._lock:
            run = self.active_runs.get(run_id)
            if not run:
                return {"accepted": False, "code": "NOT_ACTIVE"}
            if run.phase != "CANCELLING":
                if now_ms() >= run.deadline_ms:
                    terminal, reason = "TIMED_OUT", "DEADLINE"
                self._record(
                    run.model_copy(
                        update={
                            "phase": "CANCELLING",
                            "updated_ms": now_ms(),
                            "termination_reason": reason,
                            "result_summary": summary,
                            "result": result if terminal == "COMPLETED" else None,
                        }
                    )
                )
                self._draining[run_id] = loop.create_task(self._drain(run_id, terminal))
            return {
                "accepted": True,
                "run_id": run_id,
                "phase": "CANCELLING",
                "dispatch_blocked": True,
            }

    async def _drain(self, run_id, terminal):
        try:
            if graph_cleanup := self._run_cleanups.pop(run_id, None):
                await asyncio.wait_for(graph_cleanup(), self.cleanup_timeout)
            if self.cleanup:
                result = await asyncio.wait_for(self.cleanup(run_id), self.cleanup_timeout)
                if result is False or (isinstance(result, dict) and not result.get("ok")):
                    raise RuntimeError("cleanup not confirmed")
        except (Exception, asyncio.CancelledError):
            # Do not release the slot until the host has isolated the affected instances.
            logger.exception("Run cleanup failed: %s", run_id)
            self._healthy = False
            return False
        with self._lock:
            run = self.active_runs[run_id]
            self._record(run.model_copy(update={"phase": terminal, "updated_ms": now_ms()}))
            self.active_runs.pop(run_id)
            self._draining.pop(run_id)
        return True

    async def wait_stopped(self, run_id):
        task = self._draining.get(run_id)
        if task:
            return await asyncio.shield(task)
        return run_id not in self.active_runs
