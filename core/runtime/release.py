"""Git 工作目录加载器。只读取启用方案引用的实现，执行前再次验证内容哈希。"""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from core.resource.governance import AgentGovernanceMeta, ToolGovernanceMeta, normalize
from core.scheme.store import SchemeStore, resource_whitelist
from core.scheme.validator import SchemeValidator
from core.security.code_scan import scan_code
from core.security.review import block_violations, review_code
from core.security.trusted_boundary import load_manifests


@dataclass(frozen=True)
class Release:
    release_id: str
    root: Path
    schemes: tuple
    agents: MappingProxyType
    tools: MappingProxyType
    hashes: MappingProxyType
    manifests: MappingProxyType
    capabilities: frozenset
    device_model: str

    @property
    def allowed_agent_ids(self):
        return frozenset(self.agents)

    @property
    def allowed_tool_ids(self):
        return frozenset(self.tools)

    @property
    def scope(self):
        return {"agents": sorted(self.agents), "tools": sorted(self.tools)}

    def code_path(self, kind, rid):
        path = (self.root / f"{kind}s" / "implementations" / rid / f"{kind}.py").resolve()
        if not path.is_relative_to(self.root) or (kind, rid) not in self.hashes:
            raise PermissionError("resource outside release")
        return path

    def read_code(self, kind, rid):
        data = self.code_path(kind, rid).read_bytes()
        if hashlib.sha256(data).hexdigest() != self.hashes[kind, rid]:
            raise PermissionError(f"SHA-256 mismatch {rid}")
        return data.decode("utf8")


class ReleaseLoader(Protocol):
    def load(self) -> Release: ...


class LocalWorkspaceReleaseLoader:
    def __init__(self, root, scheme_dir=None):
        self.root = Path(root).resolve()
        self.store = SchemeStore(scheme_dir or self.root / "schemes")

    def load(self):
        schemes = tuple(s for s in self.store.load() if s.enabled)
        agents, tools = resource_whitelist(schemes)
        manifests = load_manifests(self.root)
        device = self.root / "device.json"
        if not device.resolve().is_relative_to(self.root):
            raise ValueError("device outside release")
        info = json.loads(device.read_bytes()) if device.is_file() else {}
        capabilities = frozenset(info.get("capabilities", []))
        hashes = {}
        content = {"schemes": [s.model_dump() for s in schemes], "device": info}

        def read(kind, allowed, model):
            directory = self.root / f"{kind}s"
            result = {}
            if not allowed:
                return result
            registry = directory / "registry.json"
            if not registry.resolve().is_relative_to(self.root) or not registry.is_file():
                raise ValueError(f"缺失或越界 {kind} registry")
            rows = json.loads(registry.read_bytes())
            for row in rows:
                rid = row.get("id")
                if rid not in allowed or row.get("status", "active") != "active":
                    continue
                if (
                    rid in result
                    or not re.fullmatch(r"[A-Za-z0-9_-]+", rid)
                    or rid in {"interactive-agent", "interactive_agent"}
                ):
                    raise ValueError(f"invalid or duplicate resource {rid}")
                folder = directory / "implementations" / rid
                path = folder / f"{kind}.py"
                if not path.resolve().is_relative_to(self.root) or not path.is_file():
                    raise ValueError(f"缺失或越界 {rid}")
                spec = folder / "spec.md"
                if not spec.exists():
                    spec = directory / "definitions" / f"{rid}.md"
                if spec.exists():
                    if not spec.resolve().is_relative_to(self.root):
                        raise ValueError("spec outside release")
                    row["raw_md"] = spec.read_text(encoding="utf8")
                meta = model.model_validate(normalize(row, model)["governance"])
                data = path.read_bytes()
                code = data.decode("utf8")
                manifest = manifests.get(rid)
                scan = scan_code(
                    code, resource_id=rid, trust_level=meta.trust_level, manifest=manifest
                )
                violations = block_violations(review_code(code, strip_template=False))
                if not scan.ok or violations:
                    raise PermissionError(f"{rid}: {scan.errors} {violations}")
                hashes[kind, rid] = hashlib.sha256(data).hexdigest()
                content[f"{kind}:{rid}"] = [
                    row,
                    meta.model_dump(),
                    hashes[kind, rid],
                    manifest.model_dump() if manifest else None,
                ]
                result[rid] = meta
            return result

        agent_meta = read("agent", agents, AgentGovernanceMeta)
        tool_meta = read("tool", tools, ToolGovernanceMeta)
        SchemeValidator(agent_meta, tool_meta, capabilities).validate(schemes)
        release_id = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        return Release(
            release_id,
            self.root,
            schemes,
            MappingProxyType(agent_meta),
            MappingProxyType(tool_meta),
            MappingProxyType(hashes),
            MappingProxyType({k: v for k, v in manifests.items() if k in agents | tools}),
            capabilities,
            info.get("model", ""),
        )
