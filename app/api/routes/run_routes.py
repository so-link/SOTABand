"""工作台只读任务库。执行与取消始终由在线宿主处理。"""

import json
import os
from contextlib import closing, contextmanager
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import current_role, require_login, require_superuser
from app.api.routes.scheme_routes import store
from config.settings import settings
from core.auth import superuser_password_configured
from core.observability.run_audit import RunAuditStore
from core.run.store import RunStore
from core.runtime.workbench_manager import workbench_runtime
from core.scheme.store import SchemeStore
from core.user_db import sqlite3
from core.user_paths import current_uid, user_home

router = APIRouter(dependencies=[Depends(require_login)])
Page = Annotated[int, Query(ge=1)]
Size = Annotated[int, Query(ge=1, le=200)]


def board_mode():
    return current_role() == "admin" and bool(os.getenv("SOTABAND_RUNTIME_DIR"))


def database(audit=False):
    root = settings.runtime.runtime_dir if board_mode() else user_home()
    return root / ("run_audit.db" if audit else "run.db")


@contextmanager
def snapshot():
    path = database()
    if not path.is_file() or path.stat().st_size == 0:
        yield None
        return
    if path.is_symlink():
        raise HTTPException(403, "运行库路径无效")
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
        ) as db:
            db.execute("BEGIN")
            yield (
                db
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone()
                else None
            )
    except sqlite3.Error as exc:
        raise HTTPException(503, "运行库暂不可读") from exc


def audit_rows(mid, event_type=None, limit=100, offset=0, **filters):
    path = database(True)
    if not path.is_file() or not path.stat().st_size:
        return []
    if path.is_symlink():
        raise HTTPException(403, "审计库路径无效")
    try:
        with closing(RunAuditStore(path, readonly=True)) as audit:
            return audit.query(
                run_id=mid, event_type=event_type, limit=limit, offset=offset, **filters
            )
    except sqlite3.Error as exc:
        raise HTTPException(503, "审计库暂不可读") from exc


async def ops(method, path, **options):
    if not board_mode() or not settings.runtime.ops_token:
        return None
    options["headers"] = {"X-Onboard-Ops-Token": settings.runtime.ops_token}
    try:
        port = int(os.getenv("SOTABAND_OPS_PORT", "8202"))
        if not 1 <= port <= 65535:
            return None
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            trust_env=False,
            timeout=12 if method == "POST" else 1,
        ) as client:
            reply = await client.request(method, "/onboard/" + path, **options)
            if reply.status_code in {401, 403}:
                raise HTTPException(403, "宿主运维令牌不匹配")
            reply.raise_for_status()
            data = reply.json()
            return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


@router.get("/runtime-overview")
async def runtime_overview():
    live = (
        (await ops("GET", "status") or {})
        if board_mode()
        else await workbench_runtime.status(current_uid())
    )
    enabled = live.get("enabled_scheme_count")
    if enabled is None:
        schemes = (
            SchemeStore(settings.runtime.release_root / "schemes") if board_mode() else store()
        )
        enabled = sum(s.enabled for s in schemes.load(problems=[]))
    host = live.get("host") or {"alive": False, "ready": False}
    return {
        "host": host,
        "services": live.get("services", []),
        "active_runs": live.get("active_runs", []),
        "max_active_runs": live.get("max_active_runs", 1),
        "enabled_scheme_count": enabled,
        "source": "onboard" if board_mode() else "workbench",
        "can_stop": not board_mode() and bool(live.get("active_runs")),
        "can_cancel": bool(
            board_mode()
            and host.get("alive")
            and settings.runtime.ops_token
            and superuser_password_configured()
        ),
    }


