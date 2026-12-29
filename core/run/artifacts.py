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


def _digest(path):
    import hashlib

    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


async def normalize_files(fields, payload, *, base, label, manager=None, activation=None):
    """Normalize only declared path fields, and journal outputs without modifying their shape."""
    import asyncio
    import mimetypes
    from uuid import uuid4

    from core.runtime.graph_context import GraphError
    from core.user_paths import is_onboard_mode, user_home

    home = user_home().resolve()
    paths = set()

    def walk(spec, value, key):
        if value is None:
            return None
        if spec.semantic:
            path = (base / value).resolve()
            if not path.is_relative_to(home) or not path.is_file():
                code = "OUTPUT_FILE_MISSING" if activation else "INPUT_CONTRACT_VIOLATION"
                raise GraphError(code, f"{key} 文件不存在或超出用户目录 {value}", field=key)
            paths.add(path)
            return str(path)
        if spec.items:
            for i, item in enumerate(value):
                value[i] = walk(spec.items, item, f"{key}[{i}]")
        for name, child in (spec.fields or {}).items():
            if name in value:
                value[name] = walk(child, value[name], f"{key}.{name}")
        return value

    for name, spec in fields.items():
        if name in payload:
            payload[name] = walk(spec, payload[name], f"{label}.{name}")
    if not activation:
        return
    for path in paths:
        digest = await asyncio.to_thread(_digest, path)
        metadata = {
            "path": str(path),
            "activation_id": activation.activation_id,
            "node_id": activation.node_id,
        }
        if not is_onboard_mode():
            from core.user_files import register

            metadata["file_id"] = register(path, kind="tool")["file_id"]
        manager.artifacts.register(
            ArtifactRef(
                run_id=activation.run.run_id,
                artifact_id=uuid4().hex,
                name=path.name,
                media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                sha256=digest,
                metadata=metadata,
            )
        )
