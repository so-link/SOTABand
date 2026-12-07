#!/usr/bin/env python3
"""YOLO11 训练 CLI —— 由 TaskManager worker 用 envs/yolo 解释器执行。

职责：只训练 + 写结果文件，不碰平台 API、不注册模型（注册交给 handler）。

关键设计：
- 单次 model.train(epochs=N) + 回调输出结构化进度行（EPOCH_PROGRESS / BATCH_PROGRESS），
  前端进度卡解析；不依赖 ultralytics 的 tqdm 输出（Unicode 块字符在 Windows 会乱码）
- 每轮实时写 result.json，前端能读到实时指标
- workers=0 避免 DataLoader 多进程
- 权重从本地文件加载，禁止联网下载
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

# 抑制 ultralytics 的 tqdm 进度条（Unicode 块字符在 Windows 乱码 + 刷屏）。
# ultralytics 8.3.x 的 TQDM 封装用全局 VERBOSE 控制 disable，设 False 彻底关闭。
os.environ.setdefault("TQDM_DISABLE", "1")
try:
    import ultralytics.utils as _u
    _u.VERBOSE = False
except Exception:
    pass


def write_json(path: Path, data: dict) -> None:
    """临时文件 + os.replace 原子替换，避免轮询读到半写的 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


_DEVICE_INFO = {"mode": "", "note": "", "arch": "", "torch_archs": []}


def resolve_device(requested: str) -> str:
    """设备解析（auto）按能力矩阵逐级降级，有 GPU 就用 GPU：

    1. torch 是 CPU 版 / CUDA 不可用 / 驱动与运行时版本不匹配 → cpu
    2. 显卡算力在 torch 编译目标内（有 SASS）→ GPU 原生
    3. 算力比所有 SASS 新，但存在更低的 PTX（compute_xx）→ GPU + PTX JIT：
       首轮现场编译内核（RTX 5060 实测约 150s），编译结果进系统 ComputeCache，
       第二轮直接命中（同机器实测 9s）。牺牲首轮时间换 GPU 速度。
    4. 连兼容 PTX 都没有 → cpu
    5. 显式 device=... 一律照用，不降级。

    JIT 缓存通过 CUDA_CACHE_MAXSIZE 提前调大，避免默认容量把编译结果挤掉。
    """
    requested = (requested or "auto").strip().lower()
    if requested != "auto":
        _DEVICE_INFO.update({"mode": "manual", "note": ""})
        print(f"DEVICE: 用户指定 {requested}，不做降级", flush=True)
        return requested
    os.environ.setdefault("CUDA_CACHE_MAXSIZE", str(2 * 1024 ** 3))
    try:
        import torch
        import torch.nn as nn
        if not torch.cuda.is_available():
            _DEVICE_INFO.update({"mode": "cpu", "note": "CUDA 不可用（无显卡或驱动/torch 不匹配）"})
            print("DEVICE: CUDA 不可用，使用 CPU", flush=True)
            return "cpu"
        cap = torch.cuda.get_device_capability(0)
        arch = f"sm_{cap[0]}{cap[1]}"
        archs = [str(a) for a in torch.cuda.get_arch_list()]
        has_sass = arch in archs
        ptx = []
        for a in archs:
            if a.startswith("compute_"):
                try:
                    ptx.append(int(a.split("_")[1]))
                except ValueError:
                    pass
        target = int(cap[0]) * 10 + int(cap[1])
        _DEVICE_INFO.update({"arch": arch, "torch_archs": archs})
        if not has_sass and not any(v <= target for v in ptx):
            _DEVICE_INFO.update({"mode": "cpu", "note": f"{arch} 既无 SASS 也无兼容 PTX"})
            print(f"DEVICE: {arch} 既无 SASS 也无兼容 PTX，降级 CPU", flush=True)
            return "cpu"
        conv = nn.Conv2d(3, 8, 3, padding=1).cuda()
        x = torch.randn(2, 3, 32, 32, device="cuda")
        conv(x).sum().backward()
        torch.cuda.synchronize()
        if has_sass:
            _DEVICE_INFO.update({"mode": "native", "note": ""})
            print(f"DEVICE: GPU 0 原生支持 {arch}", flush=True)
        else:
            _DEVICE_INFO.update({
                "mode": "ptx-jit",
                "note": (f"GPU {arch} 无原生镜像，使用 PTX JIT："
                         "首轮需编译内核（已启用编译缓存，之后会快）"),
            })
            print(f"DEVICE: GPU 0 {arch} 无原生镜像，启用 PTX JIT + 编译缓存", flush=True)
        return 0
    except Exception as e:  # noqa: BLE001
        _DEVICE_INFO.update({"mode": "cpu", "note": f"GPU 探针失败: {type(e).__name__}"})
        print(f"DEVICE: GPU 探针失败（{type(e).__name__}），降级 CPU", flush=True)
    return "cpu"


