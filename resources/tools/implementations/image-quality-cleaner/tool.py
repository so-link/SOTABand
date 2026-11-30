# === SOTABand 工具标准模板 ===
import base64
import hashlib
import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from PIL import Image, ImageFilter, ImageOps, ImageStat


# ── 运行目录（由平台注入，禁止写死绝对路径或按 __file__ 层级反推）──
# SOTABAND_ROOT      系统根：代码 + 内置资源，视为只读
# SOTABAND_USER_HOME 当前用户目录：本工具的一切产物写这里
# TOOL_DIR           本工具实现目录
def _env_path(name):
    v = os.environ.get(name, "").strip()
    return Path(v) if v else None


def _find_up(path, marker):
    """兜底：向上找 marker 所在目录。只按特征文件定位，不假定固定层级。"""
    p = path
    for _ in range(12):
        if (p / marker).exists():
            return p
        if p.parent == p:
            break
        p = p.parent
    return None


_tool_dir = _env_path("TOOL_DIR") or (Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd())
_PROJECT_ROOT = _env_path("SOTABAND_ROOT") or _find_up(_tool_dir, "core") or Path.cwd()
# 用户目录：env 缺失时按「SOTABAND_HOME 根 + uid」还原，绝不退回系统根
_USER_HOME = _env_path("SOTABAND_USER_HOME") or (
    (_env_path("SOTABAND_HOME") or _PROJECT_ROOT.parent / "SB-USER")
    / (os.environ.get("SOTABAND_USER_ID", "").strip() or "0")
)
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# ── 数据目录（产物一律落用户目录，系统根随 git 分发不可写脏）──
_DATA_DIR = _USER_HOME / "data"
_DOWNLOADS_DIR = _DATA_DIR / "downloads"


def _out_dir(*parts) -> Path:
    """本工具产物目录：USER_HOME/data/<工具或子目录>/<...>，自动创建。"""
    d = _DATA_DIR.joinpath(*parts) if parts else _DATA_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


# ── API 调用辅助 ──
def _call_api(api_name: str, **params) -> dict:
    """调用系统 API"""
    from core.api import get_api
    api = get_api(api_name)
    return api.call(**params)


# ── 工具调用辅助 ──
def _call_tool(tool_name: str, **params) -> dict:
    """调用已注册的工具"""
    import subprocess as _sp
    # 资源根读取顺序：私有优先（用户「复制为副本」后的修改生效），系统公共层兜底
    _roots = [_USER_HOME, _env_path("SOTABAND_HOME") or (_PROJECT_ROOT.parent / "SB-USER")
              / (os.environ.get("SOTABAND_SYSTEM_UID", "100").strip() or "100")]
    tool_dir = next((r / "tools" / "implementations" / tool_name for r in _roots
                     if (r / "tools" / "implementations" / tool_name / "tool.py").exists()),
                    _roots[0] / "tools" / "implementations" / tool_name)
    tool_file = tool_dir / "tool.py"
    if not tool_file.exists():
        return {"status": "failed", "message": f"Tool '{tool_name}' not found"}
    venv_py = tool_dir / ".venv" / "bin" / "python"
    py_exe = str(venv_py) if venv_py.exists() else sys.executable
    script = f"import json, sys; sys.path.insert(0, {str(_PROJECT_ROOT)!r}); exec(open({str(tool_file)!r}).read()); print(json.dumps(execute(**{params!r}), default=str, ensure_ascii=False))"
    proc = _sp.run([py_exe, "-c", script], capture_output=True, text=True, timeout=30)
    try:
        return json.loads(proc.stdout.strip())
    except Exception:
        return {"status": "failed", "message": proc.stderr[:500]}


# ── 文件路径辅助 ──
def _resolve_path(path: str) -> str:
    """将相对/绝对路径转为绝对路径（基于 _PROJECT_ROOT）"""
    p = Path(path)
    if p.is_absolute():
        return str(p)
    return str(_PROJECT_ROOT / p)


# === 头部结束，以下由 LLM 生成 ===

import shutil

IMG_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif", ".webp"}
WORK_SUFFIX = "--work"
EXCLUDED_DIR = "_excluded"
REJECTED_SUBDIR = "rejected"
REPORTS_DIR = "_reports"
RESTORE_FILE = "restore.json"


class _CfgError(Exception):
    """参数/数据集层面的可预期错误，直接转成 failed 返回。"""


