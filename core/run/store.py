"""Host-owned durable records. Never hold a transaction across an await."""

import json
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from core.run.models import OperationRecord, RunState, now_ms
from core.user_db import sqlite3
from core.user_paths import is_onboard_mode, onboard_runtime_dir, user_home


def database_path(name):
    return (onboard_runtime_dir() if is_onboard_mode() else user_home()) / name


class RunStore:
    def __init__(self, path=None):
        self.path = Path(path or database_path("run.db"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        self.healthy = True
        self.db = sqlite3.connect(self.path, timeout=0, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS runs(
                run_id TEXT PRIMARY KEY, phase TEXT NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS trigger_dedup(
                source TEXT, event_id TEXT, digest TEXT NOT NULL,
                run_id TEXT UNIQUE REFERENCES runs, PRIMARY KEY(source,event_id));
            CREATE TABLE IF NOT EXISTS artifacts(
                run_id TEXT REFERENCES runs, artifact_id TEXT, body TEXT NOT NULL,
                PRIMARY KEY(run_id,artifact_id));
            CREATE TABLE IF NOT EXISTS operations(
                operation_id TEXT PRIMARY KEY, run_id TEXT REFERENCES runs,
                dispatch_state TEXT NOT NULL, body TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS operations_by_run ON operations(run_id);
        """)

    @contextmanager
    def transaction(self):
        with self.lock:
            try:
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    yield self.db
            except (sqlite3.Error, OSError):
                self.healthy = False
                raise

    def get(self, run_id):
        with self.lock:
            row = self.db.execute("SELECT body FROM runs WHERE run_id=?", (run_id,)).fetchone()
            return RunState.model_validate_json(row[0]) if row else None

    def admit(self, run: RunState, digest: str, capacity: int):
        """Source is bound by the host. Check duplicates before reserving a slot."""
        with self.transaction() as db:
            key = (run.trigger_source, run.trigger_id)
            prev = db.execute(
                "SELECT digest, run_id FROM trigger_dedup WHERE source=? AND event_id=?", key
            ).fetchone()
            if prev:
                if prev[0] != digest:
                    return "EVENT_CONFLICT", None
                return "DUPLICATE", self.get(prev[1])
            count = db.execute(
                "SELECT count(*) FROM runs WHERE phase IN ('CREATED','RUNNING','CANCELLING')"
            ).fetchone()[0]
            if count >= capacity:
                return "RUN_BUSY", None
            db.execute(
                "INSERT INTO runs VALUES(?,?,?)", (run.run_id, run.phase, run.model_dump_json())
            )
            db.execute("INSERT INTO trigger_dedup VALUES(?,?,?,?)", (*key, digest, run.run_id))
            return "CREATED", run

    def update(self, run):
        with self.transaction() as db:
            db.execute(
                "UPDATE runs SET phase=?,body=? WHERE run_id=?",
                (run.phase, run.model_dump_json(), run.run_id),
            )

    trace_capacity = 512

    def graph_event(self, run_id, seq, body):
        """Upsert the same activation at start and finish. Late finishes never evict newer slots."""
        with self.transaction() as db:
            # Leave a V1-only database unchanged until the first graph activation.
            db.execute("""
            CREATE TABLE IF NOT EXISTS graph_trace(
                run_id TEXT REFERENCES runs, slot INTEGER, seq INTEGER, body TEXT NOT NULL,
                PRIMARY KEY(run_id,slot));
            """)
            db.execute(
                "INSERT INTO graph_trace VALUES(?,?,?,?) ON CONFLICT(run_id,slot) DO UPDATE "
                "SET seq=excluded.seq,body=excluded.body WHERE excluded.seq>=graph_trace.seq",
                (run_id, seq % self.trace_capacity, seq, json.dumps(body, ensure_ascii=False)),
            )

    def graph(self, run_id):
        with self.lock:
            return self.read_graph(self.db, run_id)

    @staticmethod
    def read_graph(db, run_id):
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='graph_trace'"
        ).fetchone():
            return {"total": 0, "omitted": 0, "activations": []}
        rows = db.execute(
            "SELECT seq,body FROM graph_trace WHERE run_id=? ORDER BY seq", (run_id,)
        ).fetchall()
        total = rows[-1][0] if rows else 0
        return {
            "total": total,
            "omitted": total - len(rows),
            "activations": [json.loads(body) for _, body in rows],
        }

    def operation(self, operation_id):
        with self.lock:
            row = self.db.execute(
                "SELECT body FROM operations WHERE operation_id=?", (operation_id,)
            ).fetchone()
            return OperationRecord.model_validate_json(row[0]) if row else None

    def reserve_operation(self, op: OperationRecord) -> OperationRecord | None:
        """Insert exactly one durable intent. Only its creator may send."""
        with self.transaction() as db:
            previous = self.operation(op.operation_id)
            if previous:
                if (previous.run_id, previous.tool_id, previous.actor, previous.params_digest) != (
                    op.run_id,
                    op.tool_id,
                    op.actor,
                    op.params_digest,
                ):
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                return previous
            db.execute(
                "INSERT INTO operations VALUES(?,?,?,?)",
                (op.operation_id, op.run_id, op.dispatch_state, op.model_dump_json()),
            )
            return None

    def save_operation(self, op: OperationRecord):
        """Advance an existing intent only. Do not replace a completed or uncertain fact."""
        with self.transaction() as db:
            current = self.operation(op.operation_id)
            if (
                not current
                or current.request_id != op.request_id
                or current.dispatch_state not in ("not_dispatched", "dispatched")
            ):
                raise ValueError("INVALID_OPERATION_RESULT")
            db.execute(
                "UPDATE operations SET dispatch_state=?,body=? WHERE operation_id=?",
                (op.dispatch_state, op.model_dump_json(), op.operation_id),
            )

    def recover(self):
        """One startup transaction, after acquiring the exclusive host lock."""
        with self.transaction() as db:
            rows = db.execute(
                "SELECT body FROM runs WHERE phase IN ('CREATED','RUNNING','CANCELLING')"
            ).fetchall()
            for (body,) in rows:
                run = RunState.model_validate_json(body).model_copy(
                    update={
                        "phase": "INTERRUPTED",
                        "termination_reason": "HOST_RESTART",
                        "updated_ms": now_ms(),
                    }
                )
                db.execute(
                    "UPDATE runs SET phase=?,body=? WHERE run_id=?",
                    (run.phase, run.model_dump_json(), run.run_id),
                )
            rows = db.execute(
                "SELECT body FROM operations WHERE dispatch_state IN ('not_dispatched','dispatched')"
            ).fetchall()
            for (body,) in rows:
                op = OperationRecord.model_validate_json(body).model_copy(
                    update={
                        "dispatch_state": "unknown",
                        "status": "unknown",
                        "code": "UNKNOWN",
                        "updated_ms": now_ms(),
                    }
                )
                db.execute(
                    "UPDATE operations SET dispatch_state=?,body=? WHERE operation_id=?",
                    (op.dispatch_state, op.model_dump_json(), op.operation_id),
                )

    def close(self):
        self.db.close()
