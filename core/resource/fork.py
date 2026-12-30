"""显式 fork：把公共资源复制为当前用户的私有副本（覆盖层语义）

公共资源（系统用户目录 SB-USER/100/）默认只读使用（写权限在路由层闸门，
仅 act-as 系统身份）；要改就先「复制为我的副本」——把定义文件与实现目录
整份复制到用户目录（扁平布局），之后编辑都落在私有副本上。读取已是私有
优先（paths.resource_roots()），副本自动生效；「丢弃副本」删除私有文件与
私有 registry 条目即恢复公共原样。

forked_from 记录 fork 时上游内容的哈希：之后公共层被系统身份升级，比对
哈希即可提示「上游有更新」，由用户决定是否丢弃副本重新复制。上游优先取
公共层（运行期权威），公共层没有时回退出厂种子包（未导入的极端场景）。
"""
from __future__ import annotations

import difflib
import hashlib
import shutil
from pathlib import Path

from core.resource import paths
from core.resource.governance import AgentGovernanceMeta, ToolGovernanceMeta, normalize, spec_text
from core.user_paths import SYSTEM_UID, current_uid

# 复制/哈希时排除的目录：虚拟环境、缓存与**运行时元数据**不属于资源内容。
# versions/ 是 V4 的本地历史，fork-base/ 是 V5 的 fork 基准快照——两者都
# 不能参与 content_hash（否则管理员每保存一次哈希就变），也不能被 fork_copy
# 复制进用户副本（否则用户的“独立线”一开始就混入上游历史）。
_EXCLUDE_DIRS = {".venv", "__pycache__", ".pytest_cache", "versions", "fork-base"}

# fork 基准快照的目录名（私有根下）：fork-base/<space>/<id>/<相对路径>
BASE_DIRNAME = "fork-base"

# 参与文本 diff 的后缀；二进制只报状态不报内容
_TEXT_SUFFIX = {".py", ".md", ".yaml", ".yml", ".json", ".txt", ".sh", ".toml", ".csv", ".cfg", ".ini"}
_MAX_DIFF_BYTES = 200_000


def upstream_root(space: str, resource_id: str) -> Path | None:
    """上游参照根：公共层优先（运行期权威），回退出厂种子包。"""
    if iter_resource_files(paths.system_root(), space, resource_id):
        return paths.system_root()
    if iter_resource_files(paths.BUILTIN_ROOT, space, resource_id):
        return paths.BUILTIN_ROOT
    return None


def _definitions_dir(root: Path, space: str) -> Path:
    return root / space / "definitions"


def _impl_dir(root: Path, space: str, resource_id: str) -> Path:
    return root / space / "implementations" / resource_id