# ── 参数解析 ──
def _as_float(value, default: float) -> float:
    try:
        v = float(value)
        return v if v == v else default  # 过滤 NaN
    except (TypeError, ValueError):
        return default


def _as_bool(value, default: bool = True) -> bool:
    if value is None:
        return default
    s = str(value).strip().lower()
    if s in ("", "none"):
        return default
    return s not in ("false", "0", "no", "off")


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _stamp() -> str:
    return time.strftime("%Y%m%d%H%M%S")


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default):
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return default


# ── 数据集解析（名 / id / 绝对路径，带归属过滤）──
def _entry_path(entry: dict) -> Path:
    raw = entry.get("data_path") or entry.get("path") or ""
    return Path(raw) if raw else Path()


def _list_datasets() -> list:
    """api-data-list 内部已按归属过滤，这里不重复判断。"""
    resp = _call_api("api-data-list") or {}
    items = resp.get("datasets")
    return items if isinstance(items, list) else []


def _resolve_dataset(value: str) -> tuple:
    raw = str(value or "").strip()
    if not raw:
        raise _CfgError("缺少参数 dataset（数据集名 / id / 绝对路径）")

    resp = _call_api("api-data-get", name=raw) or {}
    entry = resp.get("dataset")
    if isinstance(entry, dict) and entry:
        p = _entry_path(entry)
        if not p.is_dir():
            raise _CfgError(f"数据集目录不存在: {p}")
        return entry, p

    cand = Path(raw)
    if cand.is_absolute():
        target = _norm(cand)
        for e in _list_datasets():
            if _norm(_entry_path(e)) == target:
                p = _entry_path(e)
                if p.is_dir():
                    return e, p
        raise _CfgError(f"该路径未注册为数据集，或不属于当前用户: {raw}")

    raise _CfgError(str(resp.get("message") or f"未找到数据集: {raw}"))


# ── 工作副本 ──
def _work_base() -> Path:
    d = _DATA_DIR / "datasets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _work_id(src_id: str) -> str:
    src_id = str(src_id or "dataset")
    return src_id if src_id.endswith(WORK_SUFFIX) else f"{src_id}{WORK_SUFFIX}"


def _read_names(root: Path) -> dict:
    """从数据集根目录的 yaml 里读 nc/names。读不到返回空 dict（不猜）。"""
    try:
        import yaml
    except ImportError:
        return {}
    seen = set()
    for f in [root / "data.yaml", root / "dataset.yaml"] + sorted(root.glob("*.yaml")) + sorted(root.glob("*.yml")):
        try:
            key = _norm(f)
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


def _dump_yaml(cfg: dict) -> str:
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


def _write_data_yaml(root: Path, names: dict) -> Path:
    cfg = {"path": str(root.resolve())}
    if names:
        cfg["nc"] = len(names)
        cfg["names"] = {int(k): v for k, v in sorted(names.items())}
    p = root / "data.yaml"
    tmp = p.with_suffix(".yaml.tmp")
    tmp.write_text(_dump_yaml(cfg), encoding="utf-8")
    os.replace(tmp, p)
    return p


def _place(src_file: Path, dst_file: Path) -> str:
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


def _entry_of(work_id: str, work_path: Path) -> dict:
    resp = _call_api("api-data-get", name=work_id) or {}
    found = resp.get("dataset")
    if isinstance(found, dict) and found:
        return found
    return {"id": work_id, "name": work_id, "data_path": str(work_path)}


def _register_work(work_id: str, work_path: Path, entry: dict, img_count: int) -> dict:
    total = sum(f.stat().st_size for f in work_path.rglob("*") if f.is_file())
    try:
        _call_api("api-data-register",
                  id=work_id,
                  name=f"{entry.get('name') or work_id}（工作副本）",
                  raw_md=(f"由 {entry.get('id')} 创建的工作副本；原始数据集只读，"
                          f"所有处理都在本副本内进行。图片 {img_count} 张。"),
                  data_path=str(work_path),
                  file_count=img_count,
                  total_size=total,
                  formats=["jpg", "txt"],
                  )
    except Exception as exc:  # noqa: BLE001 - 注册失败要让用户看到原因
        raise _CfgError(f"工作副本已建好但注册失败: {exc}") from exc
    return _entry_of(work_id, work_path)


