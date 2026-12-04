#!/usr/bin/env python3
"""只做一件事：用已拉取的本地权重验证 YOLO11 推理，不下载。

分别验证 CPU 和 GPU（device=0），输出各自检测框数。
GPU 若因 sm_120 不兼容报错，会明确打印错误，CPU 结果照常输出。

用法（用 YOLO 环境的解释器）：
  envs\\yolo\\Scripts\\python.exe scripts/verify_yolo11_infer.py
  envs\\yolo\\Scripts\\python.exe scripts/verify_yolo11_infer.py --image <图片路径>
"""
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEIGHT = ROOT / "resources" / "models" / "pretrained" / "yolo11n.pt"
DEFAULT_IMAGE = ROOT / "logs" / "yolo格式蘑菇力" / "test" / "images" / \
                 "000001-6-_png.rf.513e60d278c3f0b04a865145f8a3038b.jpg"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default=str(DEFAULT_IMAGE), help="测试图片路径")
    ap.add_argument("--weight", default=str(WEIGHT), help="权重文件路径")
    args = ap.parse_args()

    weight = Path(args.weight)
    image = Path(args.image)
    if not weight.exists():
        raise SystemExit(f"[FAIL] 权重不存在: {weight}，请先运行 fetch_yolo11_weights.py")
    if not image.exists():
        raise SystemExit(f"[FAIL] 图片不存在: {image}")

    from ultralytics import YOLO
    model = YOLO(str(weight))

    print("[..] CPU 推理 ...")
    try:
        r = model.predict(source=str(image), device="cpu", imgsz=416, verbose=False)
        print(f"[OK]   CPU: {len(r[0].boxes)} 个框")
    except Exception as e:
        print(f"[FAIL] CPU: {type(e).__name__}: {str(e)[:300]}")

    print("[..] GPU 推理 (device=0) ...")
    try:
        r = model.predict(source=str(image), device=0, imgsz=416, verbose=False)
        print(f"[OK]   GPU: {len(r[0].boxes)} 个框")
    except Exception as e:
        print(f"[FAIL] GPU: {type(e).__name__}: {str(e)[:300]}")


if __name__ == "__main__":
    main()
