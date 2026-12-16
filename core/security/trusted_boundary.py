"""签审清单只从发布根目录加载，注册请求无权改变签审记录。"""

import hashlib
import logging
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class TrustedBoundaryManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    resource_id: str
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    allowed_imports: tuple[str, ...] = ()

    def verify(self, resource_id, code):
        digest = hashlib.sha256(code.encode("utf8")).hexdigest()
        if resource_id != self.resource_id or digest != self.sha256:
            logging.getLogger(__name__).error("签审拒绝 %s sha256=%s", resource_id, digest)
            raise PermissionError("trusted_boundary SHA-256 mismatch")
        logging.getLogger(__name__).info(
            "签审核验 %s sha256=%s imports=%s", resource_id, digest, self.allowed_imports
        )
        return frozenset(self.allowed_imports)


def load_manifests(root):
    import json

    path = Path(root) / "trusted_boundaries.json"
    entries = {}
    if path.exists():
        if not path.resolve().is_relative_to(Path(root).resolve()):
            raise PermissionError("签审路径越界")
        for row in json.loads(path.read_bytes()):
            m = TrustedBoundaryManifest.model_validate(row)
            if m.resource_id in entries:
                raise ValueError("签审记录重复")
            entries[m.resource_id] = m
    return entries


def approved_imports(resource_id, code, trust_level, manifest):
    if trust_level == "standard":
        return frozenset()
    if trust_level != "trusted_boundary" or not manifest:
        raise PermissionError("missing trusted_boundary approval")
    return manifest.verify(resource_id, code)


def scan_registered(code, resource_id, governance):
    """工作台注册、编辑和回滚也只信任运维预置的清单。"""
    from config.settings import settings
    from core.security.code_scan import scan_code

    trust = (governance or {}).get("trust_level", "standard")
    manifest = None
    if trust == "trusted_boundary":
        manifest = load_manifests(settings.runtime.release_root).get(resource_id)
    return scan_code(code, resource_id=resource_id, trust_level=trust, manifest=manifest)