def _ensure_work_copy(entry: dict, src: Path) -> tuple:
    """确保 <源id>--work 存在并已注册；已存在则直接复用。

    首次创建：目标目录 exist_ok=True，逐个补齐缺失文件，最后才写 work.json。
    之后：只要 work.json 在，就认为副本已完成，不再从源补齐——否则被剔除、
    被还原过的文件会在下次调用时被重新拷回来。中途中断（无 work.json）时
    再次调用会继续合并，不会产生半成品目录，也不需要删除任何文件。
    """
    src_id = str(entry.get("id") or src.name)
    if src_id.endswith(WORK_SUFFIX):
        return entry, src

    work_id = _work_id(src_id)
    resp = _call_api("api-data-get", name=work_id) or {}
    existed = isinstance(resp.get("dataset"), dict) and resp.get("dataset")
    work_path = _entry_path(existed) if existed else (_work_base() / work_id)

    marker = work_path / "meta" / "work.json"
    if marker.is_file():
        work_path.mkdir(parents=True, exist_ok=True)
        if existed:
            return resp["dataset"], work_path
        img_count = len(_iter_images(work_path))
        return _register_work(work_id, work_path, entry, img_count), work_path

    work_path.mkdir(parents=True, exist_ok=True)
    pairs = _scan_pairs(src)
    if not pairs:
        raise _CfgError("数据集里没有找到图片文件")

    link_modes = {}
    used_names = set()
    for img, lbl in pairs:
        dst_name = img.name
        dst_img = work_path / "images" / dst_name
        # 同名冲突（不同子目录下的同名图）→ 加序号，避免互相覆盖
        n = 1
        while dst_img.exists() and dst_img.stat().st_size != img.stat().st_size and n < 10000:
            n += 1
            dst_name = f"{img.stem}__{n}{img.suffix}"
            dst_img = work_path / "images" / dst_name
        mode = _place(img, dst_img)
        link_modes[mode] = link_modes.get(mode, 0) + 1
        used_names.add(dst_name)
        if lbl is not None and lbl.is_file():
            _place(lbl, work_path / "labels" / Path(dst_name).with_suffix(".txt").name)

    names = _read_names(src)
    _write_data_yaml(work_path, names)
    _write_json(marker, {"source_id": src_id, "source_name": entry.get("name", ""),
                         "created_at": _now_iso(), "link_modes": link_modes,
                         "image_count": len(used_names)})

    if existed:
        return resp["dataset"], work_path
    return _register_work(work_id, work_path, entry, len(used_names)), work_path


# ── 扫描（三种目录形态）──
def _shallow_images(d: Path) -> list:
    if not d.is_dir():
        return []
    return sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() in IMG_EXTS)


def _iter_images(root: Path) -> list:
    """定位图片：根目录 → images/ → train|valid|test/images/ → 兜底递归（跳过 _ 目录）。"""
    imgs = _shallow_images(root)
    if imgs:
        return imgs

    sub = root / "images"
    imgs = _shallow_images(sub)
    if imgs:
        return imgs

    split_imgs = []
    for name in ("train", "valid", "val", "test"):
        split_imgs.extend(_shallow_images(root / name / "images"))
    if split_imgs:
        return sorted(split_imgs)

    # 兜底：没有 images/ 且不在首层，递归找；跳过 _ 开头目录与 labels
    found = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in IMG_EXTS:
            continue
        rel_parts = p.relative_to(root).parts[:-1]
        if any(part.startswith("_") or part == "labels" for part in rel_parts):
            continue
        found.append(p)
    return found


def _within(root: Path, target: Path) -> bool:
    """target 是否在 root 之内。避免把兄弟目录的同名标签误认成本数据集的。"""
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _label_candidates(img: Path, root: Path) -> list:
    stem = img.stem
    cands = [
        img.with_suffix(".txt"),                      # ① 同目录
        img.parent / "labels" / f"{stem}.txt",        # ② 图片目录下的 labels/
        img.parent.parent / "labels" / f"{stem}.txt", # ③ images/ 的同级 labels/
        root / "labels" / f"{stem}.txt",              # ④ 数据集根 labels/
        root / f"{stem}.txt",                         # ⑤ 数据集根平铺
    ]
    return [c for c in cands if _within(root, c)]


