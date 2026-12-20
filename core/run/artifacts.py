from core.run.models import ArtifactRef


class ArtifactStore:
    def __init__(self, store):
        self.store = store

    def register(self, ref: ArtifactRef):
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO artifacts VALUES(?,?,?)",
                (ref.run_id, ref.artifact_id, ref.model_dump_json()),
            )

    def list_for(self, run_id):
        with self.store.lock:
            return [
                ArtifactRef.model_validate_json(row[0])
                for row in self.store.db.execute(
                    "SELECT body FROM artifacts WHERE run_id=? ORDER BY artifact_id", (run_id,)
                )
            ]
