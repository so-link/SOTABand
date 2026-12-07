"""YOLO 数据集目录布局与工作副本的共享实现。

适用工具：batch-ai-bbox-labeling / image-quality-cleaner / dataset-prepare /
yolo-infer。它们处理的是同一套东西——注册表里的数据集、`images/` + `labels/`
+ `data.yaml` 的目录布局、由源数据集派生出的可写工作副本——但原本各自维护
一份同名函数，行为已经出现分叉（副本注册失败有的吞异常、有的报错；空副本
有的重建、有的直接复用）。

这里只有路径与文件操作，不涉及任何模型推理或图像理解能力。

职责边界：只负责「按名称/id/路径拿到数据集条目」和「拿到一个可写的工作
副本」。各工具拿到副本之后做什么（写标签、剔图、划分、推理）仍留在各自
的 tool.py 里。

分发边界：本模块是**平台共享库**，随仓库分发，**不随单工具迁移包分发**。
工具通过项目根 import 它；导出到没有同版本仓库的实例时，工具会在执行时报
``ModuleNotFoundError``，而导入迁移包时只做 AST 静态审查、不执行代码，所以
导入会「成功」，问题要等第一次真跑才暴露。详见
``core.migration.tool_bundle._build_bundle`` 的说明。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

WORK_SUFFIX = "--work"
IMG_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif", ".webp"}


class CfgError(Exception):
    """参数/数据集层面的可预期错误，工具侧直接转成 failed 返回。"""


# ── 基础 ──
def norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def norm_resolved(p) -> str:
    """绝对路径按真实位置归一：软链接、挂载别名、.. 拼写都归到同一处。

    resolve() 会触碰文件系统；失败时退回纯词法归一，不让路径校验把任务卡死。
    """
    try:
        return os.path.normcase(os.path.normpath(str(Path(str(p)).resolve())))
    except (OSError, ValueError, RuntimeError):
        return norm(p)


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def call_api(api_name: str, **params) -> dict:
    from core.api import get_api
    return get_api(api_name).call(**params)


# ── 数据集解析（名 / id / 绝对路径，带归属过滤）──
def entry_path(entry: dict) -> Path:
    raw = entry.get("data_path") or entry.get("path") or ""
    return Path(raw) if raw else Path()


def list_datasets() -> list:
    """api-data-list 内部已按归属过滤，这里不重复判断。"""
    resp = call_api("api-data-list") or {}
    items = resp.get("datasets")
    return items if isinstance(items, list) else []


def resolve_dataset(value: str) -> tuple:
    """数据集名称 / id / 绝对路径 → (注册表条目, 目录)。

    绝对路径只在「已注册且属于当前用户」时采纳，不做任意目录读取。
    """
    raw = str(value or "").strip()
    if not raw:
        raise CfgError("缺少参数 dataset（数据集名 / id / 绝对路径）")

    resp = call_api("api-data-get", name=raw) or {}
    entry = resp.get("dataset")
    if isinstance(entry, dict) and entry:
        p = entry_path(entry)
        if not p.is_dir():
            raise CfgError(f"数据集目录不存在: {p}")
        return entry, p

    cand = Path(raw)
    if cand.is_absolute():
        target = norm_resolved(cand)
        for e in list_datasets():
            ep = entry_path(e)
            # 老条目的相对 data_path 仍按原词法比对，避免按当前 cwd 误解析到别处。
            candidate = norm_resolved(ep) if ep.is_absolute() else norm(ep)
            if candidate == target:
                if ep.is_dir():
                    return e, ep
        raise CfgError(f"该路径未注册为数据集，或不属于当前用户: {raw}")

    raise CfgError(str(resp.get("message") or f"未找到数据集: {raw}"))


# ── 扫描（三种目录形态）──
def shallow_images(d: Path) -> list:
    if not d.is_dir():
        return []
    return sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() in IMG_EXTS)


def iter_images(root: Path) -> list:
    """定位图片：根目录 → images/ → train|valid|test/images/ → 兜底递归（跳过 _ 目录）。"""
    imgs = shallow_images(root)
    if imgs:
        return imgs

    sub = root / "images"
    imgs = shallow_images(sub)
    if imgs:
        return imgs

    split_imgs = []
    for name in ("train", "valid", "val", "test"):
        split_imgs.extend(shallow_images(root / name / "images"))
    if split_imgs:
        return sorted(split_imgs)

    # 兜底：没有 images/ 且不在首层，递归找；跳过 _ 开头目录与 labels
    found = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in IMG_EXTS:
            continue
        rel_parts = p.relative_to(root).parts[:-1]
        if any(part.startswith("_") or part in ("labels", "preview") for part in rel_parts):
            continue
        found.append(p)
    return found


def within(root: Path, target: Path) -> bool:
    """target 是否在 root 之内。避免把兄弟目录的同名标签误认成本数据集的。"""
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def label_candidates(img: Path, root: Path) -> list:
    stem = img.stem
    cands = [
        img.with_suffix(".txt"),                      # ① 同目录
        img.parent / "labels" / f"{stem}.txt",        # ② 图片目录下的 labels/
        img.parent.parent / "labels" / f"{stem}.txt",  # ③ images/ 的同级 labels/
        root / "labels" / f"{stem}.txt",              # ④ 数据集根 labels/
        root / f"{stem}.txt",                         # ⑤ 数据集根平铺
    ]
    return [c for c in cands if within(root, c)]


def find_label(img: Path, root: Path):
    for c in label_candidates(img, root):
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def scan_pairs(root: Path) -> list:
    """返回 [(图片绝对路径, 标签绝对路径或 None)]。"""
    return [(img, find_label(img, root)) for img in iter_images(root)]


# ── 类别表 ──
def read_names(root: Path) -> dict:
    """从数据集根目录的 yaml 里读 nc/names。读不到返回空 dict（不猜）。"""
    try:
        import yaml
    except ImportError:
        return {}
    seen = set()
    for f in ([root / "data.yaml", root / "dataset.yaml"]
              + sorted(root.glob("*.yaml")) + sorted(root.glob("*.yml"))):
        try:
            key = norm(f)
            if key in seen or not f.is_file():
                continue
            seen.add(key)
            cfg = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if not isinstance(cfg, dict):
            continue
        names = cfg.get("names")
        out = {}
        if isinstance(names, dict):
            for k, v in names.items():
                try:
                    out[int(k)] = str(v)
                except (TypeError, ValueError):
                    continue
        elif isinstance(names, list):
            out = {i: str(v) for i, v in enumerate(names)}
        if out:
            return out
    return {}


def dump_yaml(cfg: dict) -> str:
    """极简 YAML 输出：只支持 str/int/dict[str,int]。避免强依赖 PyYAML。"""
    lines = []
    for key, value in cfg.items():
        if isinstance(value, dict):
            lines.append(f"{key}:")
            for k, v in value.items():
                lines.append(f"  {k}: {json.dumps(str(v), ensure_ascii=False)}")
        elif isinstance(value, int):
            lines.append(f"{key}: {value}")
        else:
            lines.append(f"{key}: {json.dumps(str(value), ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


def write_data_yaml(root: Path, names: dict, splits: list | None = None,
                    *, only_if_names: bool = False) -> Path | None:
    """写 data.yaml。

    splits: 划分后的子集名（valid 写成 Ultralytics 认的 val）。
    only_if_names: 没有类别表时就不写文件（推理工具保持原行为）。
    """
    if only_if_names and not names:
        return None
    cfg = {"path": str(root.resolve())}
    for name in splits or []:
        cfg[{"valid": "val"}.get(name, name)] = f"{name}/images"
    if names:
        cfg["nc"] = len(names)
        cfg["names"] = {int(k): v for k, v in sorted(names.items())}
    p = root / "data.yaml"
    tmp = p.with_suffix(".yaml.tmp")
    tmp.write_text(dump_yaml(cfg), encoding="utf-8")
    os.replace(tmp, p)
    return p


# ── 工作副本 ──
def work_base() -> Path:
    """工作副本的父目录。

    优先用工具进程注入的 ``SOTABAND_USER_HOME``——它与工具头算出的
    ``_USER_HOME`` 完全同源，避免 SOTABAND_HOME 未设置时两套算法得出
    不同目录。
    """
    from core.user_paths import user_home
    env_home = os.environ.get("SOTABAND_USER_HOME", "").strip()
    home = Path(env_home) if env_home else user_home()
    d = home / "data" / "datasets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def work_id_of(src_id: str) -> str:
    src_id = str(src_id or "dataset")
    return src_id if src_id.endswith(WORK_SUFFIX) else f"{src_id}{WORK_SUFFIX}"


def place(src_file: Path, dst_file: Path) -> str:
    """拷贝单个文件：同盘优先硬链接，失败回退复制。目标已存在则跳过。"""
    if dst_file.exists():
        return "exists"
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src_file, dst_file)
        return "link"
    except OSError:
        shutil.copy2(src_file, dst_file)
        return "copy"


def entry_of(work_id: str, work_path: Path) -> dict:
    resp = call_api("api-data-get", name=work_id) or {}
    found = resp.get("dataset")
    if isinstance(found, dict) and found:
        return found
    return {"id": work_id, "name": work_id, "data_path": str(work_path)}


def register_work(work_id: str, work_path: Path, entry: dict, img_count: int,
                  *, strict: bool = True) -> dict:
    total = sum(f.stat().st_size for f in work_path.rglob("*") if f.is_file())
    try:
        call_api("api-data-register",
                 id=work_id,
                 name=f"{entry.get('name') or work_id}（工作副本）",
                 raw_md=(f"由 {entry.get('id')} 创建的工作副本；原始数据集只读，"
                         f"所有处理都在本副本内进行。图片 {img_count} 张。"),
                 data_path=str(work_path),
                 file_count=img_count,
                 total_size=total,
                 formats=["jpg", "txt"],
                 )
    except Exception as exc:
        if strict:
            raise CfgError(f"工作副本已建好但注册失败: {exc}") from exc
        return {"id": work_id, "name": f"{entry.get('name') or work_id}（工作副本）",
                "data_path": str(work_path)}
    return entry_of(work_id, work_path)


def ensure_work_copy(entry: dict, src: Path, *, require_images: bool = False,
                     strict_register: bool = True,
                     only_if_names: bool = False) -> tuple:
    """确保 <源id>--work 存在并已注册；已存在则直接复用。

    首次创建：目标目录 exist_ok=True，逐个补齐缺失文件，最后才写 work.json。
    之后：只要 work.json 在，就认为副本已完成，不再从源补齐——否则被剔除、
    被还原过的文件会在下次调用时被重新拷回来。中途中断（无 work.json）时
    再次调用会继续合并，不会产生半成品目录，也不需要删除任何文件。

    require_images: 短路时额外要求 images/ 非空。推理工具用它兜住历史遗留的
        空副本；清洗工具**不能**开这个开关——它可能把图全部剔进 _excluded/，
        此时 images/ 为空恰恰是正常状态，不能因此从源重新拷回。
    strict_register: 注册失败时是否抛错。推理工具原行为是吞掉继续跑。
    only_if_names: 没有类别表时不写 data.yaml。推理工具原行为如此，保持。
    """
    src_id = str(entry.get("id") or src.name)
    if src_id.endswith(WORK_SUFFIX):
        return entry, src

    work_id = work_id_of(src_id)
    resp = call_api("api-data-get", name=work_id) or {}
    existed = resp.get("dataset") if isinstance(resp.get("dataset"), dict) else None
    work_path = entry_path(existed) if existed else (work_base() / work_id)

    marker = work_path / "meta" / "work.json"
    if marker.is_file():
        work_path.mkdir(parents=True, exist_ok=True)
        empty = require_images and not shallow_images(work_path / "images")
        if not empty:
            if existed:
                return existed, work_path
            return (register_work(work_id, work_path, entry,
                                  len(iter_images(work_path)), strict=strict_register),
                    work_path)

    work_path.mkdir(parents=True, exist_ok=True)
    pairs = scan_pairs(src)
    if not pairs:
        raise CfgError("数据集里没有找到图片文件")

    link_modes = {}
    used = set()
    for img, lbl in pairs:
        name = img.name
        dst_img = work_path / "images" / name
        # 同名冲突（不同子目录下的同名图）→ 加序号，避免互相覆盖
        n = 1
        while dst_img.exists() and dst_img.stat().st_size != img.stat().st_size and n < 10000:
            n += 1
            name = f"{img.stem}__{n}{img.suffix}"
            dst_img = work_path / "images" / name
        mode = place(img, dst_img)
        link_modes[mode] = link_modes.get(mode, 0) + 1
        used.add(name)
        if lbl is not None and lbl.is_file():
            place(lbl, work_path / "labels" / Path(name).with_suffix(".txt").name)

    write_data_yaml(work_path, read_names(src), only_if_names=only_if_names)
    write_json(marker, {"source_id": src_id, "source_name": entry.get("name", ""),
                        "created_at": now_iso(), "link_modes": link_modes,
                        "image_count": len(used)})

    if existed:
        return existed, work_path
    return register_work(work_id, work_path, entry, len(used),
                         strict=strict_register), work_path