def _find_label(img: Path, root: Path):
    for c in _label_candidates(img, root):
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def _scan_pairs(root: Path) -> list:
    """返回 [(图片绝对路径, 标签绝对路径或 None)]。"""
    return [(img, _find_label(img, root)) for img in _iter_images(root)]


def _has_boxes(label_path) -> bool:
    try:
        if label_path is None or not label_path.is_file():
            return False
        return bool(label_path.read_text(encoding="utf-8", errors="replace").strip())
    except OSError:
        return False


# ── 质量判定 ──
def _quality_check(image: Image.Image, cfg: dict) -> tuple:
    """返回 (是否保留, 命中的规则, 原因, 统计)。"""
    w, h = image.size
    stats = {"width": w, "height": h}

    if min(w, h) < cfg["min_size"]:
        return False, "size_too_small", f"尺寸过小 {w}x{h} < {cfg['min_size']}", stats

    gray = image.convert("L")
    stat = ImageStat.Stat(gray)
    mean, stddev = stat.mean[0], stat.stddev[0]
    stats["brightness"] = round(mean, 2)
    stats["contrast"] = round(stddev, 2)
    if mean < cfg["min_brightness"]:
        return False, "too_dark", f"画面过暗 亮度均值 {mean:.1f} < {cfg['min_brightness']}", stats
    if mean > cfg["max_brightness"]:
        return False, "too_bright", f"画面过亮 亮度均值 {mean:.1f} > {cfg['max_brightness']}", stats
    if stddev < cfg["min_contrast"]:
        return False, "low_contrast", f"信息量过低 灰度标准差 {stddev:.1f} < {cfg['min_contrast']}", stats

    edges = ImageStat.Stat(gray.filter(ImageFilter.FIND_EDGES)).mean[0]
    stats["edge_score"] = round(edges, 2)
    if edges < cfg["min_edge"]:
        return False, "blur", f"画面模糊 边缘强度 {edges:.1f} < {cfg['min_edge']}", stats

    return True, "", "", stats


def _label_warnings(label_path, w: int, h: int) -> list:
    """标签只做体检，不改图；越界/零宽高只告警。"""
    if label_path is None:
        return []
    issues = []
    try:
        text = label_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return issues
    for idx, line in enumerate(text.splitlines(), 1):
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 5:
            issues.append(f"第 {idx} 行字段数={len(parts)}")
            continue
        try:
            cid = int(float(parts[0]))
            x, y, bw, bh = (float(v) for v in parts[1:])
        except ValueError:
            issues.append(f"第 {idx} 行无法解析")
            continue
        if cid < 0:
            issues.append(f"第 {idx} 行类别 id 为负: {cid}")
        if not (0 <= x <= 1 and 0 <= y <= 1):
            issues.append(f"第 {idx} 行中心点越界: {x},{y}")
        if bw <= 0 or bh <= 0:
            issues.append(f"第 {idx} 行宽高非正: {bw},{bh}")
        elif bw * w < 1 or bh * h < 1:
            issues.append(f"第 {idx} 行框小于 1 像素")
    return issues


# ── 剔除：移动而非删除 ──
def _unique_dst(dst: Path) -> Path:
    if not dst.exists():
        return dst
    n = 1
    while True:
        cand = dst.with_name(f"{dst.stem}__{n}{dst.suffix}")
        if not cand.exists():
            return cand
        n += 1


def _move_to_excluded(img: Path, lbl, work: Path, rule: str, restore_items: list) -> Path:
    ex_img_dir = work / EXCLUDED_DIR / REJECTED_SUBDIR / "images"
    ex_lbl_dir = work / EXCLUDED_DIR / REJECTED_SUBDIR / "labels"
    ex_img_dir.mkdir(parents=True, exist_ok=True)
    ex_lbl_dir.mkdir(parents=True, exist_ok=True)

    dst_img = _unique_dst(ex_img_dir / img.name)
    os.replace(img, dst_img)
    rel_img = str(img.relative_to(work)) if img.is_relative_to(work) else img.name

    rel_lbl = ""
    if lbl is not None and lbl.is_file():
        dst_lbl = _unique_dst(ex_lbl_dir / f"{dst_img.stem}.txt")
        os.replace(lbl, dst_lbl)
        rel_lbl = str(lbl.relative_to(work)) if lbl.is_relative_to(work) else f"labels/{lbl.name}"

    restore_items.append({"stem": dst_img.stem, "from": rel_img, "label_from": rel_lbl,
                          "rule": rule, "at": _now_iso()})
    return dst_img


