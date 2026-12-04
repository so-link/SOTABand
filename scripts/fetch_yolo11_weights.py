#!/usr/bin/env python3
"""只做一件事：把 YOLO11 预训练权重拉到本地固定位置，不推理、不训练。

用法（用 YOLO 环境的解释器）：
  envs\\yolo\\Scripts\\python.exe scripts/fetch_yolo11_weights.py
  envs\\yolo\\Scripts\\python.exe scripts/fetch_yolo11_weights.py --model yolo11s.pt

权重落点：<项目根>/resources/models/pretrained/<模型名>
重复运行会跳过已存在文件。
"""
import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEST = ROOT / "resources" / "models" / "pretrained"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="yolo11n.pt",
                    help="权重文件名，如 yolo11n.pt / yolo11s.pt / yolo11m.pt")
    args = ap.parse_args()

    if not args.model.endswith(".pt"):
        raise SystemExit("模型名必须以 .pt 结尾")

    DEST.mkdir(parents=True, exist_ok=True)
    target = DEST / args.model
    if target.exists():
        print(f"[OK] 已存在，跳过: {target} ({target.stat().st_size / 1024 / 1024:.1f} MB)")
        return

    print(f"[..] 拉取 {args.model} ...")
    from ultralytics import YOLO
    # YOLO() 会自动下载到当前工作目录；用临时目录避免污染项目根
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        old = Path.cwd()
        try:
            import os
            os.chdir(tmp)
            YOLO(args.model)          # 触发下载，仅下载不推理
            src = Path(tmp) / args.model
            if not src.exists():
                raise RuntimeError("下载后未找到权重文件")
            shutil.copy2(src, target)
        finally:
            os.chdir(old)

    print(f"[OK] 已保存到: {target} ({target.stat().st_size / 1024 / 1024:.1f} MB)")


if __name__ == "__main__":
    main()
