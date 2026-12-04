#!/usr/bin/env python3
"""从 logs/yolo格式蘑菇力 抽取轻量 YOLO 子集，输出 logs/yolo蘑菇轻量版。

只保留 YOLO 标准结构（images/*.jpg + labels/*.txt + 一个 data.yaml），
COCO json、labels.cache 等混杂文件一律不复制。

选择策略：按"每图主类别"分层，各类别轮转抽取，保证 22 类覆盖均衡。

用法：
  python scripts/build_yolo_lite_subset.py                 # 默认 400/100/100
  python scripts/build_yolo_lite_subset.py --inspect       # 只看分布，不落盘
  python scripts/build_yolo_lite_subset.py --train 300 --val 75 --test 75 --force
"""
from __future__ import annotations

import argparse
import random
import shutil
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "logs" / "yolo格式蘑菇力"
DST = ROOT / "logs" / "yolo蘑菇轻量版"

IMG_EXTS = {".jpg", ".jpeg", ".png"}
SPLITS = ("train", "valid", "test")

NAMES = [
    "Mushroom", "Agaricus_bisporus", "Agaricus_blazei", "Agrocybe_aegerita",
    "Armillaria_mellea", "Auricularia_auricula", "Boletus", "Cantharellus_cibarius",
    "Clitocybe_maxima", "Collybia_albuminosa", "Coprinus_comatus", "Cordyceps_militaris",
    "Dictyophora_indusiata", "Flammulina_velutiper", "Hericium_erinaceus",
    "Hypsizygus_marmoreus", "Lentinus_edodes", "Morchella_esculenta",
    "Pleurotus_citrinopileatus", "Pleurotus_cystidiosus", "Pleurotus_eryngii",
    "Pleurotus_ostreatus",
]

# 中文拼音，与 NAMES 一一对应；写 yaml 时拼成 "Mushroom (Mo gu)"
PINYIN = [
    "Mo gu", "Shuang bao gu", "Huo yan gu", "Ou zhou tian bing gu",
    "Feng chao ru gu", "Mu er", "Niu gan jun shu", "Huang you jun",
    "Da bai mo", "Bai bing gu", "Gui bi ke", "Jun chong cao",
    "Zhu sheng", "Jin zhen gu", "Hou tou gu", "Bai yu gu",
    "Xiang gu", "Yang du jun", "Ning meng xiu zhen gu", "You nang ce er",
    "Chang gen ce er", "Ping gu",
]
NC = len(NAMES)
assert len(PINYIN) == NC, "PINYIN 与 NAMES 数量不一致"


def clean_label(path: Path) -> tuple[list[str], list[int]]:
    """返回 (合法行, 类别列表)。过滤越界/坏格式行。"""
    lines, classes = [], []
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = raw.split()
        if len(parts) < 5:
            continue
        try:
            c = int(float(parts[0]))
            cx, cy, w, h = (float(v) for v in parts[1:5])
        except ValueError:
            continue
        if not (0 <= c < NC) or not (0 < w <= 1 and 0 < h <= 1):
            continue
        if not (0 <= cx <= 1 and 0 <= cy <= 1):
            continue
        lines.append(f"{c} {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}\n")
        classes.append(c)
    return lines, classes


def collect(split: str):
    """收集该 split 的可用样本 (图片, 标注行, 类别列表)。"""
    img_dir, lbl_dir = SRC / split / "images", SRC / split / "labels"
    samples, dropped_orphan, dropped_bad = [], 0, 0
    for img in sorted(img_dir.iterdir()):
        if not img.is_file() or img.suffix.lower() not in IMG_EXTS:
            continue
        lbl = lbl_dir / (img.stem + ".txt")
        if not lbl.is_file():
            dropped_orphan += 1
            continue
        lines, classes = clean_label(lbl)
        if not lines:
            dropped_bad += 1
            continue
        samples.append((img, lines, classes))
    seen = {s[0].stem for s in samples}
    extra_labels = sum(1 for p in lbl_dir.glob("*.txt") if p.stem not in seen)
    print(f"[{split}] 可用 {len(samples)}，缺标图片 {dropped_orphan}，空/坏标 {dropped_bad}，"
          f"无图孤立标注 {extra_labels}")
    return samples


