"""Agent 迁移包（.sotaagent.zip）的导出与导入。

Agent 在磁盘上同样是「三元组」：
    resources*/agents/definitions/<id>.md      —— 规范文档（前端展示）
    resources*/agents/implementations/<id>/    —— 实现目录（agent.py + config.yaml + spec.md）
    resources*/agents/registry.json 里的条目    —— 注册元数据（role / tools / tags）

与工具的区别（导入后要额外体检的两件事）：
  1. **依赖的工具**：registry 条目的 `tools` 列出它要调用的工具，目标环境缺了就跑不起来；
  2. **依赖的 Python 包**：agent.py 里的第三方 import。

包结构：
    manifest.json
    registry_entry.json
    definitions/<id>.md
    implementations/<id>/**

安全策略与工具迁移一致：拒绝 zip slip、限制大小与成员数、落盘前过静态
安全审查；落盘根默认私有资源根，仅系统身份（act-as 令牌）导入 public
条目时落系统用户目录（与 AgentRegistry.register 同规则）。
"""

from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path, PureWindowsPath

from core.deps import extract_imports
from core.migration.tool_bundle import (
    MAX_BUNDLE_MB,
    MAX_FILE_MB,
    MAX_MEMBERS,
    MAX_TOTAL_MB,
    _bundle_entry,
    _bundle_specs,
    _collect_impl_files,
    _current_user,
    _export_source,
    _import_visibility,
    _now_iso,
    _parse_dependencies,
    _python_source,
    _sha256,
    _stamp,
    _validate_members,
    export_dir,
)
from core.resource import paths
from core.resource.registry.agent_registry import AgentRegistry
from core.resource.registry.tool_registry import ToolRegistry

BUNDLE_FORMAT = "sotaband-agent-bundle"
BUNDLE_VERSION = 1
BUNDLE_SUFFIX = ".sotaagent.zip"


# ── 定位 ──────────────────────────────────────────────────────

def _registry() -> AgentRegistry:
    return AgentRegistry()


def _find_entry(agent_id: str) -> tuple[dict | None, Path | None]:
    """按「私有覆盖内置」的优先级找注册条目，返回 (条目, 来源根)。"""
    reg = _registry()
    # resource_roots() 已是「私有 > 共享 > 内置」的优先序（2026-11-04 定），
    # 直接按序命中即可，不能再 reversed()——那会翻回内置优先，导出时混版。
    for root in paths.resource_roots():
        for e in reg.read_from(root):
            if isinstance(e, dict) and e.get("id") == agent_id:
                return e, root
    return None, None


def _find_spec(agent_id: str) -> Path | None:
    for d in _registry().get_spec_search_dirs():
        p = d / f"{agent_id}.md"
        if p.exists():
            return p
    return None


def _find_impl(agent_id: str) -> Path | None:
    for d in _registry().get_impl_search_dirs():
        p = d / agent_id
        if (p / "agent.py").exists():
            return p
    return None


def _agent_python() -> str:
    """Agent 运行时用的解释器（与平台一致：项目 venv 优先）。"""
    for rel in ("venv/bin/python", "venv/Scripts/python.exe"):
        p = paths.PROJECT_ROOT / rel
        if p.exists():
            return str(p)
    import sys
    return sys.executable


# export_dir 复用 tool_bundle 的实现（按用户隔离到 <USER_HOME>/<uid>/exports）


# ── 导出 ──────────────────────────────────────────────────────

def build_bundle_bytes(agent_id: str, include_assets: bool = True) -> tuple[bytes, str, dict]:
    """把 Agent 打成迁移包并直接返回内存字节（不落盘），供浏览器直接下载。

    Returns:
        (zip 字节, 建议文件名, export_agent 同构的摘要 dict)
    """
    return _build_bundle(agent_id, include_assets)


