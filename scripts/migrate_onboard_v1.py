"""Inspect one release or user root. Only --apply writes safe conversions."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp

import yaml

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.resource.governance import (
    AgentGovernanceMeta,
    ToolGovernanceMeta,
    _render_spec,
    frontmatter,
)
from core.resource.legacy_governance import convert_fields, stored_entry
from core.runtime.deployment import load_deployment
from core.scheme.store import SchemeStore
from core.scheme.validator import SchemeValidator
from core.security.trusted_boundary import approval_warnings, load_manifests, read_policy


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def check_path(root, path):
    if path.is_symlink() or path.resolve() != path or not path.is_relative_to(root):
        raise ValueError(f"路径越界或符号链接 {path}")


def replace(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    temp = Path(tmp.name)
    try:
        if path.exists():
            temp.chmod(path.stat().st_mode & 0o777)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


class Migration:
    def __init__(self, root):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir() or root.is_symlink():
            raise ValueError("请指定真实目录")
        self.before = {}
        self.changes = {}
        self.warnings = []

    def snapshot(self, path):
        check_path(self.root, path)
        self.before[path] = path.read_bytes() if path.exists() else None
        return self.before[path]

    def resources(self, kind, model):
        result = {}
        base = self.root / f"{kind}s"
        registry = base / "registry.json"
        if self.snapshot(registry) is None:
            return result
        rows = read_policy(base, registry.name, [])
        if not isinstance(rows, list):
            raise ValueError(f"{registry} 必须是数组")  # noqa: TRY004 - configuration error
        dirty = False
        for row in rows:
            rid = row.get("id") if isinstance(row, dict) else None
            if not isinstance(rid, str) or not re.fullmatch(r"[\w-]+", rid) or rid in result:
                raise ValueError(f"无效或重复的资源 ID {rid}")
            docs = {}
            for path in (
                base / "definitions" / f"{rid}.md",
                base / "implementations" / rid / "spec.md",
            ):
                raw = self.snapshot(path)
                if raw is not None:
                    docs[path] = raw.decode("utf8")
            try:
                normalized = stored_entry(row, model, docs.values())
            except ValueError as exc:
                raise ValueError(f"{kind}/{rid}: {exc}") from exc
            meta = model.model_validate(normalized["governance"])
            result[rid] = meta
            if (
                "governance" in row
                and convert_fields(row["governance"], model) != row["governance"]
            ):
                row["governance"] = meta.model_dump()
                dirty = True
            for path, md in [(None, row.get("raw_md") or ""), *docs.items()]:
                old = frontmatter(md).get("governance")
                if old is None or convert_fields(old, model) == old:
                    continue
                text = _render_spec(md, meta)
                if path is None:
                    row["raw_md"] = text
                    dirty = True
                else:
                    self.changes[path] = text.encode()
        if dirty:
            self.changes[registry] = encoded(rows)
        return result

    def plan(self):
        path = self.root / "deployment.json"
        self.snapshot(path)
        raw = read_policy(self.root, path.name, {})
        if isinstance(raw, dict) and "capabilities" not in raw:
            self.snapshot(self.root / "device.json")
        deployment = load_deployment(self.root)
        if "capabilities" not in raw and "capabilities" in deployment.model_fields_set:
            self.changes[path] = encoded({**raw, "capabilities": deployment.capabilities})
        self.snapshot(self.root / "trusted_boundaries.json")
        self.warnings.extend(approval_warnings(load_manifests(self.root)))
        agents = self.resources("agent", AgentGovernanceMeta)
        tools = self.resources("tool", ToolGovernanceMeta)
        guard = SchemeValidator(agents, tools, deployment.capabilities, deployment.services)
        directory = self.root / "schemes"
        check_path(self.root, directory)
        for path in directory.glob("*"):
            if path.suffix in (".json", ".yml", ".yaml"):
                self.snapshot(path)
        for path, scheme in SchemeStore(directory).entries():
            report = getattr(scheme, "_migration", None)
            if not report:
                continue
            if report.errors:
                raise ValueError(f"{path.name}: {' / '.join(report.errors)}")
            scheme = guard.resolve_legacy(scheme)
            if guard.uses_role_alias(scheme) or set(scheme.infra_deps) - guard.services:
                raise ValueError(f"{path.name}: 请核对工具、allowed_callers 和 infra_deps")
            data = scheme.model_dump()
            self.changes[path] = (
                encoded(data)
                if path.suffix == ".json"
                else yaml.safe_dump(data, allow_unicode=True).encode()
            )

    def apply(self):
        if not self.changes:
            return
        for path, before in self.before.items():
            check_path(self.root, path)
            if (path.read_bytes() if path.exists() else None) != before:
                raise ValueError(f"文件已变化 {path}")
        backup = Path(mkdtemp(dir=self.root, prefix=".v1-backup-"))
        print(f"备份 {backup}")
        for path in self.changes:
            if self.before[path] is not None:
                target = backup / path.relative_to(self.root)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(self.before[path])
        written = []
        try:
            for path, data in self.changes.items():
                replace(path, data)
                written.append(path)
        except BaseException:
            for path in reversed(written):
                if self.before[path] is None:
                    path.unlink(missing_ok=True)
                else:
                    replace(path, self.before[path])
            raise


def approval_draft(root):
    """Report possible matches. Output deliberately cannot be loaded as a policy."""
    entries = load_manifests(root)
    draft = []
    for index, (key, manifest) in enumerate(entries.items(), 1):
        if not isinstance(key, str):
            continue
        candidates = {}
        if re.fullmatch(r"[\w-]+", key):
            for kind in ("agent", "tool"):
                path = root / f"{kind}s" / "implementations" / key / f"{kind}.py"
                check_path(root, path)
                if path.is_file():
                    candidates[kind] = hashlib.sha256(path.read_bytes()).hexdigest()
        draft.append(
            {
                "record": index,
                "resource_id": key,
                "previous_sha256": manifest.sha256,
                "current_sha256": candidates,
                "previous_imports": manifest.allowed_imports,
            }
        )
    return {"requires_manual_approval": draft}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--apply", action="store_true")
    modes.add_argument("--approval-draft", action="store_true")
    args = parser.parse_args(argv)
    try:
        migration = Migration(args.root)
        if args.approval_draft:
            print(json.dumps(approval_draft(migration.root), ensure_ascii=False, indent=2))
            return 0
        migration.plan()
        for warning in migration.warnings:
            print(warning, file=sys.stderr)
        print("apply" if args.apply else "dry-run", len(migration.changes))
        for path in migration.changes:
            print(path.relative_to(migration.root))
        if args.apply:
            migration.apply()
    except (ValueError, OSError, TypeError, yaml.YAMLError) as exc:
        print(f"迁移中止: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