def _load_restore(work: Path) -> dict:
    data = _read_json(work / EXCLUDED_DIR / RESTORE_FILE, {"version": 1, "items": []})
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return {"version": 1, "items": []}
    return data


# ── 主流程 ──
def _build_cfg(kwargs) -> dict:
    cfg = {
        "min_size": int(_as_float(kwargs.get("min_size"), 64)),
        "min_brightness": _as_float(kwargs.get("min_brightness"), 35.0),
        "max_brightness": _as_float(kwargs.get("max_brightness"), 215.0),
        # 默认阈值放宽：edge 3~6 多为「边缘少但清晰」的正常图（如平滑表面、干净背景），
        # 不应判模糊；contrast 12~20 同理。宁可少量真模糊图混入，也不误杀可用数据。
        "min_contrast": _as_float(kwargs.get("min_contrast"), 12.0),
        "min_edge": _as_float(kwargs.get("min_edge"), 3.0),
        "dedupe": _as_bool(kwargs.get("dedupe"), True),
        "normalize_exif": _as_bool(kwargs.get("normalize_exif"), True),
    }
    cfg["min_size"] = max(16, min(cfg["min_size"], 4096))
    return cfg


def _count_states(pairs: list) -> dict:
    labeled = empty = unlabeled = 0
    for _, lbl in pairs:
        if lbl is None:
            unlabeled += 1
        elif _has_boxes(lbl):
            labeled += 1
        else:
            empty += 1
    return {"labeled": labeled, "empty": empty, "unlabeled": unlabeled}


def _mode_check(kwargs) -> dict:
    entry, src = _resolve_dataset(kwargs.get("dataset"))
    cfg = _build_cfg(kwargs)
    pairs = _scan_pairs(src)
    if not pairs:
        raise _CfgError("数据集里没有找到图片文件")

    states = _count_states(pairs)
    rejected, warnings, seen = [], [], {}
    for img, lbl in pairs:
        try:
            with Image.open(img) as raw:
                image = ImageOps.exif_transpose(raw) if cfg["normalize_exif"] else raw
                if image.mode not in ("RGB", "L"):
                    image = image.convert("RGB")
                image.load()
            ok, rule, reason, stats = _quality_check(image, cfg)
            if ok and cfg["dedupe"]:
                digest = hashlib.sha256(img.read_bytes()).hexdigest()
                dup = seen.get(digest)
                if dup:
                    ok, rule, reason = False, "duplicate", f"与 {dup} 内容完全一致"
                else:
                    seen[digest] = img.name
            if not ok:
                rejected.append({"stem": img.stem, "file": img.name, "rule": rule,
                                 "reason": reason, "stats": stats})
                continue
            for issue in _label_warnings(lbl, stats.get("width", 0), stats.get("height", 0))[:3]:
                warnings.append({"stem": img.stem, "type": "label_issue", "detail": issue})
        except Exception as exc:  # noqa: BLE001 - 单张异常不影响整批
            rejected.append({"stem": img.stem, "file": img.name, "rule": "unreadable",
                             "reason": f"读取失败: {exc}", "stats": {}})

    report = {"mode": "check", "dataset": entry.get("id"), "data_path": str(src),
              "rules": cfg, "states": states, "total": len(pairs),
              "would_keep": len(pairs) - len(rejected), "would_reject": len(rejected),
              "rejected": rejected, "warnings": warnings[:200],
              "generated_at": _now_iso()}
    report_path = _out_dir("reports") / f"clean_check_{entry.get('id') or src.name}_{_stamp()}.json"
    _write_json(report_path, report)

    by_rule = {}
    for item in rejected:
        by_rule[item["rule"]] = by_rule.get(item["rule"], 0) + 1
    detail = "、".join(f"{k} {v} 张" for k, v in sorted(by_rule.items())) or "无命中"
    msg = (f"预检完成：共 {len(pairs)} 张（有标签 {states['labeled']}、空标签 {states['empty']}、"
           f"无标签 {states['unlabeled']}），按当前规则将剔除 {len(rejected)} 张（{detail}）。"
           f"未改动任何文件。")

    return {"status": "success",
            "message": msg,
            "output_format": "text",
            "data": {"text": msg,
                     "dataset_id": entry.get("id"), "data_path": str(src),
                     "report_path": str(report_path), "total": len(pairs),
                     "would_keep": len(pairs) - len(rejected), "would_reject": len(rejected),
                     "states": states, "by_rule": by_rule}}


