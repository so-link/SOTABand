"""机器人动作适配：只读调试接口（运行进度、按请求编号查结果与审计）。

数据来源：
- 进度：<用户目录>/data/robot/progress-<run>.jsonl（每次运行独立文件，工具运行期间追加，
  只含动作/阶段/数值）
- 历史与审计：<用户目录>/data/robot/adapter.db（requests / tool_results / audit），只读查询
路径统一由 core/user_paths.py 的 robot_data_dir / robot_db_path 提供；
数据库表结构出处为 resources/tools/_robot/store.py（tests/test_robot_routes.py 校验一致）。
不改表结构，不触发任何机器人动作。
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import require_login
from core.user_paths import robot_data_dir, robot_db_path

# 显式挂登录依赖（对齐 mission_routes.py）：多用户模式必须登录；单用户模式
# 由 app/main.py 全局中间件注入匿名超管身份，require_login 仍放行。
router = APIRouter(dependencies=[Depends(require_login)])

# 本次运行标识：交互层 call_tool 生成的 uuid hex 或工具自生成的 run-... 标识。
_RUN_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

# P2：进度文件只读尾部有界字节，避免大文件整文件读入阻塞事件循环
_MAX_PROGRESS_READ_BYTES = 4 * 1024 * 1024


def _read_progress_tail(path: Path, limit: int) -> list[dict]:
    """读取进度文件尾部（最多 _MAX_PROGRESS_READ_BYTES 字节）并返回最后 limit 条。"""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    read_size = min(size, _MAX_PROGRESS_READ_BYTES)
    try:
        with open(path, "rb") as f:
            f.seek(size - read_size)
            data = f.read(read_size)
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    if size > read_size and lines:
        lines = lines[1:]  # 第一行可能从中间截断
    items: list[dict] = []
    for line in lines[-limit:]:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            items.append(obj)
    return items


@router.get("/progress")
async def robot_progress(limit: int = Query(default=20, ge=1, le=100),
                         run: str = Query(..., min_length=1, max_length=80)):
    """最近 N 条运行进度（实时展示用）；只读该运行独立进度文件 progress-<run>.jsonl。"""
    if not _RUN_RE.fullmatch(run):
        raise HTTPException(400, "run 参数非法")
    path = robot_data_dir() / f"progress-{run}.jsonl"
    items = _read_progress_tail(path, limit) if path.is_file() else []
    return {"progress": items}


def _open_ro(db_path: Path) -> sqlite3.Connection:
    """只读打开 Adapter 数据库：库文件不存在/不可读时报错，绝不回退可写连接建空库。"""
    resolved = db_path.resolve()
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


@router.get("/records")
async def robot_records(limit: int = Query(default=20, ge=1, le=200),
                        request_id: str | None = None):
    """最近的机器人调用审计记录；可按请求编号过滤。"""
    db_path = robot_db_path()
    if not db_path.is_file():
        return {"records": []}
    conn = _open_ro(db_path)
    try:
        if not _has_table(conn, "audit"):
            return {"records": []}
        if request_id:
            rows = conn.execute(
                "SELECT request_id, tool, phase, evidence, error_code, elapsed_ms, created_at"
                " FROM audit WHERE request_id=? ORDER BY id DESC LIMIT ?",
                (request_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT request_id, tool, phase, evidence, error_code, elapsed_ms, created_at"
                " FROM audit ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return {"records": [dict(r) for r in rows]}
    finally:
        conn.close()


@router.get("/records/{request_id}")
async def robot_record_detail(request_id: str):
    """按请求编号取审计记录与工具结果（完整回执 JSON）。"""
    db_path = robot_db_path()
    if not db_path.is_file():
        raise HTTPException(404, "没有机器人运行记录")
    conn = _open_ro(db_path)
    try:
        records: list[dict] = []
        if _has_table(conn, "audit"):
            records = [dict(r) for r in conn.execute(
                "SELECT request_id, tool, phase, evidence, error_code, elapsed_ms, created_at"
                " FROM audit WHERE request_id=? ORDER BY id DESC",
                (request_id,),
            ).fetchall()]
        result_obj = None
        if _has_table(conn, "tool_results"):
            row = conn.execute(
                "SELECT result FROM tool_results WHERE request_id=?", (request_id,)
            ).fetchone()
            if row is not None:
                try:
                    result_obj = json.loads(row["result"])
                except (TypeError, ValueError):
                    result_obj = None
        if not records and result_obj is None:
            # 没有该请求记录时也带上近期记录数量，便于前端提示
            total = 0
            if _has_table(conn, "audit"):
                total = conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
            raise HTTPException(404, f"未找到请求 {request_id} 的记录（现有审计 {total} 条）")
        return {"request_id": request_id, "records": records, "result": result_obj}
    finally:
        conn.close()