def _build_bundle(
    agent_id: str,
    include_assets: bool = True,
    out_path: Path | None = None,
) -> tuple[bytes, str, dict]:
    """构建迁移包字节；out_path 非空时同时写盘。返回 (字节, 文件名, 摘要)。"""
    import re
    agent_id = (agent_id or "").strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", agent_id):
        raise ValueError(f"非法的 Agent id: {agent_id!r}")

    _validate_members([agent_id])
    entry, origin = _find_entry(agent_id)
    if entry is None:
        raise ValueError(f"Agent 不存在: {agent_id}")

    entry, spec_file, impl_dir = _export_source(origin, "agent", agent_id)
    if spec_file is None and impl_dir is None:
        raise ValueError(f"Agent {agent_id} 的规范与实现目录都不存在，无法导出")

    spec_bytes = spec_file.read_bytes() if spec_file else b""

    payload: list[tuple[str, bytes]] = []
    skipped: list[dict] = []
    total = 0
    max_file = MAX_FILE_MB * 1024 * 1024
    code = ""
    for rel, p in _collect_impl_files(impl_dir, include_tests=True, include_assets=include_assets):
        size = p.stat().st_size
        if size > max_file:
            skipped.append({"path": rel, "size": size, "reason": f"超过单文件上限 {MAX_FILE_MB}MB"})
            continue
        data = p.read_bytes()
        if rel.lower().endswith(".py"):
            source = _python_source(data, rel)
            if rel == "agent.py":
                code = source
        payload.append((f"implementations/{agent_id}/{rel}", data))
        total += len(data)

    entry, spec_bytes = _bundle_specs(
        "agent", entry, spec_bytes, payload, prefix=f"implementations/{agent_id}/"
    )
    spec_md = spec_bytes.decode("utf-8-sig")
    if spec_bytes:
        payload.insert(0, (f"definitions/{agent_id}.md", spec_bytes))

    # Python 依赖：agent.py 的 import + 规范文档里的依赖表
    deps = sorted(set(extract_imports(code)) | set(_parse_dependencies(spec_md)))

    _validate_members(arc for arc, _ in payload)
    file_manifest = [
        {"path": arc, "size": len(data), "sha256": _sha256(data)}
        for arc, data in payload
    ]

    manifest = {
        "format": BUNDLE_FORMAT,
        "format_version": BUNDLE_VERSION,
        "exported_at": _now_iso(),
        "source": {
            "project": paths.PROJECT_ROOT.name,
            "origin": paths.source_of(origin) if origin is not None else "builtin",
        },
        "agent": {
            "id": agent_id,
            "name": entry.get("name", agent_id),
            "version": entry.get("version", "0.1.0"),
            "role": entry.get("role", "task"),
            "tags": entry.get("tags", []),
            "tools": entry.get("tools", []),
        },
        "dependencies": deps,
        "skipped": skipped,
        "files": file_manifest,
    }

    version = str(entry.get("version", "0.1.0")).replace("/", "_")
    file_name = f"agent-{agent_id}-{version}-{_stamp()}{BUNDLE_SUFFIX}"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("registry_entry.json", json.dumps(entry, ensure_ascii=False, indent=2))
        for arc, data in payload:
            info = zipfile.ZipInfo(arc, date_time=time.localtime()[:6])
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, data)

    raw = buf.getvalue()
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw)

    info = {
        "agent_id": agent_id,
        "name": entry.get("name", agent_id),
        "file_name": file_name,
        "size": len(raw),
        "sha256": _sha256(raw),
        "file_count": len(payload),
        "skipped": skipped,
        "dependencies": deps,
        "tools": entry.get("tools", []),
    }
    return raw, file_name, info


def export_agent(
    agent_id: str,
    out_dir: Path | str | None = None,
    include_assets: bool = True,
) -> dict:
    """把 Agent 打成迁移包，返回包信息。"""
    out = Path(out_dir) if out_dir else export_dir()
    raw, file_name, info = _build_bundle(agent_id, include_assets)
    out.mkdir(parents=True, exist_ok=True)
    bundle_path = out / file_name
    bundle_path.write_bytes(raw)
    info["bundle_path"] = str(bundle_path)
    return info


# ── 导入 ──────────────────────────────────────────────────────