def _mode_clean(kwargs) -> dict:
    entry, src = _resolve_dataset(kwargs.get("dataset"))
    cfg = _build_cfg(kwargs)
    work_entry, work = _ensure_work_copy(entry, src)

    pairs = _scan_pairs(work)
    if not pairs:
        raise _CfgError("副本里没有找到图片文件")

    states = _count_states(pairs)
    restore = _load_restore(work)
    keep, rejected, warnings, seen, errors = [], [], [], {}, []
    pending_writes = 0

    for img, lbl in pairs:
        try:
            with Image.open(img) as raw:
                has_rotation = False
                if cfg["normalize_exif"]:
                    orient = raw.getexif().get(274, 1) if hasattr(raw, "getexif") else 1
                    has_rotation = orient not in (None, 1)
                    image = ImageOps.exif_transpose(raw) if has_rotation else raw
                else:
                    image = raw
                if image.mode not in ("RGB", "L"):
                    image = image.convert("RGB")
                image.load()

                ok, rule, reason, stats = _quality_check(image, cfg)
                if ok and cfg["dedupe"]:
                    digest = hashlib.sha256(img.read_bytes()).hexdigest()
                    dup = seen.get(digest)
                    if dup:
                        ok, rule, reason = False, "duplicate", f"与 {dup} 内容完全一致"
                    else:
                        seen[digest] = img.name

                if ok:
                    # EXIF 旋转需要真正写盘时才重编码；否则一个字节都不动
                    if has_rotation:
                        with Image.open(img) as fix_src:
                            fixed = ImageOps.exif_transpose(fix_src)
                            if fixed.mode != "RGB":
                                fixed = fixed.convert("RGB")
                            fixed.save(img, format="JPEG", quality=95)
                    keep.append(img)
                    for issue in _label_warnings(lbl, stats.get("width", 0), stats.get("height", 0))[:3]:
                        warnings.append({"stem": img.stem, "type": "label_issue", "detail": issue})
                    continue

                excluded_path = _move_to_excluded(img, lbl, work, rule, restore["items"])
                rejected.append({"stem": img.stem, "rule": rule, "reason": reason,
                                 "stats": stats, "path": str(excluded_path.resolve())})
                pending_writes += 1
                if pending_writes >= 25:
                    _write_json(work / EXCLUDED_DIR / RESTORE_FILE, restore)
                    pending_writes = 0
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).lower()
            decode_failed = (
                type(exc).__name__ in ("UnidentifiedImageError", "TruncatedFileError")
                or "truncated" in msg
                or "cannot identify image" in msg
                or "broken data stream" in msg
            )
            if decode_failed:
                rejected.append({"stem": img.stem, "rule": "unreadable",
                                 "reason": f"图片无法解码: {exc}", "stats": {}})
                try:
                    excluded_path = _move_to_excluded(img, lbl, work, "unreadable", restore["items"])
                    rejected[-1]["path"] = str(excluded_path.resolve())
                except OSError as mv_err:
                    errors.append({"stem": img.stem, "error": f"移出失败: {mv_err}"})
            else:
                # 读取/处理异常（文件占用、权限、代码问题）不等于图片不合格：
                # 保留原文件，只记录，避免把好数据挪走
                errors.append({"stem": img.stem, "error": str(exc)[:200]})

    _write_json(work / EXCLUDED_DIR / RESTORE_FILE, restore)

    report = {"mode": "clean", "dataset": work_entry.get("id"), "data_path": str(work),
              "source_id": entry.get("id"), "rules": cfg, "states": states,
              "total": len(pairs), "kept": len(keep), "rejected": len(rejected),
              "rejected_items": rejected, "errors": errors,
              "warnings": warnings[:500],
              "generated_at": _now_iso()}
    report_path = work / REPORTS_DIR / "clean_report.json"
    _write_json(report_path, report)

    if not keep:
        return {"status": "failed",
                "message": f"全部 {len(pairs)} 张图片均未通过清洗，详见 {report_path}",
                "output_format": "text",
                "data": {"dataset_id": work_entry.get("id"), "report_path": str(report_path),
                         "total": len(pairs), "kept": 0, "rejected": len(rejected)}}

    by_rule = {}
    for item in rejected:
        by_rule[item["rule"]] = by_rule.get(item["rule"], 0) + 1
    detail = "、".join(f"{k} {v} 张" for k, v in sorted(by_rule.items())) or "无"

    return {"status": "success",
            "message": (f"清洗完成：{len(pairs)} 张输入，保留 {len(keep)} 张，剔除 {len(rejected)} 张（{detail}）。"
                        f"剔除文件在 {EXCLUDED_DIR}/{REJECTED_SUBDIR}/，可用 mode=restore 还原。"
                        + (f" 另有 {len(errors)} 张处理异常、已保留原文件。" if errors else "")),
            "output_format": "image",
            "data": {
                # 预览优先展示「被剔除的图」，让用户能直观确认清洗是否合理；
                # 无剔除时回退展示第一张保留图。
                "image_path": (rejected[0]["path"] if rejected and rejected[0].get("path")
                               else str(keep[0].resolve())),
                "rejected_image_paths": [r["path"] for r in rejected if r.get("path")][:20],
                "dataset_id": work_entry.get("id"),
                "data_path": str(work.resolve()),
                "report_path": str(report_path.resolve()),
                "excluded_path": str((work / EXCLUDED_DIR / REJECTED_SUBDIR).resolve()),
                "total": len(pairs), "kept": len(keep), "rejected": len(rejected),
                "errors": errors[:20],
                "states": states, "by_rule": by_rule,
                "label_count": sum(1 for img in keep if _find_label(img, work))}}


