"""Serialized control plane. Graph execution runs exclusively in the child."""

import asyncio
import json
import os
import sys
from contextlib import closing

from config.settings import settings
from core import user_paths
from core.resource.legacy_governance import execution_entries
from core.resource.registry.agent_registry import AgentRegistry
from core.resource.registry.tool_registry import ToolRegistry
from core.runtime.deployment import load_deployment
from core.scheme.deployment_check import WorkbenchValidator
from core.scheme.graph_models import GraphScheme
from core.scheme.store import SchemeStore
from core.user_db import sqlite3
from core.user_paths import current_uid, user_home


async def workbench_validator(deployment=None, manifests=None):
    deployment = deployment or load_deployment(settings.runtime.release_root)
    agents = await AgentRegistry().list_all(current_uid())
    tools = await ToolRegistry().list_all(current_uid())
    errors = {}

    def checked(kind, rows):
        active = {r["id"]: r for r in rows if r.get("status", "active") == "active"}
        result = {}
        for rid, meta, error in execution_entries(kind, active):
            if error:
                errors[kind, rid] = error
            else:
                result[rid] = meta
        return result

    return WorkbenchValidator(
        checked("agent", agents),
        checked("tool", tools),
        deployment,
        {r["id"] for r in agents if r.get("role") == "web-service"},
        manifests,
        resource_errors=errors,
        agent_contracts={r["id"]: r.get("contract") for r in agents},
        agent_roles={r["id"]: r.get("role") for r in agents},
        tool_contracts={r["id"]: r.get("contract") for r in tools},
    )


async def compile_target(sid, *, debug=False, draft=None):
    if draft is None:
        directory = user_home() / "schemes"
        if directory.is_symlink():
            raise ValueError("非法方案目录")
        matches = [s for s in SchemeStore(directory).load(problems=[]) if s.scheme_id == sid]
        if len(matches) != 1:
            raise ValueError("方案不存在或 ID 重复")
        scheme = matches[0]
    else:
        scheme = GraphScheme.model_validate(draft)
        if not debug or scheme.scheme_id != sid:
            raise ValueError("调试方案 ID 不一致")
    if not isinstance(scheme, GraphScheme) or (not scheme.enabled and not debug):
        raise ValueError("正式运行需要已启用的 V2 方案")
    guard = await workbench_validator()
    return guard.compiler.compile(scheme), guard


class WorkbenchRuntimeManager:
    def __init__(self):
        self.process = None
        self.lock = asyncio.Lock()

    @property
    def online(self):
        return self.process is not None and self.process.returncode is None

    async def _request(self, op, uid, **data):
        try:
            frame = json.dumps(dict(op=op, uid=uid, **data), allow_nan=False).encode() + b"\n"
        except (ValueError, TypeError):
            return {"accepted": False, "code": "INVALID_GRAPH", "message": "请求必须为有效 JSON"}
        async with self.lock:
            if not self.online:
                if op != "start":
                    return {"accepted": False, "code": "HOST_OFFLINE"}
                self.process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "core.runtime.workbench_host",
                    cwd=user_paths.PROJECT_ROOT,
                    env={
                        **os.environ,
                        "SOTABAND_MODE": "workbench",
                        "SOTABAND_HOME": str(user_paths.USER_HOME_ROOT),
                        "SOTABAND_RELEASE_ROOT": str(settings.runtime.release_root),
                    },
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    limit=1024 * 1024,
                )
            proc = self.process
            try:
                async with asyncio.timeout(30):
                    proc.stdin.write(frame)
                    await proc.stdin.drain()
                    line = await proc.stdout.readline()
                    if not line:
                        raise ConnectionError("工作台宿主已退出")
                    reply = json.loads(line)
                    if op == "shutdown":
                        await proc.wait()
                    return reply
            except (OSError, ValueError, TimeoutError) as exc:
                proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), 15)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
                raise RuntimeError("工作台宿主通信失败") from exc

    async def request(self, op, uid, **data):
        # A disconnected HTTP request must not leave an unread reply on the pipe.
        return await asyncio.shield(self._request(op, uid, **data))

    async def start(
        self,
        uid,
        scheme_id,
        payload,
        *,
        debug=False,
        scheme=None,
        mock_tools=None,
        source="manual",
        timeout=None,
    ):
        return await self.request(
            "start",
            uid,
            scheme_id=scheme_id,
            payload=payload,
            debug=debug,
            draft=scheme,
            mocks=mock_tools or {},
            source=source,
            timeout=timeout,
        )

    async def stop(self, uid, run_id):
        return await self.request("stop", uid, run_id=run_id)

    async def status(self, uid):
        return await self.request("status", uid)

    async def shutdown(self):
        await self.request("shutdown", "")

    async def wait(self, uid, run_id):
        # Read large results locally, never block the control pipe waiting on a Run.
        uri = (user_home(uid) / "run.db").resolve().as_uri() + "?mode=ro"
        host = self.process
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            while True:
                phase = db.execute("SELECT phase FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
                if phase not in {"CREATED", "RUNNING", "CANCELLING"}:
                    return json.loads(
                        db.execute("SELECT body FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
                    )
                if not self.online or host is not self.process:
                    raise RuntimeError("HOST_OFFLINE")
                await asyncio.sleep(0.2)


workbench_runtime = WorkbenchRuntimeManager()