def _safe_member(name: str, agent_id: str) -> str | None:
    if not name or name.endswith("/"):
        return None
    if "\\" in name or name.startswith("/") or ".." in name.split("/"):
        raise ValueError(f"包内存在非法路径: {name!r}")
    # Windows 盘符（如 E:/x.py）会重置 pathlib 的根目录，必须显式拒绝
    # （来源 main 的 _validate_member_rel 加固）。
    if PureWindowsPath(name).drive:
        raise ValueError(f"包内存在非法路径: {name!r}")
    if name in {"manifest.json", "registry_entry.json"}:
        return None
    prefix = f"implementations/{agent_id}/"
    if name.startswith(prefix):
        rel = name[len(prefix):]
        # 盘符可能出现在剥离前缀之后，必须在 rel 上再判一次
        if PureWindowsPath(rel).drive:
            raise ValueError(f"包内存在非法路径: {name!r}")
        _validate_members([rel])
        return rel
    if name == f"definitions/{agent_id}.md":
        return None
    raise ValueError(f"包内存在非预期路径: {name!r}")


def import_agent(
    bundle_path: Path | str | None = None,
    bundle_bytes: bytes | None = None,
    overwrite: bool = False,
) -> dict:
    """把 Agent 迁移包导入当前环境的私有 Agent 空间。"""
    import re

    if bundle_bytes is None:
        if bundle_path is None:
            raise ValueError("必须提供 bundle_path 或 bundle_bytes")
        p = Path(bundle_path)
        if not p.is_file():
            raise ValueError(f"迁移包不存在: {p}")
        if p.stat().st_size > MAX_BUNDLE_MB * 1024 * 1024:
            raise ValueError(f"迁移包超过 {MAX_BUNDLE_MB}MB 上限")
        bundle_bytes = p.read_bytes()
    elif len(bundle_bytes) > MAX_BUNDLE_MB * 1024 * 1024:
        raise ValueError(f"迁移包超过 {MAX_BUNDLE_MB}MB 上限")

    try:
        zf = zipfile.ZipFile(io.BytesIO(bundle_bytes))
    except zipfile.BadZipFile as e:
        raise ValueError(f"不是有效的 zip 迁移包: {e}") from e

    with zf:
        names = [member.orig_filename for member in zf.infolist()]
        if len(names) > MAX_MEMBERS:
            raise ValueError(f"包内文件数超过 {MAX_MEMBERS} 上限")

        _validate_members(names)
        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except KeyError as e:
            raise ValueError("包内缺少 manifest.json，不是 SOTABand Agent 迁移包") from e
        except Exception as e:
            raise ValueError(f"manifest.json 解析失败: {e}") from e

        if manifest.get("format") != BUNDLE_FORMAT:
            raise ValueError(f"不支持的包格式: {manifest.get('format')!r}")
        if int(manifest.get("format_version", 0)) > BUNDLE_VERSION:
            raise ValueError(
                f"包格式版本 {manifest.get('format_version')} 高于当前平台支持的 {BUNDLE_VERSION}"
            )

        agent_meta = manifest.get("agent") or {}
        agent_id = str(agent_meta.get("id") or "").strip()
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", agent_id):
            raise ValueError(f"包内 Agent id 非法: {agent_id!r}")

        _validate_members([agent_id])
        reg_entry = _bundle_entry(zf)

        # 落盘根按可见性路由（与 AgentRegistry.register 同规则）：
        # 仅超管可发布 public（落共享根、全员可用），其余一律私有根。
        visibility = _import_visibility(
            reg_entry.get("visibility") if isinstance(reg_entry, dict) else None)
        write_root = _registry().write_root(visibility)
        def_dir = write_root / "agents" / "definitions"
        impl_root = write_root / "agents" / "implementations"
        def_path = def_dir / f"{agent_id}.md"
        impl_dir = impl_root / agent_id

        existing_entry, existing_origin = _find_entry(agent_id)
        # 公共层同 id 允许导入：resource_roots() 私有优先，私有副本遮蔽公共
        # 版本，与工具迁移 / tool_routes /import 的 overrode_builtin 先例一致。
        overrode_builtin = (existing_origin is not None
                            and paths.source_of(existing_origin) == "system")

        existing = def_path.exists() or impl_dir.exists() or existing_entry is not None
        if existing and not overwrite:
            raise ValueError(
                f"Agent {agent_id} 已存在；如需覆盖请传 overwrite=true"
                f"（旧文件会备份为 .bak.<时间戳>）"
            )

        plan: list[tuple[str, bytes]] = []
        total = 0
        max_file = MAX_FILE_MB * 1024 * 1024
        spec_bytes = None
        for name in names:
            if name.endswith("/"):
                continue
            if name == f"definitions/{agent_id}.md":
                data = zf.read(name)
                if len(data) > max_file:
                    raise ValueError(f"{name} 超过单文件上限")
                spec_bytes = data
                total += len(data)
                continue
            rel = _safe_member(name, agent_id)
            if rel is None:
                continue
            data = zf.read(name)
            if len(data) > max_file:
                raise ValueError(f"{name} 超过单文件上限 {MAX_FILE_MB}MB")
            total += len(data)
            if total > MAX_TOTAL_MB * 1024 * 1024:
                raise ValueError(f"解压后总量超过 {MAX_TOTAL_MB}MB 上限")
            plan.append((rel, data))

        reg_entry, spec_bytes = _bundle_specs(
            "agent", reg_entry, spec_bytes, plan, manifest_role=agent_meta.get("role")
        )

        # 落盘前静态安全审查：与 /api/tool/import 同一闸门，被阻断的代码不落盘。
        from core.security.code_scan import check_undeclared_imports, scan_code
        from core.security.review import gate as _review_gate

        _req_text = "\n".join(str(d) for d in (manifest.get("dependencies") or []))
        import_warnings: list[str] = []
        for rel, data in plan:
            if not rel.lower().endswith(".py"):
                continue
            _code = _python_source(data, rel)
            _scan = scan_code(_code)
            if not _scan.ok:
                raise ValueError(
                    f"迁移包 {rel} 静态安全审查未通过：\n" + "\n".join(_scan.errors)
                )
            _blocks, _ = _review_gate(_code, agent_id)
            if _blocks:
                raise ValueError(
                    f"迁移包 {rel} 代码安全审查未通过：\n"
                    + "\n".join(f"- {v.message}（第 {v.line} 行）" for v in _blocks)
                )
            for _mod in check_undeclared_imports(_code, _req_text or None):
                import_warnings.append(f"{rel}: import {_mod} 未在依赖清单声明")

        def_dir.mkdir(parents=True, exist_ok=True)
        impl_root.mkdir(parents=True, exist_ok=True)
        stamp = _stamp()
        backups: list[str] = []
        if impl_dir.exists():
            bak = impl_root / f"{agent_id}.bak.{stamp}"
            impl_dir.rename(bak)
            backups.append(str(bak))
        if def_path.exists():
            bak = def_dir / f"{agent_id}.md.bak.{stamp}"
            def_path.rename(bak)
            backups.append(str(bak))

        written: list[str] = []
        impl_dir.mkdir(parents=True, exist_ok=True)
        for rel, data in plan:
            target = impl_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written.append(f"implementations/{agent_id}/{rel}")
        if spec_bytes is not None:
            def_path.write_bytes(spec_bytes)
            written.insert(0, f"definitions/{agent_id}.md")

    entry: dict = dict(reg_entry) if isinstance(reg_entry, dict) else {}
    entry.update({
        "id": agent_id,
        "name": entry.get("name") or agent_meta.get("name") or agent_id,
        "version": entry.get("version") or agent_meta.get("version") or "0.1.0",
        "role": entry.get("role") or agent_meta.get("role") or "task",
        "status": "active",
        "spec_path": f"definitions/{agent_id}.md",
        "impl_path": f"implementations/{agent_id}/",
        "tools": entry.get("tools", agent_meta.get("tools", [])),
        "tags": entry.get("tags", agent_meta.get("tags", [])),
        "health": entry.get("health", "healthy"),
        "owner": _current_user(),
        "visibility": visibility,
        "imported_at": _now_iso(),
    })
    entry.setdefault("created_at", _now_iso())

    # 读-改-写走 AgentRegistry 的写锁 + 分层原子写：裸 write_text 会与
    # register/unregister 的并发读-改-写互相覆盖丢条目
    from core.resource.registry.agent_registry import _WRITE_LOCK
    reg = _registry()
    with _WRITE_LOCK:
        data = [e for e in reg._read_scope(visibility) if e.get("id") != agent_id]
        data.append(entry)
        reg._write_scope(data, visibility)

    # 依赖工具体检：目标环境缺了它就跑不起来
    required_tools = [t for t in (entry.get("tools") or []) if isinstance(t, str)]
    have_ids = _installed_tool_ids()
    missing_tools = [t for t in required_tools if t not in have_ids]

    deps = manifest.get("dependencies") or []
    return {
        "agent_id": agent_id,
        "name": entry["name"],
        "version": entry["version"],
        "role": entry["role"],
        "tags": entry.get("tags", []),
        "files": written,
        "file_count": len(written),
        "overwritten": existing,
        "overrode_builtin": overrode_builtin,
        "import_warnings": import_warnings,
        "backups": backups,
        "dependencies": deps,
        "required_tools": required_tools,
        "missing_tools": missing_tools,
        "def_path": str(def_path),
        "impl_dir": str(impl_dir),
        "note": (
            f"已导入到私有 Agent 空间；依赖的工具未安装: {', '.join(missing_tools)}"
            if missing_tools else "已导入到私有 Agent 空间，所需工具齐备"
        ),
    }