def _mode_restore(kwargs) -> dict:
    entry, src = _resolve_dataset(kwargs.get("dataset"))
    work_entry, work = _ensure_work_copy(entry, src)
    restore = _load_restore(work)
    items = restore.get("items") or []
    if not items:
        return {"status": "failed", "message": "没有可还原的记录（restore.json 为空）",
                "output_format": "text", "data": {}}

    restored, skipped = 0, []
    remaining = []
    for item in items:
        rel_img = str(item.get("from") or "")
        rel_lbl = str(item.get("label_from") or "")
        ex_img = work / EXCLUDED_DIR / REJECTED_SUBDIR / "images" / Path(rel_img).name
        ex_lbl = work / EXCLUDED_DIR / REJECTED_SUBDIR / "labels" / Path(rel_lbl).name if rel_lbl else None
        if not ex_img.is_file():
            skipped.append({"stem": item.get("stem"), "reason": "原图已不在隔离目录"})
            continue
        dst_img = work / rel_img
        if dst_img.exists():
            skipped.append({"stem": item.get("stem"), "reason": "目标位置已被占用"})
            remaining.append(item)
            continue
        dst_img.parent.mkdir(parents=True, exist_ok=True)
        os.replace(ex_img, dst_img)
        if ex_lbl is not None and ex_lbl.is_file():
            dst_lbl = work / rel_lbl
            dst_lbl.parent.mkdir(parents=True, exist_ok=True)
            os.replace(ex_lbl, dst_lbl)
        restored += 1

    _write_json(work / EXCLUDED_DIR / RESTORE_FILE, {"version": 1, "items": remaining})

    msg = f"还原完成：{restored} 张已移回，{len(skipped)} 张跳过"
    return {"status": "success" if restored else "failed",
            "message": msg,
            "output_format": "text",
            "data": {"text": msg, "dataset_id": work_entry.get("id"), "restored": restored,
                     "skipped": skipped[:50], "remaining": len(remaining)}}


def execute(**kwargs) -> dict[str, Any]:
    try:
        mode = str(kwargs.get("mode") or "clean").strip().lower()
        if mode in ("check", "dry_run", "dryrun", "preview"):
            return _mode_check(kwargs)
        if mode == "clean":
            return _mode_clean(kwargs)
        if mode == "restore":
            return _mode_restore(kwargs)
        return {"status": "failed", "message": f"未知模式: {mode}（可选 check / clean / restore）",
                "output_format": "text", "data": {}}
    except _CfgError as exc:
        return {"status": "failed", "message": str(exc), "output_format": "text", "data": {}}
    except Exception as exc:  # noqa: BLE001 - 工具边界必须兜住所有异常
        return {"status": "failed", "message": f"执行异常: {exc}", "output_format": "text", "data": {}}
