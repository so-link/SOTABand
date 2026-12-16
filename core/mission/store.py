"""Mission 单写连接。所有事务无 await，禁止等待被其他进程占用的写锁。"""

from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from core.mission.models import AuthorityState, MissionState
from core.user_db import sqlite3
from core.user_paths import is_onboard_mode, onboard_mission_db, user_home


class MissionStore:
    def __init__(self, path=None):
        self.path = Path(
            path or (onboard_mission_db() if is_onboard_mode() else user_home() / "mission.db")
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        self.db = sqlite3.connect(self.path, timeout=0, check_same_thread=False)
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS authority(id INTEGER PRIMARY KEY CHECK(id=1),body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS missions(mission_id TEXT PRIMARY KEY,phase TEXT,body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS observations(observation_id TEXT PRIMARY KEY,mission_id TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS outbox(outbox_id TEXT PRIMARY KEY,idempotency_key TEXT UNIQUE,status TEXT,body TEXT NOT NULL,expires_ms INTEGER);
        CREATE INDEX IF NOT EXISTS pending ON outbox(status,expires_ms);
        CREATE TABLE IF NOT EXISTS artifacts(mission_id TEXT,file_id TEXT,body TEXT,PRIMARY KEY(mission_id,file_id));
        CREATE TABLE IF NOT EXISTS cooldown(tool_id TEXT,at_ms INTEGER);
        CREATE INDEX IF NOT EXISTS rates ON cooldown(tool_id,at_ms);
        """)

    @contextmanager
    def transaction(self):
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield self.db

    def authority(self):
        row = self.db.execute("SELECT body FROM authority").fetchone()
        return AuthorityState.model_validate_json(row[0]) if row else AuthorityState()

    def get(self, mid):
        row = self.db.execute("SELECT body FROM missions WHERE mission_id=?", (mid,)).fetchone()
        return MissionState.model_validate_json(row[0]) if row else None

    def by_observation(self, observation_id):
        row = self.db.execute(
            "SELECT mission_id FROM observations WHERE observation_id=?", (observation_id,)
        ).fetchone()
        return self.get(row[0]) if row else None

    def unfinished(self):
        return [
            MissionState.model_validate_json(r[0])
            for r in self.db.execute(
                "SELECT body FROM missions WHERE phase IN ('RUNNING','CREATED','CANCELLING')"
            )
        ]

    def save(self, state, missions=(), facts=(), *, observation_id=None):
        from core.mission.outbox import insert_fact

        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO authority VALUES(1,?)", (state.model_dump_json(),))
            for m in missions:
                db.execute(
                    "INSERT OR REPLACE INTO missions VALUES(?,?,?)",
                    (m.mission_id, m.phase, m.model_dump_json()),
                )
            if observation_id:
                db.execute(
                    "INSERT INTO observations VALUES(?,?)",
                    (observation_id, state.holder_mission_id),
                )
            for fact in facts:
                insert_fact(db, fact)

    def close(self):
        self.db.close()
