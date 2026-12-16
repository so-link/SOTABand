"""仅保存事实，补报目标由宿主选择，绝不解释载荷为工具调用。"""

from core.mission.models import OutboxRecord, now_ms


def _check(value):
    if isinstance(value, dict):
        for k, v in value.items():
            if k.lower() in {
                "tool",
                "tool_id",
                "action",
                "command",
                "cmd",
                "params",
                "args",
                "steps",
                "method",
                "topic",
                "operation",
                "raw_binding",
                "control",
                "dispatch",
            }:
                raise ValueError("physical commands forbidden")
            _check(v)
    elif isinstance(value, list):
        for item in value:
            _check(item)


def insert_fact(db, record):
    r = OutboxRecord.model_validate(record.model_dump())
    _check(r.payload_json)
    if r.target not in {"archive", "cloud", "human_review", "local", "06"}:
        raise ValueError("invalid fact target")
    return db.execute(
        "INSERT INTO outbox VALUES(?,?,?,?,?) ON CONFLICT(idempotency_key) DO NOTHING",
        (r.outbox_id, r.idempotency_key, r.status, r.model_dump_json(), r.created_ms + r.ttl_ms),
    ).rowcount


class Outbox:
    def __init__(self, store, audit=None):
        self.store = store
        self.audit = audit

    def _audit(self, event, r):
        if self.audit:
            self.audit.record(
                event,
                mission_id=r.payload_json.get("mission_id"),
                alert_id=r.payload_json.get("alert_id"),
                outbox_id=r.outbox_id,
            )

    def enqueue(self, record):
        with self.store.transaction() as db:
            created = insert_fact(db, record)
            row = db.execute(
                "SELECT body FROM outbox WHERE idempotency_key=?", (record.idempotency_key,)
            ).fetchone()
        if created:
            self._audit("outbox_enqueued", record)
        return OutboxRecord.model_validate_json(row[0])

    def expire(self, now=None):
        now = now_ms() if now is None else now
        expired = []
        with self.store.transaction() as db:
            for row in db.execute(
                "SELECT body FROM outbox WHERE status IN ('PENDING','RETRYING') AND expires_ms<=?",
                (now,),
            ).fetchall():
                r = OutboxRecord.model_validate_json(row[0])
                r.status = "EXPIRED_HUMAN_REVIEW"
                self._update(db, r)
                expired.append(r)
        for r in expired:
            self._audit("outbox_expired", r)

    def pending(self, now=None):
        self.expire(now)
        return [
            OutboxRecord.model_validate_json(row[0])
            for row in self.store.db.execute(
                "SELECT body FROM outbox WHERE status IN ('PENDING','RETRYING') ORDER BY rowid"
            )
        ]

    @staticmethod
    def _update(db, r):
        db.execute(
            "UPDATE outbox SET status=?,body=? WHERE outbox_id=?",
            (r.status, r.model_dump_json(), r.outbox_id),
        )

    def acknowledge(self, outbox_id, delivered):
        with self.store.transaction() as db:
            row = db.execute("SELECT body FROM outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
            if not row:
                raise KeyError(outbox_id)
            r = OutboxRecord.model_validate_json(row[0])
            if r.status not in {"PENDING", "RETRYING"}:
                return r
            r.attempt_count += 1
            r.status = "DELIVERED" if delivered else "RETRYING"
            if not delivered and now_ms() >= r.created_ms + r.ttl_ms:
                r.status = "EXPIRED_HUMAN_REVIEW"
            self._update(db, r)
        if r.status == "DELIVERED":
            self._audit("outbox_delivered", r)
        return r
