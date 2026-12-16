from core.mission.models import ArtifactRef


class ArtifactStore:
    def __init__(self, store):
        self.store = store

    def register(self, ref: ArtifactRef):
        with self.store.transaction() as db:
            db.execute(
                "INSERT OR REPLACE INTO artifacts VALUES(?,?,?)",
                (ref.mission_id, ref.file_id, ref.model_dump_json()),
            )

    def list_for(self, mission_id):
        return [
            ArtifactRef.model_validate_json(row[0])
            for row in self.store.db.execute(
                "SELECT body FROM artifacts WHERE mission_id=?", (mission_id,)
            )
        ]
