import json
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from core.resource.contract import SpecLoader
from core.scheme.legacy import preserve_policy
from core.scheme.models import AnyScheme, GraphScheme, parse_scheme


class SchemeStore:
    def __init__(self, directory):
        self.directory = Path(directory)

    def entries(self, *, problems=None):
        for file in sorted(self.directory.glob("*")):
            if file.suffix not in {".json", ".yaml", ".yml"}:
                continue
            if file.is_symlink() or not file.resolve().is_relative_to(self.directory.resolve()):
                raise ValueError("方案文件越界")
            try:
                text = file.read_text(encoding="utf8")
                raw = (
                    json.loads(text)
                    if file.suffix == ".json"
                    else yaml.load(text, Loader=SpecLoader)
                )
                scheme = parse_scheme(raw)
            except (ValueError, yaml.YAMLError, OSError) as exc:
                if problems is None:
                    raise ValueError(f"方案 {file.name} 无效: {exc}") from exc
                msg = f"无法读取方案 {file.name} ({type(exc).__name__})"
                problems.append(msg)
                logging.getLogger(__name__).warning(msg)
                continue
            yield file, scheme

    def load(self, *, problems=None):
        return [scheme for _, scheme in self.entries(problems=problems)]

    def save(self, scheme: AnyScheme, fmt="json", *, existing=None, keep_legacy=False):
        if fmt not in ("json", "yaml", "yml"):
            raise ValueError(fmt)
        self.directory.mkdir(parents=True, exist_ok=True)
        path = existing or self.directory / f"{scheme.scheme_id}.{fmt}"
        if path.parent != self.directory or path.is_symlink():
            raise ValueError("方案文件越界")
        fmt = path.suffix[1:]
        report = getattr(scheme, "_migration", None)
        if report and report.errors and scheme.enabled:
            raise ValueError(" / ".join(report.errors))
        body = (
            preserve_policy(scheme)
            if report and (report.errors or keep_legacy)
            else scheme.model_dump()
        )
        text = (
            json.dumps(body, ensure_ascii=False, indent=2)
            if fmt == "json"
            else yaml.safe_dump(body, allow_unicode=True)
        )
        with NamedTemporaryFile(dir=self.directory, mode="w", encoding="utf8", delete=False) as tmp:
            tmp.write(text)
        Path(tmp.name).replace(path)
        return path


def resource_whitelist(schemes, services=(), *, agent_tools=None):
    agents = {s.agent_id for s in services}
    tools = {tool for s in services for tool in s.allowed_tools}
    for scheme in schemes:
        if not scheme.enabled:
            continue
        if isinstance(scheme, GraphScheme):
            for node in scheme.nodes:
                if node.kind == "agent":
                    agents.add(node.agent_id)
                    tools.update((agent_tools or {}).get(node.agent_id, ()))
                elif node.kind == "tool":
                    tools.add(node.tool_id)
            continue
        for binding in scheme.roles.values():
            agents.add(binding.agent_id)
            tools.update(binding.allowed_tools)
    return frozenset(agents), frozenset(tools)
