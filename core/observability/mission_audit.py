import json
import logging
from pathlib import Path
from threading import RLock

from core.mission.models import now_ms
from core.user_db import sqlite3
from core.user_paths import is_onboard_mode, onboard_audit_db, user_home


class MissionAuditStore:
    def __init__(self, path=None, *, readonly=False):
        self.path = Path(
            path or (onboard_audit_db() if is_onboard_mode() else user_home() / "mission_audit.db")
        )
        self.lock = RLock()
        if readonly:
            self.db = sqlite3.connect(
                self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25
            )
            self.db.row_factory = sqlite3.Row
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=0, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,at_ms INTEGER,event_type TEXT,mission_id TEXT,alert_id TEXT,details TEXT);
        CREATE INDEX IF NOT EXISTS mission_events ON events(mission_id,id);
        CREATE INDEX IF NOT EXISTS alerts ON events(alert_id,id);
        CREATE INDEX IF NOT EXISTS by_type ON events(event_type,id);
        """)

    def record(self, event_type, mission_id=None, alert_id=None, **details):
        try:
            with self.lock, self.db:
                self.db.execute(
                    "INSERT INTO events VALUES(NULL,?,?,?,?,?)",
                    (now_ms(), event_type, mission_id, alert_id, json.dumps(details, default=str)),
                )
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).exception("审计写入失败 %s", event_type)
            return False
        return True

    def query(
        self,
        *,
        mission_id=None,
        alert_id=None,
        event_type=None,
        start_ms=None,
        end_ms=None,
        limit=100,
        offset=0,
    ):
        conditions = []
        args = []
        for expr, v in (
            ("mission_id=?", mission_id),
            ("alert_id=?", alert_id),
            ("event_type=?", event_type),
            ("at_ms>=?", start_ms),
            ("at_ms<=?", end_ms),
        ):
            if v is not None:
                conditions.append(expr)
                args.append(v)
        where = " AND ".join(conditions) or "1"
        with self.lock:
            rows = self.db.execute(
                f"SELECT * FROM events WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*args, max(1, min(limit, 1000)), max(0, offset)),
            ).fetchall()
        return [dict(row) | {"details": json.loads(row["details"])} for row in rows]

    def close(self):
        self.db.close()
