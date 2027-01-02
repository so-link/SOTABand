"""出厂种子目录 → 运行期资源的按需材料化（懒播种）

运行期资源根只有 ``[私有根, 系统根]``，``resources/`` 只是随仓库分发的出厂种子包。
最小运行态下不再启动即全量播种，而是：

- 工具仓库/列表把出厂种子条目作为只读虚拟条目（``source="seed"``）合并展示；
- 用户真正要使用某个工具（添加到工具空间 / 查看详情 / 检查或安装依赖 / 执行）时，
  才把该工具的单条 registry 条目、definition、implementation 复制进系统根
  （``<USER_HOME_ROOT>/100/tools/``），之后走既有运行期读取与依赖安装链路。

本模块同时承载原 ``scripts/seed_system_resources.py`` 的复制/条目判定帮助函数，
供全量播种脚本与按需材料化共用（单一实现）。
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path

from core.resource import paths
from core.resource.governance import ToolGovernanceMeta, visible_entries
from core.resource.json_store import write_json_atomic
from core.user_paths import SYSTEM_UID, is_onboard_mode

logger = logging.getLogger(__name__)

# 出厂种子包根（测试可 monkeypatch 本常量）
SEED_ROOT = paths.BUILTIN_ROOT

_MATERIALIZE_LOCK = threading.Lock()


def load_registry(path: Path) -> list[dict]:
    """读取 registry.json，返回其中的 dict 条目（文件缺失/损坏返回 []）。"""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def copy_into(src: Path, dst: Path, *, dry: bool = False, log=None) -> bool:
    """目录/文件复制到 dst；dst 已存在则逐子项补缺（不覆盖）。返回是否动过。

    .venv 不复制：它是可再生的构建产物（git 种子本就不含，平台经
    create_tool_venv/check_tool_env 从 uv 缓存硬链接重建）；copytree
    会打断硬链接变成真实 25G 占用。
    """
    if not src.exists() or src.name in (".venv", "__pycache__"):
        return False
    if not dst.exists():
        if not dry:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst,
                                ignore=shutil.ignore_patterns(".venv", "__pycache__"))
            else:
                shutil.copy2(src, dst)
        if log:
            log(f"复制 {src} → {dst}")
        return True
    touched = False
    if src.is_dir():
        for child in sorted(src.iterdir()):
            if child.name in (".venv", "__pycache__"):
                continue
            touched |= copy_into(child, dst / child.name, dry=dry, log=log)
    return touched


def entry_alive(entry: dict, space: str) -> tuple[bool, str]:
    """条目可否导入：绝对 data_path/model_path 指向他机（本机不存在）则跳过。"""
    if not entry.get("id"):
        return False, "空 id"
    if entry.get("status") == "deleted":
        return False, "已删除"
    for key in ("data_path", "model_path"):
        p = entry.get(key)
        if isinstance(p, str) and p.startswith("/") and not Path(p).exists():
            return False, f"{key} 指向他机死路径 {p[:50]}"
    if space == "data" and not str(entry.get("data_path") or "").strip():
        return False, "data_path 为空"
    return True, ""


def entry_files(entry: dict, space: str, seed_root: Path | None = None) -> list[Path]:
    """条目引用的种子侧物理路径（spec / impl / 数据集目录）。"""
    root = seed_root or SEED_ROOT
    out: list[Path] = []
    sp = entry.get("spec_path")
    if isinstance(sp, str) and sp:
        out.append(root / space / sp)
    ip = entry.get("impl_path")
    if isinstance(ip, str) and ip:
        out.append(root / space / ip)
    dp = entry.get("data_path")
    if space == "data" and isinstance(dp, str) and dp:
        # 绝对路径不是种子侧相对路径：POSIX 的 /x 与 Windows 的 C:\x 都要排除。
        # 只判 "/" 会漏掉盘符——而 pathlib 在 Windows 上遇到绝对右侧会**丢弃**
        # 左侧前缀，于是 SEED_ROOT/"data"/C:\... 变回目标目录自身，后续
        # relative_to(seed_dir) 直接抛 ValueError（补建的数据集条目正是这种）。
        is_abs = dp.startswith(("/", "\\")) or (len(dp) > 1 and dp[1] == ":")
        if not is_abs:
            out.append(root / space / dp)
    return out


def _seed_hidden_file() -> Path:
    return paths.system_space_dir("tools") / "seed_hidden.json"


def hidden_seed_ids() -> set[str]:
    """被系统身份显式删除/隐藏的出厂工具 id（避免删除后从出厂目录复活）。"""
    p = _seed_hidden_file()
    if not p.is_file():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(x) for x in data if isinstance(x, str)} if isinstance(data, list) else set()


def hide_seed_tool(tool_id: str) -> None:
    """把出厂工具 id 写入隐藏清单（仅影响出厂目录合并展示，不动 git 种子包）。"""
    if not tool_id:
        return
    p = _seed_hidden_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        ids = hidden_seed_ids() | {tool_id}
        write_json_atomic(p, sorted(ids))
    except OSError:
        logger.debug("hide_seed_tool 写入失败", exc_info=True)


def _all_seed_tool_entries() -> list[dict]:
    raw = load_registry(SEED_ROOT / "tools" / "registry.json")
    items: list[dict] = []
    for e in raw:
        ok, _ = entry_alive(e, "tools")
        if not ok or not str(e.get("id") or "").strip():
            continue
        item = {k: v for k, v in e.items() if k not in ("source", "materialized")}
        item["id"] = str(e["id"]).strip()
        item["owner"] = SYSTEM_UID
        item["visibility"] = "public"
        item["source"] = "seed"
        item["materialized"] = False
        items.append(item)
    try:
        items = visible_entries(items, ToolGovernanceMeta)
    except Exception:  # 治理过滤失败不阻断目录展示
        logger.debug("list_seed_tool_entries 治理过滤失败", exc_info=True)
    return items


def list_seed_tool_entries(*, include_hidden: bool = False) -> list[dict]:
    """出厂工具目录（只读）：未材料化的工具虚拟条目，source="seed"。"""
    items = _all_seed_tool_entries()
    if include_hidden or is_onboard_mode():
        return items
    hidden = hidden_seed_ids()
    if not hidden:
        return items
    return [e for e in items if e["id"] not in hidden]


def is_seed_tool_id(tool_id: str) -> bool:
    """该 id 是否存在于出厂种子 registry（忽略隐藏标记）。"""
    return any(e["id"] == tool_id for e in _all_seed_tool_entries())


def find_seed_entry(tool_id: str, *, include_hidden: bool = False) -> dict | None:
    for e in list_seed_tool_entries(include_hidden=include_hidden):
        if e["id"] == tool_id:
            return e
    return None


def seed_def_file(tool_id: str, suffix: str = ".md") -> Path | None:
    """定位出厂种子的定义文件（只读；不参与写路径解析）。"""
    if is_onboard_mode() or not paths.is_valid_resource_id(tool_id):
        return None
    if not is_seed_tool_id(tool_id):
        return None
    p = SEED_ROOT / "tools" / "definitions" / f"{tool_id}{suffix}"
    return p if p.exists() else None


def seed_impl_dir(tool_id: str) -> Path | None:
    """定位出厂种子的实现目录（只读；不参与写路径解析）。"""
    if is_onboard_mode() or not paths.is_valid_resource_id(tool_id):
        return None
    d = SEED_ROOT / "tools" / "implementations" / tool_id
    if (d / "tool.py").exists():
        return d
    return None


def seed_def_text(tool_id: str, suffix: str = ".md") -> tuple[str, bool]:
    p = seed_def_file(tool_id, suffix)
    if p is None:
        return "", False
    try:
        return p.read_text(encoding="utf-8"), True
    except OSError:
        return "", False


def seed_code_text(tool_id: str) -> str:
    d = seed_impl_dir(tool_id)
    if d is None:
        return ""
    try:
        return (d / "tool.py").read_text(encoding="utf-8")
    except OSError:
        return ""


def merge_seed_tool_entries(runtime_entries: list[dict]) -> list[dict]:
    """运行期工具条目 + 未材料化的出厂工具虚拟条目（同 id 以运行期为准）。"""
    if is_onboard_mode():
        return list(runtime_entries)
    have = {str(e.get("id") or "") for e in runtime_entries}
    merged = list(runtime_entries)
    for e in list_seed_tool_entries():
        if e["id"] not in have:
            merged.append(e)
    return merged


def _runtime_impl_dir(tool_id: str) -> Path | None:
    for root in paths.resource_roots():
        d = root / "tools" / "implementations" / tool_id
        if (d / "tool.py").exists():
            return d
    return None


@contextmanager
def _materialize_lock(system_tools: Path):
    """跨线程 + 跨进程串行化材料化写入。"""
    file_lock = None
    try:
        from filelock import FileLock

        file_lock = FileLock(str(system_tools / ".materialize.lock"), timeout=60)
    except Exception:  # filelock 缺失时退化为进程内锁
        logger.debug("filelock 不可用，材料化仅使用线程锁", exc_info=True)
    with _MATERIALIZE_LOCK:
        if file_lock is None:
            yield
        else:
            with file_lock:
                yield


def ensure_materialized(tool_id: str) -> Path | None:
    """确保工具已在运行期根就位；仅在种子目录存在且尚未材料化时复制单条。

    返回工具实现目录；工具不存在（既不在运行期根也不在种子目录）返回 None。
    幂等：已有实现目录（私有覆盖或系统副本）直接返回，不覆盖。
    """
    if not tool_id or not paths.is_valid_resource_id(tool_id):
        return None
    if is_onboard_mode():
        return None
    found = _runtime_impl_dir(tool_id)
    if found is not None:
        return found
    entry = find_seed_entry(tool_id)
    if entry is None:
        return None

    system_tools = paths.system_space_dir("tools")
    system_tools.mkdir(parents=True, exist_ok=True)
    with _materialize_lock(system_tools):
        found = _runtime_impl_dir(tool_id)
        if found is not None:
            return found
        # 单条复制定义与实现（不覆盖已有文件）
        seed_dir = SEED_ROOT / "tools"
        for src in entry_files(entry, "tools", SEED_ROOT):
            if not src.exists():
                continue
            try:
                rel = src.relative_to(seed_dir)
            except ValueError:
                continue
            copy_into(src, system_tools / rel)
        # registry 同 id 不重复写入（运行期已有条目以运行期为准）
        rf = system_tools / "registry.json"
        entries = load_registry(rf)
        if not any(str(e.get("id") or "") == tool_id for e in entries):
            record = {k: v for k, v in entry.items()
                      if k not in ("source", "materialized")}
            record["owner"] = SYSTEM_UID
            record["visibility"] = "public"
            entries.append(record)
            write_json_atomic(rf, entries)
        result = _runtime_impl_dir(tool_id)
        if result is not None:
            logger.info("按需材料化出厂工具 %s → %s", tool_id, result.parent)
        return result