def extract_metrics(trainer) -> dict:
    """从 ultralytics trainer 提取指标（实测 8.3.110 的字段路径）。

    - mAP/precision/recall: trainer.validator.metrics.results_dict
    - loss: trainer.loss_items 是 tensor([box, cls, dfl])
    """
    out = {}
    validator = getattr(trainer, "validator", None)
    metrics = getattr(validator, "metrics", None) if validator else None
    d = getattr(metrics, "results_dict", {}) or {}
    mapping = {
        "map50": "metrics/mAP50(B)",
        "map5095": "metrics/mAP50-95(B)",
        "precision": "metrics/precision(B)",
        "recall": "metrics/recall(B)",
    }
    for key, src in mapping.items():
        try:
            out[key] = round(float(d.get(src, 0)), 4)
        except (TypeError, ValueError):
            out[key] = 0.0
    # loss: trainer.loss_items = tensor([box_loss, cls_loss, dfl_loss])
    losses = getattr(trainer, "loss_items", None)
    for i, key in enumerate(("box_loss", "cls_loss", "dfl_loss")):
        try:
            out[key] = round(float(losses[i].item()), 4) if losses is not None else 0.0
        except (TypeError, ValueError, IndexError):
            out[key] = 0.0
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, help="data.yaml 绝对路径")
    ap.add_argument("--weights", required=True, help="起始权重绝对路径")
    ap.add_argument("--epochs", type=int, default=20)
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--workers", type=int, default=4, help="数据加载线程，Windows 建议 2~4，0=主进程加载")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--out", required=True, help="best.pt 输出路径")
    ap.add_argument("--model-name", default="yolo-model")
    ap.add_argument("--classes", default="[]", help="类别 JSON 字符串")
    ap.add_argument("--run-id", default="", help="本轮训练标识；写进 progress.json 供任务卡校验")
    ap.add_argument("--result-json", default="", help="result.json 路径（默认从 --out 推断）")
    # 优化器 / 调度 / 增广参数
    ap.add_argument("--optimizer", default="auto")
    ap.add_argument("--lr0", type=float, default=0.01)
    ap.add_argument("--lrf", type=float, default=0.01)
    ap.add_argument("--momentum", type=float, default=0.937)
    ap.add_argument("--weight-decay", type=float, default=0.0005)
    ap.add_argument("--patience", type=int, default=100)
    ap.add_argument("--warmup-epochs", type=int, default=3)
    ap.add_argument("--close-mosaic", type=int, default=10)
    ap.add_argument("--cos-lr", action="store_true")
    ap.add_argument("--hflip", action="store_true", default=True)
    ap.add_argument("--no-hflip", dest="hflip", action="store_false")
    ap.add_argument("--vflip", action="store_true")
    ap.add_argument("--mosaic", action="store_true", default=True)
    ap.add_argument("--no-mosaic", dest="mosaic", action="store_false")
    ap.add_argument("--mixup", action="store_true")
    ap.add_argument("--extra-args", default="", help="透传 ultralytics train() 的其他参数，如 cos_lr=True copy_paste=0.1")
    args = ap.parse_args()

    from ultralytics import YOLO

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    result_path = Path(args.result_json) if args.result_json else out_path.parent / "result.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        classes = json.loads(args.classes) if args.classes else []
    except Exception:
        classes = []

    # extra_args 解析成 dict（格式：cos_lr=True copy_paste=0.1）
    extra = {}
    for token in (args.extra_args or "").split():
        if "=" not in token:
            continue
        k, v = token.split("=", 1)
        try:
            extra[k] = json.loads(v.lower() if v.lower() in ("true", "false") else v)
        except Exception:
            extra[k] = v

    train_kwargs = {
        "optimizer": args.optimizer, "lr0": args.lr0, "lrf": args.lrf,
        "momentum": args.momentum, "weight_decay": args.weight_decay,
        "patience": args.patience, "warmup_epochs": args.warmup_epochs,
        "close_mosaic": args.close_mosaic, "cos_lr": args.cos_lr,
        # 表单的 hflip/vflip 开关映射为 ultralytics 的浮点概率参数
        "fliplr": 0.5 if args.hflip else 0.0,
        "flipud": 0.5 if args.vflip else 0.0,
        "mosaic": 1.0 if args.mosaic else 0.0,
        "mixup": 0.1 if args.mixup else 0.0,
    }
    train_kwargs.update(extra)  # extra_args 优先级最高

    actual_device = resolve_device(args.device)
    print(f"DEVICE: requested={args.device} actual={actual_device}", flush=True)

    # 把工作目录切到 YOLO 环境的 assets（部署脚本预置了 yolo11n.pt）。
    # ultralytics 的 AMP check 硬编码 YOLO("yolo11n.pt") 从 cwd 找文件，
    # 切 cwd 后它能找到本地权重，不再联网下载。
    # 这是进程级工作目录，不是用户数据目录；所有 --data/--out 都是绝对路径，不受影响。
    assets = Path(__file__).resolve().parents[4] / "envs" / "yolo" / "assets"
    if assets.is_dir() and (assets / "yolo11n.pt").exists():
        os.chdir(assets)
        print(f"CWD: switched to {assets} (AMP check uses local yolo11n.pt)", flush=True)

    started = time.time()
    model = YOLO(args.weights)  # 热启动：加载已有权重的全部参数

    state = {
        "status": "running",
        "model_name": args.model_name,
        "model_path": str(out_path),
        "metrics": {},
        "per_class": [],
        "plots": {},
        "config": {"epochs": args.epochs, "imgsz": args.imgsz, "batch": args.batch,
                   "device": args.device, "weights": args.weights, **train_kwargs},
        "elapsed_sec": 0,
        "best_epoch": 0,
    }
    write_json(result_path, state)

    save_dir = None
    # 结构化进度写独立文件，不受 ultralytics tqdm 刷屏影响
    # （日志里的 EPOCH_PROGRESS 行会被刷出 tail 窗口，导致前端读到旧值）
    progress_file = result_path.parent / "progress.json"
    batch_counter = {"n": 0, "epoch": 0, "total": 0}

    def write_progress(payload: dict) -> None:
        """每帧进度都带本轮 run_id；任务卡据此忽略上一轮遗留的文件。"""
        payload["run_id"] = args.run_id
        write_json(progress_file, payload)

    write_progress({"epoch": 0, "total": args.epochs,
                               "batch": 0, "batch_total": 0, "metrics": {},
                               "device": str(actual_device),
                               "device_mode": _DEVICE_INFO.get("mode", ""),
                               "message": _DEVICE_INFO.get("note", "")})

    def on_fit_epoch_end(trainer):
        """每个 epoch 验证结束后：写实时指标到 progress.json（含正确字段路径）。"""
        nonlocal save_dir
        try:
            ep = int(getattr(trainer, "epoch", 0)) + 1
            save_dir = Path(getattr(trainer, "save_dir", save_dir or out_path.parent / "runs" / "train"))
            metrics = extract_metrics(trainer)
            elapsed = int(time.time() - started)
            speed = round(elapsed / max(1, ep), 1)
            state.update({
                "metrics": metrics, "elapsed_sec": elapsed,
                "speed_sec_per_epoch": speed,
                "eta_sec": int(speed * max(0, args.epochs - ep)),
                "current_epoch": ep,
            })
            write_json(result_path, state)
            epoch_detail = [
                {"label": "轮次", "value": f"{ep}/{args.epochs}"},
                {"label": "批次", "value": f"{batch_counter['n']}/{batch_counter['total']}"},
                {"label": "速度", "value": f"{speed}s/轮"},
                {"label": "eta", "value": f"{int(state['eta_sec'])}s"},
            ]
            epoch_detail.extend({"label": k, "value": v} for k, v in metrics.items())
            write_progress({
                "epoch": ep, "training_epoch": ep, "total": args.epochs,
                "batch": batch_counter["n"], "batch_total": batch_counter["total"],
                "batch_label": "batch",
                "progress_pct": round(ep * 100 / max(1, args.epochs), 1),
                "metrics": metrics, "elapsed_sec": elapsed, "eta_sec": state["eta_sec"],
                "detail": epoch_detail,
            })
            print(f"epoch={ep}", flush=True)
            print(f"  metrics={json.dumps(metrics, ensure_ascii=False)} elapsed={elapsed}s", flush=True)
        except Exception as cb_err:
            print(f"CALLBACK_WARN: {cb_err}", flush=True)

    def on_train_batch_end(trainer):
        """每个 batch 结束：自计数 batch 进度（ultralytics 8.3.110 无 batch_i/nb 属性）。"""
        try:
            ep = int(getattr(trainer, "epoch", 0)) + 1
            if ep != batch_counter["epoch"]:
                batch_counter.update({"epoch": ep, "n": 0})
            batch_counter["n"] += 1
            loader = getattr(trainer, "train_loader", None)
            batch_counter["total"] = len(loader) if loader else 0
            # epoch 字段只在 on_fit_epoch_end（验证完成后）更新，保证与日志的
            # epoch=N 同步；training_epoch 表示当前正在训练的轮次（batch 级用）。
            total_batches = batch_counter["total"]
            done = int(batch_counter["n"])
            completed = float(state.get("current_epoch", 0) or 0)
            frac = (done / total_batches) if total_batches else 0.0
            overall = round((completed + frac) * 100 / max(1, args.epochs), 1)
            batch_detail = [
                {"label": "轮次", "value": f"{ep}/{args.epochs}"},
                {"label": "批次", "value": f"{done}/{total_batches}"},
                {"label": "设备", "value": str(actual_device)},
            ]
            batch_detail.extend({"label": k, "value": v} for k, v in (state.get("metrics") or {}).items())
            write_progress({
                "epoch": state.get("current_epoch", 0),
                "training_epoch": ep,
                "total": args.epochs,
                "batch": done, "batch_total": total_batches,
                "batch_label": "batch",
                "progress_pct": overall,
                "message": f"第 {ep}/{args.epochs} 轮进行中 · batch {done}/{total_batches}",
                "metrics": state["metrics"],
                "elapsed_sec": state.get("elapsed_sec", int(time.time() - started)),
                "eta_sec": state.get("eta_sec", 0),
                "detail": batch_detail,
            })
        except Exception:
            pass

    model.add_callback("on_fit_epoch_end", on_fit_epoch_end)
    model.add_callback("on_train_batch_end", on_train_batch_end)

    try:
        # 单次 train：保证 lrf / warmup / cosine 调度在整个训练过程连续生效
        results = model.train(
            data=args.data, epochs=args.epochs, imgsz=args.imgsz, batch=args.batch,
            device=actual_device, workers=args.workers, verbose=False,
            project=str(out_path.parent / "runs"), name="train", exist_ok=True,
            plots=True,
            **train_kwargs,
        )
        save_dir = Path(getattr(results, "save_dir", save_dir or out_path.parent / "runs" / "train"))
        state["metrics"] = extract_metrics(results)
    except Exception as e:
        state["status"] = "failed"
        state["error"] = str(e)[:500]
        write_json(result_path, state)
        print(f"TRAIN_FAILED: {e}", flush=True)
        return 1

    # 训练结束：保存 best.pt + 收集图表
    try:
        best = save_dir / "weights" / "best.pt" if save_dir else None
        if best and best.exists():
            import shutil
            shutil.copy2(best, out_path)
        elif not out_path.exists():
            model.save(str(out_path))
    except Exception:
        pass

    try:
        if save_dir:
            for key, name in (("pr_curve", "PR_curve.png"),
                              ("confusion_matrix", "confusion_matrix.png"),
                              ("results", "results.png")):
                p = save_dir / name
                if p.exists():
                    state["plots"][key] = str(p.resolve())
    except Exception:
        pass

    state.update({
        "status": "completed",
        "elapsed_sec": int(time.time() - started),
        "best_epoch": int(state.get("current_epoch", args.epochs)),
        "model_path": str(out_path),
    })
    write_json(result_path, state)
    print(f"TRAIN_DONE model={out_path} mAP50={state['metrics'].get('map50', 0)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