def stratified_select(samples, limit: int, rng: random.Random, per_class: int = 0):
    """按主类别轮转抽样，尽量覆盖全部类别。

    per_class > 0 时改为"每类最多 per_class 张"，忽略 limit。
    """
    buckets: dict[int, list] = defaultdict(list)
    for s in samples:
        buckets[Counter(s[2]).most_common(1)[0][0]].append(s)

    for b in buckets.values():
        rng.shuffle(b)
    order = sorted(buckets, key=lambda c: len(buckets[c]))  # 稀有类先排队

    if per_class > 0:
        return [s for c in order for s in buckets[c][:per_class]]

    picked: list = []
    cursor = {c: 0 for c in order}
    while len(picked) < limit:
        advanced = False
        for c in order:
            if len(picked) >= limit:
                break
            i = cursor[c]
            if i < len(buckets[c]):
                picked.append(buckets[c][i])
                cursor[c] = i + 1
                advanced = True
        if not advanced:
            break
    return picked


def write_split(name: str, picked, dst_root: Path) -> Counter:
    img_out = dst_root / name / "images"
    lbl_out = dst_root / name / "labels"
    img_out.mkdir(parents=True, exist_ok=True)
    lbl_out.mkdir(parents=True, exist_ok=True)

    cls_counter: Counter = Counter()
    for img, lines, classes in picked:
        shutil.copy2(img, img_out / img.name)
        (lbl_out / (img.stem + ".txt")).write_text("".join(lines), encoding="utf-8")
        cls_counter.update(classes)
    return cls_counter


def write_yaml(dst: Path) -> None:
    """写 data.yaml。path 用绝对路径：ultralytics 对相对 path/相对 yaml 路径的解析
    会落到 datasets_dir，容易踩坑。"""
    yaml = (
        "# 蘑菇数据集（轻量测试版）\n"
        "# path 为绝对路径，目录移动后请重新生成本文件\n"
        f"path: {dst.resolve().as_posix()}\n"
        "train: train/images\n"
        "val: valid/images\n"
        "test: test/images\n"
        f"nc: {NC}\n"
        "names:\n" + "".join(f"  {i}: {n} ({PINYIN[i]})\n" for i, n in enumerate(NAMES))
    )
    (dst / "data.yaml").write_text(yaml, encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--train", type=int, default=400)
    ap.add_argument("--val", type=int, default=100)
    ap.add_argument("--test", type=int, default=100)
    ap.add_argument("--per-class", type=int, default=0,
                    help="train 每类最多 N 张，设置后忽略 --train")
    ap.add_argument("--per-class-eval", type=int, default=0,
                    help="valid/test 每类最多 N 张，默认 max(2, --per-class // 3)")
    ap.add_argument("--dst", default=str(DST), help="输出目录")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--inspect", action="store_true", help="只打印分布，不写文件")
    ap.add_argument("--force", action="store_true", help="输出目录已存在时先清空重建")
    args = ap.parse_args()

    if not SRC.is_dir():
        raise SystemExit(f"[FAIL] 源数据集不存在: {SRC}")

    dst = Path(args.dst)
    rng = random.Random(args.seed)
    limits = {"train": args.train, "valid": args.val, "test": args.test}

    pools = {s: collect(s) for s in SPLITS}
    pc = {"train": args.per_class, "valid": 0, "test": 0}
    if args.per_class > 0:
        ev = args.per_class_eval or max(2, args.per_class // 3)
        pc["valid"] = pc["test"] = ev
    picked = {s: stratified_select(pools[s], limits[s], rng, pc[s]) for s in SPLITS}

    print("\n各类别实例数（选后）：")
    print(f"{'id':>3} {'class':<28} {'train':>6} {'valid':>6} {'test':>6}")
    total = Counter()
    stats = {}
    for s in SPLITS:
        stats[s] = Counter(c for _, _, cls in picked[s] for c in cls)
        total.update(stats[s])
    for i, n in enumerate(NAMES):
        print(f"{i:>3} {n:<28} {stats['train'][i]:>6} {stats['valid'][i]:>6} {stats['test'][i]:>6}")
    covered = sum(1 for i in range(NC) if total[i] > 0)
    print(f"\n图片数: train={len(picked['train'])} valid={len(picked['valid'])} "
          f"test={len(picked['test'])} | 类别覆盖 {covered}/{NC} "
          f"| 框总数 {sum(total.values())}")

    if args.inspect:
        print("\n[inspect] 未写文件")
        return

    if dst.exists():
        if not args.force:
            raise SystemExit(f"[FAIL] 输出目录已存在: {dst}，用 --force 覆盖")
        try:
            shutil.rmtree(dst)
        except OSError as e:
            raise SystemExit(f"[FAIL] 清空 {dst} 失败({type(e).__name__}: {e})，请手动删除后重跑")

    for s in SPLITS:
        write_split(s, picked[s], dst)

    write_yaml(dst)
    print(f"\n[OK] 已生成: {dst}")
    print(f"     用法: yolo detect train data={dst / 'data.yaml'} model=yolo11n.pt")


if __name__ == "__main__":
    main()
