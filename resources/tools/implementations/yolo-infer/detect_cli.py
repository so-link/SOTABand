#!/usr/bin/env python3
"""YOLO11 批量推理标注 CLI —— 由 yolo-infer 工具用 envs/yolo 解释器执行。

契约：
- 命令行参数：--weights / --source / --out / --preview-dir / --conf / --iou / --imgsz / --device / --limit
- stdout：**只输出一行 JSON**（供工具解析），所有日志/warning 走 stderr
- 产物（标准两目录态，可被其他工具直接消费）：
    <out>/images/<name>.jpg      原图
    <out>/labels/<stem>.txt      YOLO 标签（空文件 = 未检出）
    <out>/data.yaml              nc + names
  带框预览图写到 --preview-dir（工作副本内 _previews/ 下，_ 前缀不参与训练扫描）。

独立文件的好处：真实行号 traceback、无 f-string 转义、stdout 不被 ultralytics
warning 污染、可单独调试。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import time
import sys
import traceback
from pathlib import Path

IMG_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}
SKIP_DIRS = {"labels", "_preview", "preview", "runs", "cache"}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def resolve_device(requested: str):
    """auto → 按能力矩阵选设备：有 SASS 用原生 GPU，只有更低 PTX 就 JIT，都没有才 CPU。"""
    requested = (requested or "auto").strip().lower()
    if requested != "auto":
        return requested
    os.environ.setdefault("CUDA_CACHE_MAXSIZE", str(2 * 1024 ** 3))
    try:
        import torch
        import torch.nn as nn
        if not torch.cuda.is_available():
            log("DEVICE: CUDA 不可用，使用 CPU")
            return "cpu"
        cap = torch.cuda.get_device_capability(0)
        arch = f"sm_{cap[0]}{cap[1]}"
        archs = [str(a) for a in torch.cuda.get_arch_list()]
        ptx = []
        for a in archs:
            if a.startswith("compute_"):
                try:
                    ptx.append(int(a.split("_")[1]))
                except ValueError:
                    pass
        target = int(cap[0]) * 10 + int(cap[1])
        if arch not in archs and not any(v <= target for v in ptx):
            log(f"DEVICE: {arch} 既无 SASS 也无兼容 PTX，降级 CPU")
            return "cpu"
        c = nn.Conv2d(3, 8, 3, padding=1).cuda()
        x = torch.randn(2, 3, 32, 32, device="cuda")
        c(x).sum().backward()
        torch.cuda.synchronize()
        log(f"DEVICE: GPU 0 {arch} mode={'native' if arch in archs else 'ptx-jit'}")
        return 0
    except Exception as exc:  # noqa: BLE001
        log(f"DEVICE: GPU 探针失败（{type(exc).__name__}），降级 CPU")
    return "cpu"


def scan_images(root: Path) -> list:
    """三种目录形态定位图片；跳过 _ 开头目录与 labels / preview。"""

    def shallow(d: Path) -> list:
        if not d.is_dir():
            return []
        return sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMG_EXTS)

    imgs = shallow(root)
    if imgs:
        return imgs
    imgs = shallow(root / "images")
    if imgs:
        return imgs

    found = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in IMG_EXTS:
            continue
        parts = p.relative_to(root).parts[:-1]
        if any(x.startswith("_") or x in SKIP_DIRS for x in parts):
            continue
        found.append(p)
    return found


def parse_class_map(raw: str, model_names: dict) -> tuple[dict, dict]:
    """解析 `模型id:目标id:类别名,...`，返回 (id映射, 目标names)。

    - 不传/空 → 映射为空，names 用模型原名称（默认闭环：标完热训练同一模型）
    - 传了 → 模型 class id 改写为目标 id，data.yaml 用目标 names
      例 "0:16:香菇,1:21:平菇" → {0:(16,'香菇'),1:(21,'平菇')}，
      names 保留未映射的模型类，扩展 nc 到最大目标 id+1。
    """
    s = str(raw or "").strip()
    mapping: dict[int, tuple[int, str]] = {}
    if not s or s.lower() in ("默认", "default", "不映射"):
        return mapping, dict(model_names)
    for part in s.replace("，", ",").split(","):
        bits = part.strip().split(":")
        if len(bits) < 2:
            continue
        try:
            src_id = int(bits[0].strip())
            dst_id = int(bits[1].strip())
        except ValueError:
            continue
        name = ":".join(bits[2:]).strip() or str(model_names.get(src_id, f"class_{src_id}"))
        if dst_id < 0:
            continue
        mapping[src_id] = (dst_id, name)

    target_names = dict(model_names)  # 未映射的类保留原名
    for src_id, (dst_id, name) in mapping.items():
        if src_id not in model_names and src_id != dst_id:
            log(f"CLASS_MAP: 模型无 class {src_id}，映射项忽略")
            continue
        target_names[dst_id] = name
        # 映射走的模型类不再占原 id（避免 0:xianggu 与 16:香菇 并存误导）
        if dst_id != src_id:
            target_names.pop(src_id, None)
    return mapping, target_names


def read_names_yaml(root: Path) -> dict:
    """读数据集已有 data.yaml 的 names（工作副本保类别体系用）。"""
    for f in (root / "data.yaml", root / "dataset.yaml"):
        if not f.is_file():
            continue
        try:
            import yaml
            cfg = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            names = cfg.get("names")
            if isinstance(names, dict):
                return {int(k): str(v) for k, v in names.items()}
            if isinstance(names, list):
                return {i: str(v) for i, v in enumerate(names)}
        except Exception:
            pass
    return {}


def write_data_yaml(out: Path, names: dict) -> None:
    lines = [f'path: {json.dumps(str(out.resolve()), ensure_ascii=False)}']
    if names:
        lines.append(f"nc: {len(names)}")
        lines.append("names:")
        for k, v in sorted(names.items()):
            lines.append(f"  {k}: {json.dumps(str(v), ensure_ascii=False)}")
    (out / "data.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--weights", required=True, help=".pt 权重绝对路径")
    ap.add_argument("--source", required=True, help="图片数据集目录")
    ap.add_argument("--out", required=True, help="产出数据集目录（images/labels/data.yaml）")
    ap.add_argument("--preview-dir", default="", help="带框预览图目录（数据集之外，可选）")
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--iou", type=float, default=0.45)
    ap.add_argument("--imgsz", type=int, default=416)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--class-map", default="",
                    help="可选类别映射：模型id:目标id:类别名,... 如 0:16:香菇,1:21:平菇。"
                         "不传则用模型自身类别（标完热训练同一模型的默认闭环）")
    ap.add_argument("--relabel", default="missing", choices=("missing", "all"),
                    help="missing=只推没有标签的图（空标签文件视为已完成）；all=全部重推，旧标签备份")
    ap.add_argument("--result", default="", help="结构化结果 JSON 的写出路径")
    ap.add_argument("--run-id", default="", help="本轮推理标识；写进 progress.json 供任务卡校验")
    args = ap.parse_args()

    result_path = Path(args.result) if args.result else None
    progress_path = Path(args.out) / "progress.json"
    run_id = args.run_id
    started = time.time()

    def write_json(path: Path, obj: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    class_map: dict = {}  # 所有分支都初始化，避免 names 从 yaml 读时未赋值
    result = {"ok": 0, "fail": 0, "boxes": 0, "empty": 0,
              "failures": [], "preview": "", "nc": 0, "class_map_applied": False,
              "relabel": "", "backup_dir": ""}

    try:
        from ultralytics import YOLO
        from PIL import Image, ImageDraw

        # ultralytics 所有输出重定向到 stderr，保证 stdout 只有最终 JSON
        with contextlib.redirect_stdout(sys.stderr), contextlib.redirect_stderr(sys.stderr):
            dev = resolve_device(args.device)
            log(f"DEVICE: {dev}")

            model = YOLO(args.weights)
            names = {}
            raw_names = getattr(model, "names", None) or {}
            if isinstance(raw_names, dict):
                names = {int(k): str(v) for k, v in raw_names.items()}
            elif isinstance(raw_names, list):
                names = {i: str(v) for i, v in enumerate(raw_names)}

            # 类别映射（可选）：模型 id → 用户目标 id + 名称
            # names 优先取工作副本已有的 data.yaml（保住类别体系），
            # 其次用 class_map 改写模型 names，最后才用模型原 names
            existing_names = read_names_yaml(Path(args.out))
            if existing_names:
                names = existing_names
                log(f"NAMES: 使用数据集已有类别表（{len(names)} 类）")
            elif args.class_map:
                class_map, names = parse_class_map(args.class_map, names)
                if class_map:
                    log(f"CLASS_MAP: applied {len(class_map)} mappings")
                    result["class_map_applied"] = True
            result["nc"] = len(names)

            src = Path(args.source)
            all_imgs = scan_images(src)
            tgt = Path(args.out)

            # relabel 筛选：missing 只推无标签图（空 txt 是合法「未检出」，视为已完成）
            # all 全推，先把旧标签备份到 _backup/labels/<stamp>/
            backup_dir = ""
            if args.relabel == "missing":
                imgs = [p for p in all_imgs if not (tgt / "labels" / f"{p.stem}.txt").exists()]
                log(f"RELABEL: missing -> {len(imgs)}/{len(all_imgs)} 张待推")
            else:
                imgs = list(all_imgs)
                stamp_bak = time.strftime("%Y%m%d%H%M%S")
                backup_dir = str(tgt / "_backup" / "labels" / stamp_bak)
                moved = 0
                for p in imgs:
                    lbl = tgt / "labels" / f"{p.stem}.txt"
                    if lbl.is_file():
                        dst = Path(backup_dir) / f"{p.stem}.txt"
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(lbl, dst)
                        moved += 1
                if moved:
                    log(f"RELABEL: all -> 备份 {moved} 个旧标签到 {backup_dir}")
                else:
                    backup_dir = ""
            result["backup_dir"] = backup_dir
            result["relabel"] = args.relabel
            if args.limit > 0:
                imgs = imgs[:args.limit]
            log(f"IMAGES: {len(imgs)}")

            img_dir = tgt / "images"
            lbl_dir = tgt / "labels"
            img_dir.mkdir(parents=True, exist_ok=True)
            lbl_dir.mkdir(parents=True, exist_ok=True)
            prev_dir = None
            if args.preview_dir:
                prev_dir = Path(args.preview_dir)
                prev_dir.mkdir(parents=True, exist_ok=True)

            used = set()
            for i, p in enumerate(imgs, 1):
                try:
                    with contextlib.redirect_stdout(sys.stderr), contextlib.redirect_stderr(sys.stderr):
                        r = model.predict(source=str(p), conf=args.conf, iou=args.iou,
                                          imgsz=args.imgsz, device=dev, verbose=False)[0]
                    lines = []
                    boxes_data = []
                    for b in r.boxes:
                        x, y, w, h = b.xywhn[0].tolist()
                        c = int(b.cls[0].item())
                        if c in class_map:
                            c = class_map[c][0]  # 模型 id → 用户目标 id
                        lines.append(f"{c} {x:.6f} {y:.6f} {w:.6f} {h:.6f}")
                        boxes_data.append((x, y, w, h))

                    # 同名冲突（不同子目录下的同名图）→ 加序号，避免互相覆盖
                    name = p.name
                    n = 1
                    while name in used:
                        n += 1
                        name = f"{p.stem}__{n}{p.suffix}"
                    used.add(name)

                    lbl_path = lbl_dir / f"{Path(name).stem}.txt"
                    tmp = lbl_path.with_suffix(".txt.tmp")
                    tmp.write_text("\n".join(lines), encoding="utf-8")
                    tmp.replace(lbl_path)
                    if src.resolve() != tgt.resolve():
                        img_dir.joinpath(name).write_bytes(p.read_bytes())
                    if not lines:
                        result["empty"] += 1

                    if prev_dir is not None:
                        im = Image.open(p).convert("RGB")
                        d = ImageDraw.Draw(im)
                        W, H = im.size
                        for x, y, w, h in boxes_data:
                            x1, y1 = (x - w / 2) * W, (y - h / 2) * H
                            x2, y2 = (x + w / 2) * W, (y + h / 2) * H
                            d.rectangle([x1, y1, x2, y2], outline="red", width=3)
                        im.save(prev_dir / name)
                        if not result["preview"]:
                            result["preview"] = str(prev_dir / name)

                    result["ok"] += 1
                    result["boxes"] += len(boxes_data)
                    if i % 10 == 0 or i == len(imgs):
                        log(f"PROGRESS: {i}/{len(imgs)}")
                        write_json(progress_path, {
                            "run_id": run_id,
                            "epoch": i, "total": len(imgs),
                            "message": f"推理中 {i}/{len(imgs)} 张",
                            "detail": [{"label": "成功", "value": result["ok"]},
                                       {"label": "未检出", "value": result["empty"]},
                                       {"label": "失败", "value": result["fail"]}],
                        })
                except Exception as e:
                    result["fail"] += 1
                    result["failures"].append({"name": p.name, "error": str(e)[:150]})

            write_data_yaml(tgt, names)

    except Exception as e:
        result["fail"] += 1
        result["failures"].append({"name": "__fatal__", "error": str(e)[:300]})
        log("FATAL:\n" + traceback.format_exc())

    result["elapsed_sec"] = round(time.time() - started, 1)
    result["out_dir"] = str(Path(args.out))

    if result_path is not None:
        write_json(result_path, result)
    # 进度文件留在原地：metadata.progress_path 声明的就是 <out>/progress.json，
    # 收尾搬走会让任务卡在 finalizing 阶段（status 仍 running、前端仍在轮询）
    # 读不到帧。上一轮遗留的帧靠 run_id 判定，不靠搬走。

    # stdout 只输出一行 JSON（工具只解析这一行）
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
