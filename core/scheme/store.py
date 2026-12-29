import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from core.resource.contract import SpecLoader
from core.scheme.models import AnyScheme, GraphScheme, parse_scheme


class SchemeStore:
    def __init__(self, directory):
        self.directory = Path(directory)

    def entries(self):
        for file in sorted(self.directory.glob("*")):
            if file.suffix in {".json", ".yaml", ".yml"}:
                if not file.resolve().is_relative_to(self.directory.resolve()):
                    raise ValueError("方案文件越界")
                text = file.read_text(encoding="utf8")
                yield (
                    file,
                    parse_scheme(
                        json.loads(text)
                        if file.suffix == ".json"
                        else yaml.load(text, Loader=SpecLoader)
                    ),
                )

    def load(self):
        return [scheme for _, scheme in self.entries()]

    def save(self, scheme: AnyScheme, fmt="json", *, existing=None):
        if fmt not in ("json", "yaml", "yml"):
            raise ValueError(fmt)
        self.directory.mkdir(parents=True, exist_ok=True)
        path = existing or self.directory / f"{scheme.scheme_id}.{fmt}"
        if path.parent != self.directory or path.is_symlink():
            raise ValueError("方案文件越界")
        fmt = path.suffix[1:]
        text = (
            scheme.model_dump_json(indent=2)
            if fmt == "json"
            else yaml.safe_dump(scheme.model_dump(), allow_unicode=True)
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
