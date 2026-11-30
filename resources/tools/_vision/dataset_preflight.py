"""数据集体检：只读，不移动、不删除、不改标签。

- dataset-prepare 在动文件之前调用，strict=False：能由「重新划分」修好的问题记为 warn；
- yolo-train 在提交训练任务之前调用，strict=True：任何会导致训练结果不可信的问题都算 block。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

IMG_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif", ".webp"}
SPLIT_DIRS = ("train", "valid", "val", "test")
MAX_SAMPLES = 20


def _shallow_images(d: Path) -> list:
    if not d.is_dir():
        return []
    try:
        return sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() in IMG_EXTS)
    except OSError:
        return []


def iter_images(root: Path) -> list:
    """按 平铺 / images+labels / train|valid|test 三种形态取图，跳过 _ 开头目录。"""
    imgs = _shallow_images(root)
    if imgs:
        return imgs
    imgs = _shallow_images(root / "images")
    if imgs:
        return imgs
    split_imgs = []
    for name in SPLIT_DIRS:
        split_imgs.extend(_shallow_images(root / name / "images"))
    if split_imgs:
        return sorted(split_imgs)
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
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def find_label(img: Path, root: Path):
    """与官方布局一致地找标签；不限制必须在 root 内，兼容 yaml 指向外部目录。"""
    stem = img.stem
    for c in (img.with_suffix(".txt"),
              img.parent / "labels" / f"{stem}.txt",
              img.parent.parent / "labels" / f"{stem}.txt",
              root / "labels" / f"{stem}.txt",
              root / f"{stem}.txt"):
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def _yaml_files(root: Path) -> list:
    files = [root / "data.yaml", root / "dataset.yaml"]
    files += sorted(root.glob("*.yaml")) + sorted(root.glob("*.yml"))
    seen, out = set(), []
    for f in files:
        key = str(f.resolve()).lower() if f.exists() else str(f).lower()
        if key in seen or not f.is_file():
            continue
        seen.add(key)
        out.append(f)
    return out


def read_yaml(root: Path) -> tuple:
    try:
        import yaml
    except ImportError:
        return {}, None, "PyYAML 未安装"
    for f in _yaml_files(root):
        try:
            cfg = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except Exception as exc:  # noqa: BLE001
            return {}, f, f"yaml 解析失败: {str(exc)[:120]}"
        if isinstance(cfg, dict) and (cfg.get("names") or cfg.get("train") or cfg.get("val")):
            return cfg, f, ""
    return {}, None, ""


def read_names(root: Path) -> dict:
    cfg, _f, _err = read_yaml(root)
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
    return out


def _label_rows(lbl: Path) -> tuple:
    """返回 (rows, bad, err)。rows 为 [(cid, x, y, w, h)]。"""
    try:
        text = lbl.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [], 0, f"标签读取失败: {exc}"
    rows, bad = [], 0
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 5:
            bad += 1
            continue
        try:
            cid = int(float(parts[0]))
            vals = [float(x) for x in parts[1:]]
        except ValueError:
            bad += 1
            continue
        if cid < 0 or any(v < 0 or v > 1 for v in vals) or vals[2] <= 0 or vals[3] <= 0:
            bad += 1
            continue
        rows.append((cid, vals[0], vals[1], vals[2], vals[3]))
    return rows, bad, ""


def _image_problem(img: Path):
    try:
        if img.stat().st_size == 0:
            return "0 字节"
    except OSError as exc:
        return f"无法访问: {exc}"
    try:
        from PIL import Image
    except ImportError:
        return ""
    try:
        with Image.open(img) as im:
            im.size
    except Exception as exc:  # noqa: BLE001
        return f"无法解码: {str(exc)[:60]}"
    return ""


def _split_of(p: Path, root: Path) -> str:
    rel = p.relative_to(root).parts
    return rel[0] if rel and rel[0] in SPLIT_DIRS else ""


def _cache_files(root: Path) -> list:
    out = []
    for pat in ("*.cache", "labels/*.cache"):
        out.extend(sorted(root.glob(pat)))
    for name in SPLIT_DIRS:
        for pat in (f"{name}/*.cache", f"{name}/labels/*.cache", f"{name}/images/*.cache"):
            out.extend(sorted(root.glob(pat)))
    seen, uniq = set(), []
    for f in out:
        k = str(f.resolve()).lower()
        if k not in seen:
            seen.add(k)
            uniq.append(f)
    return uniq


def run_checks(root: Path, strict: bool = True, names: dict | None = None) -> dict:
    """对 root 做只读体检，返回 verdict / issues / stats。"""
    root = Path(root)
    issues = []

    def add(level, code, message, count=0, samples=None):
        issues.append({"level": level, "code": code, "message": message,
                       "count": int(count), "samples": (samples or [])[:MAX_SAMPLES]})

    images = iter_images(root)
    stats = {"data_path": str(root), "images": len(images), "labels": 0,
             "pairs": 0, "unlabeled": 0, "orphan_labels": 0, "boxes": 0,
             "classes": {}, "splits": {}, "names": names or {}}

    if not images:
        add("block", "no_images", "目录里没有找到图片文件")
        return {"verdict": "blocked", "issues": issues, "stats": stats}

    yaml_cfg, yaml_path, yaml_err = read_yaml(root)
    if yaml_err:
        add("block", "yaml_error", yaml_err, 1, [str(yaml_path)])
    elif yaml_path is None:
        add("block" if strict else "info", "yaml_missing",
            "没有找到 data.yaml / dataset.yaml", 0, [])
    else:
        stats["yaml_path"] = str(yaml_path)
        nc = yaml_cfg.get("nc")
        ynames = names if names else read_names(root)
        if not ynames:
            add("block", "names_missing", "data.yaml 里没有 names，无法确定类别表", 0, [])
        elif nc is not None and int(nc) != len(ynames):
            add("block", "nc_mismatch",
                f"nc={nc} 与 names 的 {len(ynames)} 个类别不一致", 0, [])

    label_files = {}
    bad_stems, empty_stems, unreadable = [], [], []
    class_counter = {}
    for img in images:
        lbl = find_label(img, root)
        if lbl is None:
            stats["unlabeled"] += 1
            continue
        label_files[lbl] = img
        rows, bad, err = _label_rows(lbl)
        if err:
            unreadable.append((img.stem, err))
            continue
        if bad:
            bad_stems.append(f"{img.stem}({bad}行)")
        if not rows:
            empty_stems.append(img.stem)
        for cid, *_ in rows:
            class_counter[cid] = class_counter.get(cid, 0) + 1
        stats["pairs"] += 1
        stats["boxes"] += len(rows)

    stats["labels"] = len(label_files)
    stats["classes"] = {str(k): v for k, v in sorted(class_counter.items())}

    if bad_stems:
        add("block" if strict else "warn", "label_invalid",
            f"{len(bad_stems)} 个标签文件有非法行（列数/坐标/类别）", len(bad_stems), bad_stems)
    if unreadable:
        add("block" if strict else "warn", "label_unreadable",
            f"{len(unreadable)} 个标签文件无法读取", len(unreadable),
            [f"{s}: {e}" for s, e in unreadable])
    if empty_stems:
        add("info", "empty_labels",
            f"{len(empty_stems)} 张图的标签为空（按背景图处理）", len(empty_stems), empty_stems)
    if stats["unlabeled"]:
        ratio = stats["unlabeled"] / len(images)
        add("warn" if ratio >= 0.5 else "info", "unlabeled",
            f"{stats['unlabeled']} 张图没有标签（占 {ratio:.0%}）",
            stats["unlabeled"], [])

    used = sorted(class_counter)
    known = names if names else read_names(root)
    if known and used:
        # 有类别表时只要求 id 在表内；某个类别没有实例是正常情况（尤其 0 类），
        # 不能因为标签里没出现 id 0 就判成"不连续"。
        oor = [i for i in used if i not in known]
        if oor:
            add("block", "class_id_oor",
                f"标签用了 names 里没有的类别 id：{oor}", len(oor), [str(i) for i in oor])
        absent = [i for i in sorted(known) if i not in class_counter]
        if absent:
            add("info", "class_without_instances",
                f"有 {len(absent)} 个类别在数据集中没有实例", len(absent),
                [f"{i}:{known[i]}" for i in absent])
    elif used and used != list(range(len(used))):
        # 没有类别表时只能靠标签反推 nc，此时 id 必须连续
        add("block", "class_ids_noncontiguous",
            f"标签里的类别 id 不连续：{used}，且没有 names 可参照", len(used),
            [str(i) for i in used])
    if names:
        stats["names"] = names

    # 孤儿标签：有 txt 没图
    orphans = []
    for lbl in root.rglob("*.txt"):
        rel_parts = lbl.relative_to(root).parts
        if any(part.startswith("_") for part in rel_parts):
            continue
        if lbl in label_files or lbl.name.lower() in ("classes.txt",):
            continue
        orphans.append(lbl.relative_to(root).as_posix())
    if orphans:
        add("block" if strict else "warn", "orphan_labels",
            f"{len(orphans)} 个标签文件没有对应图片", len(orphans), orphans)

    # 子集结构
    subsets = {}
    for name in SPLIT_DIRS:
        imgs = _shallow_images(root / name / "images")
        if (root / name).is_dir():
            # 目录可能叫 valid，yaml 与训练端认的是 val，这里统一按 val 记
            key = "val" if name in ("val", "valid") else name
            subsets[key] = subsets.get(key, 0) + len(imgs)
    stats["splits"] = subsets
    if subsets:
        empty = [k for k, v in subsets.items() if v == 0]
        if empty:
            add("block" if strict else "warn", "empty_subset",
                f"子集目录为空：{'、'.join(empty)}", len(empty), empty)
        for key in ("train", "val"):
            if key not in subsets:
                add("block" if strict else "warn", "split_missing",
                    f"缺少 {key} 子集", 1, [key])
        # 跨子集重复：同 stem 或同 inode
        by_stem, by_inode = {}, {}
        for img in images:
            sp = _split_of(img, root)
            if not sp:
                continue
            by_stem.setdefault(img.stem, set()).add(sp)
            try:
                ino = (img.stat().st_dev, img.stat().st_ino)
            except OSError:
                continue
            by_inode.setdefault(ino, set()).add(sp)
        dup_stem = [s for s, v in by_stem.items() if len(v) > 1]
        dup_ino = [k for k, v in by_inode.items() if len(v) > 1]
        if dup_stem:
            add("block", "leak_stem",
                f"{len(dup_stem)} 张图同名出现在多个子集（数据泄漏）", len(dup_stem), dup_stem)
        if dup_ino:
            add("block", "leak_inode",
                f"{len(dup_ino)} 张图以硬链接重复出现在多个子集", len(dup_ino), [])
        # yaml 的 train/val 路径是否真的存在
        if yaml_path is not None and not yaml_err:
            base = root
            for key in ("train", "val"):
                entry = yaml_cfg.get(key)
                if not entry:
                    continue
                first = str(entry).split(",")[0].strip()
                target = (base / first) if not os.path.isabs(first) else Path(first)
                if not target.exists():
                    add("block" if strict else "warn", "yaml_path_missing",
                        f"data.yaml 的 {key} 指向不存在的路径：{first}", 1, [first])

    cache = _cache_files(root)
    if cache:
        add("warn", "stale_cache",
            f"存在 {len(cache)} 个 Ultralytics 缓存文件，移动文件后必须删除",
            len(cache), [p.relative_to(root).as_posix() for p in cache])

    zero = []
    for img in images:
        problem = _image_problem(img)
        if problem:
            zero.append(f"{img.name}: {problem}")
    if zero:
        add("block" if strict else "warn", "image_bad",
            f"{len(zero)} 张图片无法正常读取", len(zero), zero)

    if len(images) < 10:
        add("warn", "too_small",
            f"只有 {len(images)} 张图片，训练指标参考价值有限", len(images), [])

    has_block = any(i["level"] == "block" for i in issues)
    has_warn = any(i["level"] == "warn" for i in issues)
    verdict = "blocked" if has_block else ("warn" if has_warn else "ok")
    return {"verdict": verdict, "issues": issues, "stats": stats,
            "yaml": {"path": str(yaml_path) if yaml_path else "",
                     "nc": yaml_cfg.get("nc"), "keys": [k for k in ("train", "val", "test")
                                                        if yaml_cfg.get(k)]}}


def summary(report: dict) -> str:
    """把体检结果压成一行给 message 用。"""
    issues = report.get("issues") or []
    block = [i for i in issues if i["level"] == "block"]
    warn = [i for i in issues if i["level"] == "warn"]
    if block:
        head = block[0]
        return f"体检不通过：{len(block)} 项阻断，首个为「{head['message']}」"
    if warn:
        return f"体检通过但有 {len(warn)} 项警告"
    return "体检通过"


def dump_report(report: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
