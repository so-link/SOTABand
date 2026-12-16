from core.mission.models import now_ms


class CooldownTracker:
    def __init__(self, store):
        self.store = store

    def consume(self, tool_id, cooldown_ms, rate_limit_per_min):
        with self.store.transaction() as db:
            now = now_ms()
            last, count = db.execute(
                """SELECT max(at_ms),count(CASE WHEN at_ms>? THEN 1 END)
                FROM cooldown WHERE tool_id=?""",
                (now - 60000, tool_id),
            ).fetchone()
            if last is not None and now - last < cooldown_ms:
                return False
            if rate_limit_per_min and count >= rate_limit_per_min:
                return False
            # 始终保留上次记录和一分钟窗口，切换方案后更长的冷却仍能生效。
            db.execute("DELETE FROM cooldown WHERE tool_id=? AND at_ms<=?", (tool_id, now - 60000))
            db.execute("INSERT INTO cooldown VALUES(?,?)", (tool_id, now))
        return True
