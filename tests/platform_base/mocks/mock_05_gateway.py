"""跨进程 05 模拟器。工具、04 和测试驱动各自打开连接，共享设备日志。"""

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path


class Mock05Gateway:
    def __init__(self, home=None):
        self.home = Path(home or os.environ["SOTABAND_USER_HOME"])
        self.path = self.home / "mock05.db"

    def setup(self, model="HM2", capabilities=("ptz", "visible", "ir")):
        if model not in {"K40T", "HM2", "HM3"}:
            raise ValueError(model)
        self.home.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE config(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE events(kind TEXT,body TEXT);
            CREATE TABLE commands(id TEXT PRIMARY KEY,tool TEXT,reply TEXT);
            CREATE TABLE archive(key TEXT PRIMARY KEY,body TEXT);
            """)
        self.configure(model=model, capabilities=capabilities, online=True)
        return self

    def sql(self, query, *args):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            return db.execute(query, args).fetchall()

    def configure(self, **options):
        for k, v in options.items():
            self.sql("INSERT OR REPLACE INTO config VALUES(?,?)", k, json.dumps(v))

    def config(self):
        return {k: json.loads(v) for k, v in self.sql("SELECT * FROM config")}

    def log(self, kind, **data):
        self.sql("INSERT INTO events VALUES(?,?)", kind, json.dumps(data))

    def events(self, kind):
        return [
            json.loads(row[0])
            for row in self.sql("SELECT body FROM events WHERE kind=? ORDER BY rowid", kind)
        ]

    def query_status(self, request_id):
        self.log("query", request_id=request_id)
        rows = self.sql("SELECT reply FROM commands WHERE id=?", request_id)
        return json.loads(rows[0][0]) if rows and rows[0][0] and self.config()["online"] else None

    def deliver(self, fact):
        if not self.config()["online"]:
            return False
        self.sql(
            "INSERT OR IGNORE INTO archive VALUES(?,?)",
            fact.idempotency_key,
            fact.model_dump_json(),
        )
        return True

    def execute(self, tool, params):
        ctx = json.loads(os.environ["SOTABAND_TOOL_CONTEXT"])
        rid = ctx["request_id"]
        cfg = self.config()
        self.log("send", tool=tool, params=params, **ctx)
        if not cfg["online"]:
            return {"code": "NOT_ONLINE"}
        try:
            self.sql("INSERT INTO commands VALUES(?,?,NULL)", rid, tool)
        except sqlite3.IntegrityError:
            return {"code": "DUPLICATE_REQUEST", "original_request_id": rid}
        while tool == "ptz_position_set" and self.config().get("hold_position"):
            time.sleep(0.01)
        time.sleep(cfg.get("delay", {}).get(tool, 0))
        code = cfg.get("fault", {}).get(tool)
        if code and code not in {"DUPLICATE_REQUEST", "TIMEOUT"}:
            return {"code": code, "phase": "REJECTED"}
        if code == "TIMEOUT" and cfg.get("unconfirmed"):
            return {"code": "TIMEOUT"}
        data = {"request_id": rid}
        quality = {"status": "LIVE", "age_ms": 1}
        if tool == "photo_capture":
            channel = params["camera"]["channel"]
            data.update(
                file_id=rid,
                file_name=rid + ".jpg",
                media_type="ir" if channel == 2 else "visible",
                upload_state="LOCAL_ONLY",
                sha256=hashlib.sha256(rid.encode()).hexdigest(),
                quality=quality,
            )
        if tool == "thermal_measure_once":
            data.update(average_temperature=22.5)
        reply = {
            "code": "OK",
            "phase": "SUCCEEDED",
            "final": True,
            "data": data,
            "evidence": "telemetry",
            "quality": quality,
        }
        self.sql("UPDATE commands SET reply=? WHERE id=?", json.dumps(reply), rid)
        self.log("completed", request_id=rid)
        if code:
            return {"code": code, "original_request_id": rid}
        return reply
