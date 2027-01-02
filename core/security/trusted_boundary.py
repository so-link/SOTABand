"""签审清单只从发布根目录加载，注册请求无权改变签审记录。"""

import hashlib
import json
import logging
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class TrustedBoundaryManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    resource_kind: Literal["agent", "tool"] | None = None
    resource_id: str = Field(min_length=1)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    allowed_imports: tuple[str, ...] = ()
    approved_permissions: tuple[str, ...] = ()

    @model_validator(mode="after")
    def check_permissions(self):
        if self.approved_permissions and not self.resource_kind:
            raise ValueError("permissions require a typed resource")
        for values in (self.allowed_imports, self.approved_permissions):
            if len(set(values)) != len(values) or any(not v or v.strip() != v for v in values):
                raise ValueError("invalid or duplicate approval")
        return self

    def verify(self, resource_id, code, *, resource_kind=None):
        if self.resource_kind is None:
            raise PermissionError(f"{self.resource_id} 缺少 resource_kind，请核对代码并重新签审")
        if self.resource_kind != resource_kind:
            raise PermissionError("approval kind mismatch")
        digest = hashlib.sha256(
            code if isinstance(code, bytes) else code.encode("utf8")
        ).hexdigest()
        if resource_id != self.resource_id or digest != self.sha256:
            logging.getLogger(__name__).error("签审拒绝 %s sha256=%s", resource_id, digest)
            raise PermissionError("trusted_boundary SHA-256 mismatch")
        logging.getLogger(__name__).info(
            "签审核验 %s sha256=%s imports=%s", resource_id, digest, self.allowed_imports
        )
        return frozenset(self.allowed_imports)


def read_policy(root, filename, default):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate policy key: {key}")
            result[key] = value
        return result

    path = Path(root) / filename
    if path.is_symlink() or path.parent.resolve() != Path(root).resolve():
        raise ValueError("invalid policy path")
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return default
    return json.loads(data, object_pairs_hook=unique)


def legacy_notice(index, rid):
    return (f"trusted_boundaries.json 第 {index} 条记录 resource_id={rid} 缺少 resource_kind，"
            "请核对 agent/tool 类型和 SHA-256 后重新签审")


def approval_warnings(manifests):
    for index, key in enumerate(manifests, 1):
        if isinstance(key, str):
            yield legacy_notice(index, key)


def load_manifests(root):
    """Untyped keys remain for legacy scans only. Never promote them to typed grants."""
    rows = read_policy(root, "trusted_boundaries.json", [])
    if not isinstance(rows, list):
        raise TypeError("expected an approval list")
    entries = {}
    for index, row in enumerate(rows, 1):
        if isinstance(row, dict) and not row.get("resource_kind"):
            message = legacy_notice(index, row.get("resource_id"))
            if row.get("approved_permissions") or row.get("resource_kind") == "":
                raise ValueError(message)
            logging.getLogger(__name__).warning(message)
        m = TrustedBoundaryManifest.model_validate(row)
        key = (m.resource_kind, m.resource_id) if m.resource_kind else m.resource_id
        if key in entries:
            raise ValueError("签审记录重复")
        entries[key] = m
    if any(isinstance(k, tuple) and k[1] in entries for k in entries):
        raise ValueError("ambiguous typed and legacy approval")
    return entries


def approved_imports(resource_id, code, trust_level, manifest, *, resource_kind):
    if trust_level == "standard":
        return frozenset()
    if trust_level != "trusted_boundary" or not manifest:
        raise PermissionError("missing trusted_boundary approval")
    return manifest.verify(resource_id, code, resource_kind=resource_kind)


def manifest_for_scan(root, resource_kind, resource_id):
    """Untyped records reach verify() only so it can reject them with migration guidance."""
    approvals = load_manifests(root)
    return approvals.get((resource_kind, resource_id)) or approvals.get(resource_id)


def scan_registered(code, resource_id, governance, *, resource_kind):
    """工作台注册、编辑和回滚也只信任运维预置的清单。"""
    from config.settings import settings
    from core.security.code_scan import scan_code

    trust = (governance or {}).get("trust_level", "standard")
    manifest = None
    if trust == "trusted_boundary":
        manifest = manifest_for_scan(settings.runtime.release_root, resource_kind, resource_id)
    return scan_code(code, resource_kind=resource_kind, resource_id=resource_id, trust_level=trust, manifest=manifest)
