"""Adapter 本地存储：请求记录、工具结果、业务幂等、审计、媒体索引。

位置：由调用方传入 db_path（通常在 SOTABAND_USER_HOME/data/robot/adapter.db）。
规则：所有写入用事务；不存令牌、下载链接、图片 Base64。
"""
from __future__ import annotations

import json

# TRADEOFF: 保持标准库 sqlite3 直连，不 import core.user_db 连接池 |
# 降低: _robot 工具独立 venv 零平台依赖、可单独加载 | 增加: 无 pysqlite3 回退，依赖宿主 sqlite3 |
# 触发重构条件: 目标发行版缺标准库 sqlite3 扩展或平台把驱动统一变成硬门禁时
import sqlite3
import time
from contextlib import closing
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  request_id TEXT PRIMARY KEY,
  tool TEXT NOT NULL,
  topic TEXT NOT NULL,
  envelope TEXT NOT NULL,
  phase TEXT,
  final INTEGER,
  outcome TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tool_results (
  request_id TEXT PRIMARY KEY,
  result TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dedup (
  biz_key TEXT PRIMARY KEY,
  request_id TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id TEXT,
  tool TEXT,
  phase TEXT,
  evidence TEXT,
  error_code TEXT,
  elapsed_ms INTEGER,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS media (
  file_id TEXT PRIMARY KEY,
  file_name TEXT,
  local_path TEXT,
  sha256 TEXT,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS missions (
  alert_id TEXT PRIMARY KEY,
  mission_id TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_counters (
  day TEXT PRIMARY KEY,
  seq INTEGER NOT NULL
);
"""


def _now_ms() -> int:
    return int(time.time() * 1000)


class Store:
    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=30.0)

    def _init(self) -> None:
        # TRADEOFF: 用回滚日志（DELETE）替代 WAL | 降低: Windows 下最后一个连接关闭时
        # WAL checkpoint 删除 -wal/-shm 与并发新建连接竞争报 SQLITE_READONLY | 增加:
        # 读写不能并行，但本库写入已由 BEGIN IMMEDIATE 串行化，04 场景读多在独立进程
        # 触发重构条件: 出现实测高并发读写吞吐瓶颈且目标环境不再是 Windows 时
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executescript(SCHEMA)
            self._migrate(conn)

    def _migrate(self, conn) -> None:
        """旧库增量列迁移钩子（CREATE TABLE IF NOT EXISTS 不会给旧表补列）。

        当前为首版 schema，无需迁移；后续新增列必须在这里按 PRAGMA table_info
        检查缺列后 ALTER TABLE 补列。
        """
        return

    # ── 请求与结果 ──────────────────────────────────────

    _MAX_LOG_ROWS = 500

    def _prune_table(self, conn: sqlite3.Connection, table: str, keep: int | None = None) -> None:
        """只保留最近 keep 条流水记录，防止 SQLite 长期运行无限膨胀。"""
        limit = int(self._MAX_LOG_ROWS if keep is None else keep)
        conn.execute(
            f"DELETE FROM {table} WHERE rowid NOT IN ("
            f"SELECT rowid FROM {table} ORDER BY created_at DESC, rowid DESC LIMIT ?)",
            (limit,),
        )

    def remember_request(self, request_id: str, tool: str, topic: str, envelope: dict) -> None:
        now = _now_ms()
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO requests"
                " (request_id, tool, topic, envelope, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?)",
                (request_id, tool, topic,
                 json.dumps(envelope, ensure_ascii=False), now, now),
            )
            self._prune_table(conn, "requests")

    def update_outcome(self, request_id: str, outcome: dict) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE requests SET phase=?, final=?, outcome=?, updated_at=?"
                " WHERE request_id=?",
                (outcome.get("phase"), 1 if outcome.get("final") else 0,
                 json.dumps(outcome, ensure_ascii=False), _now_ms(), request_id),
            )

    def save_result(self, request_id: str, result: dict) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO tool_results (request_id, result, created_at)"
                " VALUES (?,?,?)",
                (request_id, json.dumps(result, ensure_ascii=False), _now_ms()),
            )
            self._prune_table(conn, "tool_results")

    def get_result(self, request_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT result FROM tool_results WHERE request_id=?", (request_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    # ── 业务幂等 ────────────────────────────────────────

    def dedup_lookup(self, biz_key: str, window_s: int = 60) -> str | None:
        cutoff = _now_ms() - int(window_s) * 1000
        with self._conn() as conn:
            row = conn.execute(
                "SELECT request_id, created_at FROM dedup WHERE biz_key=?", (biz_key,)
            ).fetchone()
            if not row:
                return None
            if row[1] < cutoff:
                conn.execute("DELETE FROM dedup WHERE biz_key=?", (biz_key,))
                return None
            return row[0]

    def dedup_remember(self, biz_key: str, request_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO dedup (biz_key, request_id, created_at)"
                " VALUES (?,?,?)",
                (biz_key, request_id, _now_ms()),
            )

    def dedup_reserve(self, biz_key: str, new_request_id: str,
                      window_s: int = 60, is_success=None) -> tuple[str, bool, bool]:
        """单事务占位业务幂等键，替代「先查后写」两次连接。

        返回 (request_id, created, previous_failed)：
        - created=True：用 new_request_id 占位成功，调用方应真正下发；
          previous_failed=True 表示覆盖了窗口内上次未成功的记录；
        - created=False：窗口内已有未过期记录且上次结果为空或成功，复用 request_id。
        """
        cutoff = _now_ms() - int(window_s) * 1000
        # TRADEOFF: BEGIN IMMEDIATE 把查旧记录/判结果/写占位收进同一写事务 |
        # 降低: 并发同业务键双查空后各自下发物理动作 | 增加: 同库写锁串行等待（timeout=30s） |
        # 触发重构条件: 业务幂等迁移到服务端或改由平台统一分配请求编号时
        with closing(self._conn()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT request_id, created_at FROM dedup WHERE biz_key=?",
                    (biz_key,),
                ).fetchone()
                previous_failed = False
                if row and row[1] >= cutoff:
                    existing = row[0]
                    res_row = conn.execute(
                        "SELECT result FROM tool_results WHERE request_id=?",
                        (existing,),
                    ).fetchone()
                    cached = None
                    if res_row is not None:
                        try:
                            cached = json.loads(res_row[0])
                        except (TypeError, ValueError):
                            cached = None
                    ok = (cached is None or is_success is None
                          or bool(is_success(cached)))
                    if ok:
                        conn.commit()
                        return existing, False, False
                    previous_failed = True
                now = _now_ms()
                conn.execute("DELETE FROM dedup WHERE created_at < ?", (now - 3600_000,))
                conn.execute(
                    "INSERT INTO dedup (biz_key, request_id, created_at)"
                    " VALUES (?,?,?)"
                    " ON CONFLICT(biz_key) DO UPDATE SET"
                    " request_id=excluded.request_id, created_at=excluded.created_at",
                    (biz_key, new_request_id, now),
                )
                conn.commit()
                return new_request_id, True, previous_failed
            except Exception:
                conn.rollback()
                raise

    # ── 审计 ────────────────────────────────────────────

    def audit(self, request_id: str, tool: str, phase: str, evidence: str,
              error_code: str | None = None, elapsed_ms: int | None = None) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO audit (request_id, tool, phase, evidence, error_code,"
                " elapsed_ms, created_at) VALUES (?,?,?,?,?,?,?)",
                (request_id, tool, phase, evidence, error_code, elapsed_ms, _now_ms()),
            )
            self._prune_table(conn, "audit")

    # ── 媒体索引 ────────────────────────────────────────

    def record_media(self, file_id: str, file_name: str | None,
                     local_path: str | None, sha256: str | None) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO media (file_id, file_name, local_path,"
                " sha256, created_at) VALUES (?,?,?,?,?)",
                (file_id, file_name, local_path, sha256, _now_ms()),
            )
            self._prune_table(conn, "media")

    # ── 任务编号占位 ────────────────────────────────────

    def ensure_mission(self, alert_id: str, day: str | None = None) -> str:
        """同一 alert_id 的多轮共用一个 mission_id：M-<yyyyMMdd>-<4位序号>。

        序号来自 SQLite 当日自增（daily_counters），事务内分配。
        """
        key = str(alert_id or "").strip()
        if not key:
            raise ValueError("alert_id 不能为空")
        day = day or time.strftime("%Y%m%d")
        # TRADEOFF: BEGIN IMMEDIATE 跨进程写锁串行化编号分配，零 schema 变更 |
        # 降低: 并发 mission_id 重复/串号与 daily_counters 首行唯一冲突 |
        # 增加: 同库并发写锁等待（上限由 _conn timeout=30s 约束） |
        # 触发重构条件: 未来迁移到服务端数据库或单库写锁成为实测瓶颈时
        with closing(self._conn()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT mission_id FROM missions WHERE alert_id=?", (key,)
                ).fetchone()
                if row:
                    conn.commit()
                    return row[0]
                conn.execute(
                    "INSERT INTO daily_counters (day, seq) VALUES (?, 1)"
                    " ON CONFLICT(day) DO UPDATE SET seq = seq + 1",
                    (day,),
                )
                seq = conn.execute(
                    "SELECT seq FROM daily_counters WHERE day=?", (day,)
                ).fetchone()[0]
                mission_id = f"M-{day}-{int(seq):04d}"
                conn.execute(
                    "INSERT INTO missions (alert_id, mission_id, created_at) VALUES (?,?,?)",
                    (key, mission_id, _now_ms()),
                )
                self._prune_table(conn, "missions")
                conn.commit()
                return mission_id
            except Exception:
                conn.rollback()
                raise