# ── 依赖体检 ──────────────────────────────────────────────────

def _installed_tool_ids():
    return {e.get("id") for e in ToolRegistry()._read() if e.get("status", "active") == "active"}


def inspect_agent_dependencies(agent_id: str) -> dict:
    """体检 Agent 的第三方依赖（agent.py 的 import + 规范里的依赖表）。"""
    from core.deps import check_dependencies

    impl = _find_impl(agent_id)
    spec = _find_spec(agent_id)
    code = ""
    if impl and (impl / "agent.py").exists():
        code = (impl / "agent.py").read_text(encoding="utf-8-sig", errors="replace")
    declared = []
    if spec:
        declared = _parse_dependencies(spec.read_text(encoding="utf-8", errors="replace"))

    py = _agent_python()
    label = "project_venv" if "/venv/" in py.replace("\\", "/") else "system"
    info = check_dependencies(code, py, label, agent_id)
    # 规范里声明、代码里动态 import 的包也纳入检查
    extra = [d for d in declared if d not in info.get("deps", [])]
    if extra:
        from core.deps import import_name_for, pip_name_for, probe_import
        for dep in extra:
            mod = import_name_for(dep)
            if mod and not probe_import(py, mod):
                info.setdefault("missing", []).append(dep)
                info.setdefault("install", []).append(pip_name_for(dep))
                info.setdefault("pairs", []).append(
                    {"import": dep, "pip": pip_name_for(dep)}
                )
        info["deps"] = sorted(set(info.get("deps", []) + extra))
    entry, _ = _find_entry(agent_id)
    if entry is not None:
        required = [t for t in entry.get("tools") or [] if isinstance(t, str)]
        installed = _installed_tool_ids()
        info.update(required_tools=required, missing_tools=[t for t in required if t not in installed])
    return info


