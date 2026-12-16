"""工作台只读任务库。发令权及中止始终由在线宿主处理。"""

import json
import os
from contextlib import closing, contextmanager
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, StrictInt

from app.api.deps import current_role, require_login, require_superuser
from app.api.routes.scheme_routes import store
from config.settings import settings
from core.auth import superuser_password_configured
from core.mission.models import AuthorityState
from core.observability.mission_audit import MissionAuditStore
from core.scheme.store import SchemeStore
from core.user_db import sqlite3
from core.user_paths import user_home

router = APIRouter(dependencies=[Depends(require_login)])
Page = Annotated[int, Query(ge=1)]
Size = Annotated[int, Query(ge=1, le=200)]


def board_mode():
    return current_role() == "admin" and bool(os.getenv("SOTABAND_RUNTIME_DIR"))


def database(audit=False):
    if board_mode():
        return settings.runtime.runtime_dir / ("audit.db" if audit else "mission.db")
    return user_home() / ("mission_audit.db" if audit else "mission.db")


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
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='missions'").fetchone()
                else None
            )
    except sqlite3.Error as exc:
        raise HTTPException(503, "运行库暂不可读") from exc


def authority(db):
    row = db.execute("SELECT body FROM authority").fetchone() if db else None
    return json.loads(row[0]) if row else AuthorityState().model_dump()


def audit_rows(mid, event_type=None, limit=100, offset=0):
    path = database(True)
    if not path.is_file() or not path.stat().st_size:
        return []
    if path.is_symlink():
        raise HTTPException(403, "审计库路径无效")
    try:
        with closing(MissionAuditStore(path, readonly=True)) as audit:
            return audit.query(mission_id=mid, event_type=event_type, limit=limit, offset=offset)
    except sqlite3.Error as exc:
        raise HTTPException(503, "审计库暂不可读") from exc


async def ops(method, path, **options):
    if not board_mode():
        return None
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
                raise HTTPException(403, "板端运维令牌不匹配")
            reply.raise_for_status()
            data = reply.json()
            return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


@router.get("/runtime-overview")
async def runtime_overview():
    live = await ops("GET", "status") or {}
    with snapshot() as db:
        counts = (
            dict(db.execute("SELECT status,count(*) FROM outbox GROUP BY status")) if db else {}
        )
        row = (
            db.execute(
                "SELECT body FROM missions WHERE phase='RUNNING' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if db
            else None
        )
        state = live.get("authority") or authority(db)
    enabled = live.get("enabled_scheme_count")
    if enabled is None:
        schemes = (
            SchemeStore(settings.runtime.release_root / "schemes") if board_mode() else store()
        )
        enabled = sum(s.enabled for s in schemes.load())
    return {
        "authority": state,
        "enabled_scheme_count": enabled,
        "host": {"alive": bool(live.get("alive")), "ready": bool(live.get("ready"))},
        "boundary": live.get("boundary") or {"alive": False, "ready": False, "agent_id": None},
        "active_mission": live.get("mission") if live else (json.loads(row[0]) if row else None),
        "outbox": {
            "pending": counts.get("PENDING", 0) + counts.get("RETRYING", 0),
            "expired": counts.get("EXPIRED_HUMAN_REVIEW", 0),
        },
        "source": "onboard" if board_mode() else "workbench",
        "can_abort": bool(
            board_mode()
            and live.get("alive")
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
async def list_missions(
    phase: str | None = None, scheme_id: str | None = None, page: Page = 1, page_size: Size = 30
):
    with snapshot() as db:
        rows, total = page_of(
            db,
            "missions",
            [("phase", phase), ("json_extract(body,'$.scheme_id')", scheme_id)],
            page,
            page_size,
        )
        state = authority(db)
        by_id = {m["mission_id"]: m for m in rows}
        for m in rows:
            m["holding"] = (
                m["mission_id"] == state["holder_mission_id"]
                and m["authority_epoch"] == state["authority_epoch"]
            )
            m["sync_status"] = "NONE"
        priority = ["NONE", "DELIVERED", "PENDING", "RETRYING", "EXPIRED_HUMAN_REVIEW"]
        if rows:
            keys = ",".join("?" for _ in rows)
            for mid, status in db.execute(
                f"SELECT json_extract(body,'$.payload_json.mission_id') AS mid,status FROM outbox WHERE mid IN ({keys})",
                list(by_id),
            ):
                m = by_id[mid]
                m["sync_status"] = max(m["sync_status"], status, key=priority.index)
        return {
            "missions": rows,
            "total": total,
            "page": page,
            "page_size": page_size,
            "authority": state,
        }


@router.get("/outbox")
async def list_outbox(status: str | None = None, page: Page = 1, page_size: Size = 30):
    with snapshot() as db:
        rows, total = page_of(db, "outbox", [("status", status)], page, page_size)
        return {"outbox": rows, "total": total, "page": page, "page_size": page_size}


@router.get("/{mission_id}")
async def mission_detail(mission_id: str):
    with snapshot() as db:
        row = (
            db.execute("SELECT body FROM missions WHERE mission_id=?", (mission_id,)).fetchone()
            if db
            else None
        )
        if not row:
            raise HTTPException(404, "任务不存在")
        mission = json.loads(row[0])
        artifacts = [
            json.loads(r[0])
            for r in db.execute("SELECT body FROM artifacts WHERE mission_id=?", (mission_id,))
        ]
        facts = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT body FROM outbox WHERE json_extract(body,'$.payload_json.mission_id')=? ORDER BY rowid DESC",
                (mission_id,),
            )
        ]
        latest = audit_rows(mission_id, "authority_changed", 1)
        return {
            "mission": mission,
            "authority": authority(db),
            "authority_snapshot": latest[0]["details"] if latest else None,
            "artifacts": artifacts,
            "outbox": facts,
        }


@router.get("/{mission_id}/audit")
async def mission_audit(
    mission_id: str, event_type: str | None = None, page: Page = 1, page_size: Size = 100
):
    events = audit_rows(mission_id, event_type, page_size + 1, (page - 1) * page_size)
    return {"events": events[:page_size], "has_more": len(events) > page_size}


class AbortRequest(BaseModel):
    authority_epoch: StrictInt


@router.post("/{mission_id}/abort", dependencies=[Depends(require_superuser)])
async def abort_mission(
    mission_id: str, body: AbortRequest | None = None, authority_epoch: int | None = None
):
    epoch = body.authority_epoch if body else authority_epoch
    if epoch is None or epoch < 0 or (authority_epoch is not None and authority_epoch != epoch):
        raise HTTPException(422, "缺少或无效的 authority_epoch")
    if not mission_id.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(422, "任务 ID 无效")
    status = await ops("GET", "status")
    if not status or not status.get("alive"):
        return {"ok": False, "code": "HOST_OFFLINE"}
    # 兼容模式会给匿名请求注入 uid=0，不能据此代持运维令牌。
    if not superuser_password_configured():
        raise HTTPException(403, "请配置工作台登录密码并以超级用户登录后中止任务")
    m = status.get("mission") or {}
    if m.get("mission_id") != mission_id or m.get("authority_epoch") != epoch:
        return {"ok": False, "code": "SUPERSEDED"}
    if not settings.runtime.ops_token:
        return {"ok": False, "code": "OPS_TOKEN_REQUIRED"}
    result = await ops(
        "POST",
        f"missions/{mission_id}/abort",
        params={"authority_epoch": epoch},
        headers={"X-Onboard-Ops-Token": settings.runtime.ops_token},
    )
    return result or {"ok": False, "code": "ABORT_UNCONFIRMED"}