def page_of(db, table, filters, page, page_size):
    if not db:
        return [], 0
    where = " AND ".join(f"{k}=?" for k, v in filters if v is not None) or "1"
    values = [v for _, v in filters if v is not None]
    query = f"FROM {table} WHERE {where}"
    total = db.execute("SELECT count(*) " + query, values).fetchone()[0]
    rows = db.execute(
        "SELECT body " + query + " ORDER BY rowid DESC LIMIT ? OFFSET ?",
        [*values, page_size, (page - 1) * page_size],
    )
    return [json.loads(r[0]) for r in rows], total


@router.get("")
async def list_runs(
    phase: str | None = None, scheme_id: str | None = None, page: Page = 1, page_size: Size = 30
):
    with snapshot() as db:
        rows, total = page_of(
            db,
            "runs",
            [("phase", phase), ("json_extract(body,'$.scheme_id')", scheme_id)],
            page,
            page_size,
        )
        for row in rows:
            if "graph" in row.get("metadata", {}):
                row["metadata"].pop("graph")
                row["metadata"]["schema_version"] = 2
                row.pop("result", None)
        return {"runs": rows, "total": total, "page": page, "page_size": page_size}


@router.get("/{run_id}")
async def run_detail(run_id: str):
    with snapshot() as db:
        return {
            "run": read_run(db, run_id),
            **{
                table: [
                    json.loads(r[0])
                    for r in db.execute(
                        f"SELECT body FROM {table} WHERE run_id=? ORDER BY rowid DESC", (run_id,)
                    )
                ]
                for table in ("artifacts", "operations")
            },
        }


@router.get("/{run_id}/audit")
async def run_audit(
    run_id: str,
    event_type: str | None = None,
    actor: str | None = None,
    source: str | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    page: Page = 1,
    page_size: Size = 100,
):
    events = audit_rows(
        run_id,
        event_type,
        page_size + 1,
        (page - 1) * page_size,
        actor=actor,
        source=source,
        start_ms=start_ms,
        end_ms=end_ms,
    )
    return {"events": events[:page_size], "has_more": len(events) > page_size}


@router.post("/{run_id}/cancel", dependencies=[Depends(require_superuser)])
async def cancel_run(run_id: str):
    if not run_id.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(422, "任务 ID 无效")
    if not superuser_password_configured():
        raise HTTPException(403, "请配置工作台登录密码并以超级用户登录后取消任务")
    status = await ops("GET", "status")
    if not status or not status.get("host", {}).get("alive"):
        return {"accepted": False, "code": "HOST_OFFLINE"}
    if not any(r["run_id"] == run_id for r in status["active_runs"]):
        return {"accepted": False, "code": "NOT_ACTIVE"}
    if not settings.runtime.ops_token:
        return {"accepted": False, "code": "OPS_TOKEN_REQUIRED"}
    result = await ops("POST", f"runs/{run_id}/cancel")
    if not result or not result.get("dispatch_blocked"):
        return {"accepted": False, "code": (result or {}).get("code", "CANCEL_UNCONFIRMED")}
    return result


def read_run(db, run_id):
    row = db.execute("SELECT body FROM runs WHERE run_id=?", (run_id,)).fetchone() if db else None
    if not row:
        raise HTTPException(404, "任务不存在")
    return json.loads(row[0])


@router.get("/{run_id}/graph")
async def run_graph(run_id: str):
    with snapshot() as db:
        run = read_run(db, run_id)
        graph = run["metadata"].get("graph")
        if graph is None:
            raise HTTPException(404, "任务无图快照")
        return {
            "run_id": run_id,
            "graph": graph,
            "phase": run["phase"],
            **RunStore.read_graph(db, run_id),
        }


@router.get("/{run_id}/result")
async def run_result(run_id: str):
    with snapshot() as db:
        run = read_run(db, run_id)
        return {
            k: run.get(k)
            for k in ("run_id", "phase", "result", "termination_reason", "result_summary")
        }


@router.post("/{run_id}/stop")
async def stop_run(run_id: str):
    if board_mode():
        raise HTTPException(403, "无头任务请使用运维取消接口")
    return await workbench_runtime.stop(current_uid(), run_id)
