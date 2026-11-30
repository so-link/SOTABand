#!/usr/bin/env python3
"""把 YOLO 数据集的图像/标注成对重命名为可读的规范名。

命名格式（默认）: {split}-c{主类id:02d}-{序号:04d}
  例: train-c16-0001.jpg / train-c16-0001.txt
主类 = 该图标注中实例数最多的类别；无标注图标记为 cxx（如 test-cxx-0003）。

用法:
  python scripts/rename_yolo_dataset.py --dataset logs/yolo蘑菇轻量版 --dry-run
  python scripts/rename_yolo_dataset.py --dataset logs/yolo蘑菇轻量版 logs/yolo蘑菇轻量版-15
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from pathlib import Path

IMG_EXTS = {".jpg", ".jpeg", ".png"}
SPLITS = ("train", "valid", "test")


def primary_class(label: Path):
    if not label.is_file():
        return "xx"
    counts = Counter()
    for raw in label.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = raw.split()
        if len(parts) >= 5:
            try:
                counts[int(float(parts[0]))] += 1
            except ValueError:
                continue
    return f"{counts.most_common(1)[0][0]:02d}" if counts else "xx"


def rename_split(split_dir: Path, split: str, dry_run: bool) -> tuple[int, list[str]]:
    img_dir, lbl_dir = split_dir / "images", split_dir / "labels"
    if not img_dir.is_dir():
        return 0, []

    # 先算出全部改名计划，确认无冲突再落地，避免改名到一半失败
    # 序号按类内连续编号，便于按文件名数出某类有多少张
    plan, problems, seq = [], [], defaultdict(int)
    for img in sorted(img_dir.iterdir()):
        if not img.is_file() or img.suffix.lower() not in IMG_EXTS:
            continue
        cls = primary_class(lbl_dir / (img.stem + ".txt"))
        seq[cls] += 1
        new_stem = f"{split}-c{cls}-{seq[cls]:04d}"
        if new_stem == img.stem:
            continue
        new_img = img.with_name(new_stem + img.suffix)
        new_lbl = lbl_dir / (new_stem + ".txt")
        if new_img.exists() or new_lbl.exists():
            problems.append(f"目标已存在，跳过: {new_img.name}")
            continue
        plan.append((img, new_img, lbl_dir / (img.stem + ".txt"), new_lbl))

    if dry_run:
        for old, new, _, _ in plan[:5]:
            print(f"  [dry] {old.name} -> {new.name}")
        if len(plan) > 5:
            print(f"  [dry] ... 共 {len(plan)} 组")
        return len(plan), problems

    done = 0
    for old_img, new_img, old_lbl, new_lbl in plan:
        old_img.rename(new_img)
        if old_lbl.is_file():
            old_lbl.rename(new_lbl)
        done += 1
    return done, problems


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", nargs="+", required=True, help="数据集根目录（可多个）")
    ap.add_argument("--dry-run", action="store_true", help="只打印改名计划")
    args = ap.parse_args()

    for ds in args.dataset:
        root = Path(ds)
        if not root.is_dir():
            print(f"[SKIP] 不存在: {root}")
            continue
        print(f"[{root.name}]")
        total = 0
        for split in SPLITS:
            n, problems = rename_split(root / split, split, args.dry_run)
            total += n
            print(f"  {split}: 改名 {n} 组")
            for p in problems:
                print(f"    [!] {p}")
        print(f"  合计 {total} 组{'（dry-run）' if args.dry_run else ''}\n")


if __name__ == "__main__":
    main()