# ── 包列表 ────────────────────────────────────────────────────

def list_agent_bundles(directory: Path | str | None = None) -> list[dict]:
    d = Path(directory) if directory else export_dir()
    if not d.is_dir():
        return []
    out: list[dict] = []
    for p in sorted(d.glob(f"*{BUNDLE_SUFFIX}"), key=lambda x: x.stat().st_mtime, reverse=True):
        item = {
            "file_name": p.name,
            "bundle_path": str(p),
            "size": p.stat().st_size,
            "modified": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(p.stat().st_mtime)),
        }
        try:
            with zipfile.ZipFile(p) as zf:
                m = json.loads(zf.read("manifest.json").decode("utf-8"))
                a = m.get("agent") or {}
                item.update({
                    "agent_id": a.get("id"),
                    "name": a.get("name"),
                    "version": a.get("version"),
                    "role": a.get("role"),
                    "tools": a.get("tools") or [],
                    "dependencies": m.get("dependencies") or [],
                })
        except Exception:
            item["error"] = "manifest 读取失败"
        out.append(item)
    return out


def resolve_agent_bundle(name: str) -> Path:
    if not name or "/" in name or "\\" in name or ".." in name:
        raise ValueError(f"非法的包名: {name!r}")
    p = export_dir() / name
    if not p.is_file():
        raise ValueError(f"迁移包不存在: {name}")
    return p


__all__ = [
    "BUNDLE_FORMAT",
    "BUNDLE_VERSION",
    "BUNDLE_SUFFIX",
    "export_dir",
    "export_agent",
    "import_agent",
    "list_agent_bundles",
    "resolve_agent_bundle",
]
