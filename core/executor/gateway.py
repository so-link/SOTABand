"""One admission path for Run and service calls. A lost reply is never a retry permit."""

import asyncio
import inspect
import logging
from uuid import uuid4

from core.executor.invocation import InvocationResult
from core.executor.tool_executor import ToolExecutor
from core.run.models import ArtifactRef, now_ms
from core.user_db import sqlite3

logger = logging.getLogger(__name__)


class ToolGateway:
    def __init__(self, release, access, manager, audit):
        self.release = release
        self.access = access
        self.manager = manager
        self.audit = audit
        self.slots = {
            tid: asyncio.Semaphore(meta.concurrency_limit) for tid, meta in release.tools.items()
        }

    def reject(self, context, actor, tool_id, code, *, message=""):
        self.audit.record(
            "tool_rejected", context.get("run_id"), actor=actor, tool_id=tool_id, code=code
        )
        return InvocationResult(
            operation_id=context.get("operation_id") or uuid4().hex,
            request_id=context.get("request_id") or uuid4().hex,
            status="rejected",
            dispatch_state="not_dispatched",
            code=code,
            message=message,
        )

    async def call(
        self, principal, tool_id, params, context, binding=None, *, plan=None, mock_tools=None
    ):
        run_id = context.get("run_id")
        node_id = context.get("node_id")
        direct = principal is None and plan is not None
        actor = f"tool_node:{node_id}" if direct else principal.agent_id
        if plan is not None and not direct:
            actor = f"agent_node:{node_id}"
        operation_id = context.get("operation_id") or uuid4().hex

        def reject(code):
            return self.reject(context, actor, tool_id, code)

        def allowed():
            if plan is not None:
                run = self.manager.active_runs.get(run_id)
                if (
                    not run
                    or run.scheme_id != plan.scheme.scheme_id
                    or not self.manager.can_dispatch(run_id)
                ):
                    return False
                if direct:
                    return self.access.authorize_tool_node(plan, node_id, tool_id, run_id).allowed
                if (
                    plan.agent_nodes.get(node_id) != principal.agent_id
                    or tool_id not in plan.contracts[node_id].required_tools
                ):
                    return False
            return self.access.authorize_tool_call(
                principal, tool_id, run_id=run_id, binding=binding
            ).allowed

        deadline = context.get("deadline_ms")
        if deadline is not None and deadline <= now_ms():
            return reject("DEADLINE")
        if not isinstance(tool_id, str) or not isinstance(params, dict) or not allowed():
            return reject("ACCESS_DENIED")
        async with self.slots[tool_id]:
            if deadline is not None and deadline <= now_ms():
                return reject("DEADLINE")
            if not allowed():
                return reject("ACCESS_DENIED")
            # Reserve the durable intent and transfer ownership to this task synchronously.
            # No task scheduling or suspension between the final check and executor entry.
            accepted = None

            def submit(record):
                nonlocal accepted
                accepted = record

            try:
                try:
                    self.release.read_code("tool", tool_id)
                except UnicodeDecodeError:
                    return self.reject(
                        context, actor, tool_id, "TOOL_SOURCE_NOT_UTF8",
                        message="工具源码不是有效的 UTF-8，请将 tool.py 转为 UTF-8 后重新加载。",
                    )
                op = self.manager.dispatch(
                    run_id, operation_id, tool_id, actor, params, submit, service_valid=allowed
                )
            except (ValueError, PermissionError) as exc:
                return reject(
                    "IDEMPOTENCY_CONFLICT"
                    if str(exc) == "IDEMPOTENCY_CONFLICT"
                    else "ACCESS_DENIED"
                )
            except (sqlite3.Error, OSError):
                return reject("STORAGE_FAILURE")
            ids = {"operation_id": op.operation_id, "request_id": op.request_id}
            if accepted is None:
                # Operation records contain facts, not replayable payloads.
                return InvocationResult(
                    **ids, dispatch_state="unknown", status="unknown", code="DUPLICATE_OPERATION"
                )
            result = InvocationResult(
                **ids, dispatch_state="unknown", status="unknown", code="UNKNOWN"
            )
            try:
                if not allowed():
                    return result
                if plan is not None and mock_tools and tool_id in mock_tools:
                    mock = mock_tools[tool_id]
                    raw = mock(params) if callable(mock) else mock
                    if inspect.isawaitable(raw):
                        raw = await raw
                else:
                    raw = await ToolExecutor._execute_approved(
                        self.release,
                        tool_id,
                        params,
                        {**context, **ids, "caller_kind": "tool_node" if direct else "agent"},
                        caller_agent_id="" if direct else principal.agent_id,
                        caller_role=node_id
                        if direct
                        else (binding.role_id if binding else principal.service_id),
                    )
                result = self.normalize(ids, raw)
            except Exception:
                logger.exception("Tool outcome not confirmed: %s", operation_id)
            finally:
                # Cancellation after dispatch also records an uncertain outcome.
                persisted = True
                try:
                    self.manager.record_result(result)
                except (sqlite3.Error, OSError):
                    persisted = False
                    self.manager.mark_unhealthy()
                    logger.exception("Operation result persistence failed: %s", operation_id)
                self.audit.record(
                    "tool_result",
                    run_id,
                    actor=actor,
                    tool_id=tool_id,
                    status=result.status,
                    code=result.code,
                    persisted=persisted,
                    **ids,
                )
            if run_id:
                self._register_artifacts(run_id, result)
            return result

    def _register_artifacts(self, run_id, result):
        for item in result.artifacts:
            try:
                ref = ArtifactRef.model_validate({**item, "run_id": run_id})
            except ValueError:
                logger.warning("Invalid artifact for operation %s", result.operation_id)
                continue
            try:
                self.manager.artifacts.register(ref)
            except (sqlite3.Error, OSError):
                self.manager.mark_unhealthy()
                logger.exception("Artifact registration failed: %s", result.operation_id)
                break

    @staticmethod
    def normalize(ids, raw):
        status = raw.get("status")
        known = {
            "success": "succeeded",
            "succeeded": "succeeded",
            "failed": "failed",
            "rejected": "rejected",
        }
        if (
            status not in known
            or raw.get("dispatch_state") in ("dispatched", "unknown")
            or raw.get("code") in ("TIMEOUT", "UNKNOWN")
        ):
            return InvocationResult(
                **ids,
                status="unknown",
                dispatch_state="unknown",
                code="UNKNOWN",
                message=str(raw.get("message", "")),
            )
        artifacts = raw.get("artifacts", [])
        if not isinstance(artifacts, list) or not all(isinstance(item, dict) for item in artifacts):
            logger.warning("Invalid artifact list for operation %s", ids["operation_id"])
            artifacts = (
                [item for item in artifacts if isinstance(item, dict)]
                if isinstance(artifacts, list)
                else []
            )
        return InvocationResult(
            **ids,
            status=known[status],
            dispatch_state="completed",
            code=str(raw.get("code") or ("OK" if known[status] == "succeeded" else status.upper())),
            message=str(raw.get("message", "")),
            data=raw.get("data"),
            port_outputs=raw.get("port_outputs"),
            artifacts=artifacts,
        )