def iter_resource_files(root: Path, space: str, resource_id: str) -> list[Path]:
    """该资源在指定根下的全部内容文件（定义 <id>*.md + 实现目录），排序稳定。"""
    files: list[Path] = []
    ddir = _definitions_dir(root, space)
    if ddir.is_dir():
        files.extend(p for p in ddir.glob(f"{resource_id}*") if p.is_file())
    idir = _impl_dir(root, space, resource_id)
    if idir.is_dir():
        for p in sorted(idir.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(idir).parts
            if any(part in _EXCLUDE_DIRS for part in rel_parts):
                continue
            files.append(p)
    return sorted(files)


def content_hash(root: Path, space: str, resource_id: str) -> str:
    """资源内容指纹：相对路径 + 文件字节。内置被 git 升级后哈希会变。"""
    h = hashlib.sha256()
    for f in iter_resource_files(root, space, resource_id):
        try:
            rel = str(f.relative_to(root))
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(f.read_bytes())
            h.update(b"\0")
        except OSError:
            continue
    return h.hexdigest()[:16]


def _rel_files(root: Path, space: str, resource_id: str) -> dict[str, Path]:
    """root 下该资源的内容文件：相对路径(posix) → 绝对路径。"""
    if not root.is_dir():
        return {}
    return {p.relative_to(root).as_posix(): p
            for p in iter_resource_files(root, space, resource_id)}


def _strip_space(rel: str, space: str) -> str:
    """把 ``tools/implementations/x`` 压成 ``implementations/x``（基准目录已带 space）。"""
    prefix = f"{space}/"
    return rel[len(prefix):] if rel.startswith(prefix) else rel


def _base_files(space: str, resource_id: str) -> dict[str, Path]:
    """基准快照内的文件：相对资源根(posix) → 绝对路径。"""
    root = fork_base_root(space, resource_id)
    if not root.is_dir():
        return {}
    return {f"{space}/{p.relative_to(root).as_posix()}": p
            for p in sorted(root.rglob("*")) if p.is_file()}


def file_shas(root: Path, space: str, resource_id: str) -> dict[str, str]:
    """逐文件内容指纹（相对路径 → sha16）。"""
    out: dict[str, str] = {}
    for rel, p in _rel_files(root, space, resource_id).items():
        try:
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
        except OSError:
            continue
    return out


def fork_base_root(space: str, resource_id: str) -> Path:
    """fork 基准快照根（私有根下，镜像资源根的布局）。"""
    return paths.private_root() / BASE_DIRNAME / space / resource_id


def snapshot_fork_base(space: str, resource_id: str) -> int:
    """把当前上游内容存一份到私有根的 fork-base，作为三方对比的基准。

    只在显式 fork 时调用。已有快照会先清空——重复 fork 必须对应新上游，
    否则旧基准会把上一次的改动误判成“本地修改”。
    """
    src_root = upstream_root(space, resource_id)
    if src_root is None:
        return 0
    base = fork_base_root(space, resource_id)
    if base.is_dir():
        shutil.rmtree(base)
    n = 0
    for rel, src in _rel_files(src_root, space, resource_id).items():
        dst = base / _strip_space(rel, space)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        n += 1
    return n


def _sha(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def _text(path: Path | None) -> str | None:
    if path is None or path.suffix.lower() not in _TEXT_SUFFIX:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > _MAX_DIFF_BYTES:
        return None
    return data.decode("utf-8", errors="replace")


def _unified(a: Path | None, b: Path | None, fromfile: str, tofile: str) -> str | None:
    at, bt = _text(a), _text(b)
    if at is None or bt is None:
        return None
    return "".join(difflib.unified_diff(
        at.splitlines(keepends=True), bt.splitlines(keepends=True),
        fromfile=fromfile, tofile=tofile))


def compare_line(space: str, resource_id: str) -> dict:
    """三方对比「fork 基准 / 当前上游 / 当前本地」。

    返回 ``{base_available, files: [{path, status, upstream_diff, local_diff}]}``。
    status: unchanged | local | upstream | both | same | unknown
    - unknown：没有 fork-base（V5 之前创建的旧副本），无法判断谁改了什么，
      只给 current_diff（本地 → 上游）供人工判断。
    """
    up_root = upstream_root(space, resource_id)
    if up_root is None:
        raise FileNotFoundError(f"上游资源不存在: {space}/{resource_id}")
    if not exists_in_private(space, resource_id):
        raise FileNotFoundError(f"私有副本不存在: {space}/{resource_id}")

    ups = _rel_files(up_root, space, resource_id)
    locs = _rel_files(paths.private_root(), space, resource_id)
    bases = _base_files(space, resource_id)
    base_available = bool(bases)

    files: list[dict] = []
    for rel in sorted(set(ups) | set(locs) | set(bases)):
        u, l, b = ups.get(rel), locs.get(rel), bases.get(rel)
        u_sha, l_sha, b_sha = _sha(u), _sha(l), _sha(b)
        item: dict = {"path": rel, "binary": (_text(u) is None and _text(l) is None)}
        if b is None:
            if u is None and l is not None:
                item.update(status="local_added", upstream_changed=False, local_changed=True)
            elif l is None and u is not None:
                item.update(status="upstream_added", upstream_changed=True, local_changed=False)
            else:
                item.update(status="unknown", upstream_changed=True, local_changed=True)
                item["current_diff"] = _unified(l, u, "local", "upstream")
            files.append(item)
            continue
        local_changed = l_sha != b_sha
        upstream_changed = u_sha != b_sha
        if local_changed and upstream_changed:
            status = "same" if l_sha == u_sha else "both"
        elif local_changed:
            status = "local"
        elif upstream_changed:
            status = "upstream"
        else:
            status = "unchanged"
        item.update(status=status, upstream_changed=upstream_changed,
                    local_changed=local_changed)
        if upstream_changed:
            item["upstream_diff"] = _unified(b, u, "fork-base", "upstream")
        if local_changed:
            item["local_diff"] = _unified(b, l, "fork-base", "local")
        files.append(item)

    return {"base_available": base_available, "files": files}


def spec_patch(space: str, resource_id: str, *, root: Path | None = None,
               previous: dict | None = None) -> dict:
    """Rebuild the V2 index from the canonical document, including contract removal."""
    md = spec_text(_impl_dir(root or paths.private_root(), space, resource_id))
    if md is None or ("contract" not in md and not (previous or {}).get("contract")):
        return {}
    model = AgentGovernanceMeta if space == "agents" else ToolGovernanceMeta
    return normalize({"raw_md": md}, model, partial=True)


def sync_files(space: str, resource_id: str, rels: list[str],
               force: bool = False) -> dict:
    """把上游指定文件同步到私有副本。

    只接受**上游确实存在的相对路径**（精确匹配，天然挡掉 ../ 穿越）。
    - 上游未改：跳过；
    - 本地也改过且与上游不同：冲突，除非 force；
    - 没有 fork-base：本地没有该文件（上游新增）或内容已一致时直接放行，
      两边内容不同才视为冲突（无法判断谁改了什么），除非 force。
    写回后同时更新 fork-base，下一次对比即以上游新内容为基准。
    """
    up_root = upstream_root(space, resource_id)
    if up_root is None:
        raise FileNotFoundError(f"上游资源不存在: {space}/{resource_id}")
    if not exists_in_private(space, resource_id):
        raise FileNotFoundError(f"私有副本不存在: {space}/{resource_id}")

    ups = _rel_files(up_root, space, resource_id)
    base_root = fork_base_root(space, resource_id)
    bases = _base_files(space, resource_id)
    loc_root = paths.private_root()

    report: dict = {"synced": [], "skipped": [], "conflicts": []}
    # A V2 spec is one logical file. Resolve either path against the editor
    # source, then update both copies and their fork bases together.
    definition = f"{space}/definitions/{resource_id}.md"
    runtime = f"{space}/implementations/{resource_id}/spec.md"
    pair = (definition, runtime)
    master = definition if definition in ups else runtime
    paired = False
    if any(r in pair and r in ups for r in rels):
        upstream = spec_patch(space, resource_id, root=up_root)
        paired = bool(upstream.get("contract") or spec_patch(space, resource_id).get("contract"))
        if paired:
            rels = [r for r in rels if r not in pair] + [master]
            for other in pair:
                if other == master or force:
                    continue
                local = _sha(loc_root / other)
                if local not in (None, _sha(bases.get(other)), _sha(ups[master])):
                    report["conflicts"].append({"path": other, "reason": "local_modified"})
                    rels.remove(master)

    for rel in rels:
        if not isinstance(rel, str) or rel not in ups:
            report["skipped"].append({"path": str(rel), "reason": "not_in_upstream"})
            continue
        u = ups[rel]
        b = bases.get(rel)
        l = loc_root / rel
        b_sha, u_sha, l_sha = _sha(b), _sha(u), _sha(l)

        if b is None:
            # 没有基准（V5 之前的旧副本，或 fork 之后上游才新增的文件）。
            # 覆盖「本地没有」或「本地与上游一致」的文件不会丢失任何内容，
            # 直接放行；只有两边内容不同才无法判断归因，按冲突处理。
            if not l.is_file():
                local_changed = False
            elif l_sha == u_sha:
                report["skipped"].append({"path": rel, "reason": "up_to_date"})
                continue
            elif not force:
                report["conflicts"].append({"path": rel, "reason": "no_base"})
                continue
            else:
                local_changed = True
        else:
            local_changed = l_sha != b_sha
            if u_sha == b_sha:
                report["skipped"].append({"path": rel, "reason": "up_to_date"})
                continue
        if local_changed and l_sha != u_sha and not force:
            report["conflicts"].append({"path": rel, "reason": "local_modified"})
            continue

        content = u.read_bytes()
        for target in pair if paired and rel == master else (rel,):
            dest = loc_root / target
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            bp = base_root / _strip_space(target, space)
            bp.parent.mkdir(parents=True, exist_ok=True)
            bp.write_bytes(content)
            report["synced"].append(target)

    report["base_available"] = bool(bases)
    return report


def exists_in_upstream(space: str, resource_id: str) -> bool:
    """上游（公共系统层，回退种子包）是否存在该资源。"""
    return upstream_root(space, resource_id) is not None


def exists_in_private(space: str, resource_id: str) -> bool:
    return bool(iter_resource_files(paths.private_root(), space, resource_id))


def owner_of(entry: dict, space: str, resource_id: str) -> str:
    """资源作者 uid。

    - 有条目 owner：以它为准（fork 不改变作者）；
    - 缺 owner 的历史条目：有上游 → 系统用户，否则视为当前用户所有。
    """
    owner = str((entry or {}).get("owner") or "").strip()
    if owner:
        return owner
    if exists_in_upstream(space, resource_id):
        return SYSTEM_UID
    return current_uid()


def is_owner(entry: dict, space: str, resource_id: str) -> bool:
    """当前身份是否是该资源的作者（与「是否有副本」无关）。"""
    return owner_of(entry, space, resource_id) == current_uid()


def has_private_copy(space: str, resource_id: str) -> bool:
    """当前用户是否真的有一份独立的私有副本。

    关键：不能只看 ``private_root()`` 下有没有文件——系统用户（uid=100）的
    私有根就是系统根，会把公共资源误判成副本。这里比较实现目录的物理路径：
    私有实现与上游实现是同一个目录时，说明仍在公共层，没有副本。
    """
    up_root = upstream_root(space, resource_id)
    if up_root is None:
        return False
    private_impl = _impl_dir(paths.private_root(), space, resource_id)
    upstream_impl = _impl_dir(up_root, space, resource_id)
    if not private_impl.is_dir():
        return False
    if not any(p.is_file() for p in private_impl.rglob("*")):
        return False
    try:
        return private_impl.resolve() != upstream_impl.resolve()
    except OSError:
        return False


def fork_copy(space: str, resource_id: str) -> int:
    """把上游内容复制到私有根，返回复制的文件数。

    上游由 upstream_root() 定位（系统层优先、种子包兜底）。
    先清掉私有残留再复制：重复 fork（例如丢弃后又 fork）必须得到与当前
    上游一致的内容，否则上一次的修改会混进「新副本」。
    """
    # 物理层守卫：私有根与系统根重合时，fork_copy 会先 drop_copy 删掉源
    # 再复制，等于直接删除公共资源。这里用路径判断，不依赖具体 uid。
    try:
        if paths.private_root().resolve() == paths.system_root().resolve():
            raise ValueError("当前身份位于公共层，不能把公共资源复制为副本")
    except OSError:
        pass
    src_root = upstream_root(space, resource_id)
    if src_root is None:
        raise FileNotFoundError(f"上游资源不存在: {space}/{resource_id}")
    src_files = iter_resource_files(src_root, space, resource_id)
    drop_copy(space, resource_id)
    n = 0
    for src in src_files:
        rel = src.relative_to(src_root)
        dst = paths.private_root() / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        n += 1
    return n


def drop_copy(space: str, resource_id: str, root: str = "private") -> None:
    """删除指定根下该资源的全部文件（定义 + 实现目录）。

    ``root`` 可以是 "private"（默认，当前用户的私有根）或 "system"
    （系统用户目录的公共层，删除后对所有用户生效）。
    """
    proot = paths.system_root() if root == "system" else paths.private_root()
    ddir = _definitions_dir(proot, space)
    if ddir.is_dir():
        for p in ddir.glob(f"{resource_id}*"):
            if p.is_file():
                p.unlink()
    idir = _impl_dir(proot, space, resource_id)
    if idir.is_dir():
        shutil.rmtree(idir)
    # 基准快照随副本一起清掉：重新 fork 会按当时的上游重建
    base = fork_base_root(space, resource_id)
    if base.is_dir():
        shutil.rmtree(base)
        # 清理空的 fork-base/<space> 与 fork-base，避免留下空目录树
        for parent in (base.parent, base.parent.parent):
            try:
                parent.rmdir()
            except OSError:
                break
