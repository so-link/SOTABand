"""Separate audit journal. Actor and event origin are assigned by the host."""

import json
import logging
from pathlib import Path
from threading import RLock

from core.run.models import now_ms
from core.run.store import database_path
from core.user_db import sqlite3


class RunAuditStore:
    def __init__(self, path=None, *, readonly=False):
        self.path = Path(path or database_path("run_audit.db"))
        self.lock = RLock()
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(
            self.path.resolve().as_uri() + "?mode=ro" if readonly else self.path,
            uri=readonly,
            timeout=0,
            check_same_thread=False,
        )
        self.db.row_factory = sqlite3.Row
        if not readonly:
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS events(
                    id INTEGER PRIMARY KEY, at_ms INTEGER NOT NULL, event_type TEXT NOT NULL,
                    run_id TEXT, actor TEXT NOT NULL, source TEXT NOT NULL, details TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS events_by_run ON events(run_id,id);
                CREATE INDEX IF NOT EXISTS events_by_type ON events(event_type,id);
            """)

    def record(self, event_type, run_id=None, *, actor="host", **details):
        return self._write("host", event_type, run_id, actor, details)

    def report(self, actor, event_type, details, *, run_id=None):
        return self._write("agent", event_type, run_id, actor, details)

    def _write(self, source, event_type, run_id, actor, details):
        try:
            body = json.dumps(details, allow_nan=False)
            with self.lock, self.db:
                self.db.execute(
                    "INSERT INTO events VALUES(NULL,?,?,?,?,?,?)",
                    (now_ms(), event_type, run_id, actor, source, body),
                )
        except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError, RecursionError):
            logging.getLogger(__name__).exception("Audit write failed: %s", event_type)
            return False
        return True

    def query(
        self,
        *,
        run_id=None,
        event_type=None,
        actor=None,
        source=None,
        start_ms=None,
        end_ms=None,
        limit=100,
        offset=0,
    ):
        filters = [
            ("run_id=?", run_id),
            ("event_type=?", event_type),
            ("actor=?", actor),
            ("source=?", source),
            ("at_ms>=?", start_ms),
            ("at_ms<=?", end_ms),
        ]
        selected = [(term, v) for term, v in filters if v is not None]
        where = " AND ".join(term for term, _ in selected) or "1"
        with self.lock:
            rows = self.db.execute(
                f"SELECT * FROM events WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                [v for _, v in selected] + [max(1, min(limit, 1000)), max(offset, 0)],
            ).fetchall()
        return [dict(row) | {"details": json.loads(row["details"])} for row in rows]

    def close(self):
        self.db.close()
