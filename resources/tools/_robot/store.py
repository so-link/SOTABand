"""Adapter 本地存储：请求记录、工具结果、业务幂等、审计、媒体索引。

位置：由调用方传入 db_path（通常在 SOTABAND_USER_HOME/data/robot/adapter.db）。
规则：所有写入用事务；不存令牌、下载链接、图片 Base64。
"""
from __future__ import annotations

import json
import sqlite3
import time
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
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init(self) -> None:
        with self._conn() as conn:
            conn.executescript(SCHEMA)

    # ── 请求与结果 ──────────────────────────────────────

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

    # ── 审计 ────────────────────────────────────────────

    def audit(self, request_id: str, tool: str, phase: str, evidence: str,
              error_code: str | None = None, elapsed_ms: int | None = None) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO audit (request_id, tool, phase, evidence, error_code,"
                " elapsed_ms, created_at) VALUES (?,?,?,?,?,?,?)",
                (request_id, tool, phase, evidence, error_code, elapsed_ms, _now_ms()),
            )

    # ── 媒体索引 ────────────────────────────────────────

    def record_media(self, file_id: str, file_name: str | None,
                     local_path: str | None, sha256: str | None) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO media (file_id, file_name, local_path,"
                " sha256, created_at) VALUES (?,?,?,?,?)",
                (file_id, file_name, local_path, sha256, _now_ms()),
            )

    # ── 任务编号占位 ────────────────────────────────────

    def ensure_mission(self, alert_id: str, day: str | None = None) -> str:
        """同一 alert_id 的多轮共用一个 mission_id：M-<yyyyMMdd>-<4位序号>。

        序号来自 SQLite 当日自增（daily_counters），事务内分配。
        """
        key = str(alert_id or "").strip()
        if not key:
            raise ValueError("alert_id 不能为空")
        day = day or time.strftime("%Y%m%d")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT mission_id FROM missions WHERE alert_id=?", (key,)
            ).fetchone()
            if row:
                return row[0]
            counter = conn.execute(
                "SELECT seq FROM daily_counters WHERE day=?", (day,)
            ).fetchone()
            seq = (int(counter[0]) if counter else 0) + 1
            if counter:
                conn.execute("UPDATE daily_counters SET seq=? WHERE day=?", (seq, day))
            else:
                conn.execute(
                    "INSERT INTO daily_counters (day, seq) VALUES (?,?)", (day, seq)
                )
            mission_id = f"M-{day}-{seq:04d}"
            conn.execute(
                "INSERT INTO missions (alert_id, mission_id, created_at) VALUES (?,?,?)",
                (key, mission_id, _now_ms()),
            )
            return mission_id
