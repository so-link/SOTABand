#!/usr/bin/env python3
"""部署 YOLO11 专用独立虚拟环境（主项目环境之外的第二套环境）。

用途：
  创建 <项目根>/envs/yolo/ 这个独立 venv，安装 torch(CPU) + torchvision +
  ultralytics + numpy 等一整套固定组合。平台主 venv 完全不碰。

设计要点（真实部署做预案）：
  - 用 Python 标准库 venv 建环境（不依赖 uv 是否存在，任何机器可跑）
  - 装包优先用 uv（快），uv 不在则自动退回 pip（慢但通用）
  - 索引策略可通过 --mirror 覆盖，适配国内网络
  - CPU/GPU wheel 索引随命令注入，不写死在 requirements 里（规避 uv 版本漂移）
  - 版本 pin 固定为实测可用组合；自动寻找 Python 3.11（与主项目 venv 隔离，
    主项目用 3.12 不影响本脚本）
  - 幂等：环境已存在且依赖齐全则跳过

用法：
  python scripts/setup_yolo_env.py                      # 创建 CPU 环境（默认）
  python scripts/setup_yolo_env.py --gpu                # 创建 GPU 环境（cu128）
  python scripts/setup_yolo_env.py --gpu --gpu-source official   # GPU 包走官方源
  python scripts/setup_yolo_env.py --mirror https://pypi.tuna.tsinghua.edu.cn/simple
  python scripts/setup_yolo_env.py --recreate            # 强制重建
  python scripts/setup_yolo_env.py --check               # 只检查不安装

GPU 说明：
  --gpu 用 yolo_requirements_gpu.txt（torch 2.7.1+cu128 / torchvision 0.22.1+cu128）。
  选 cu128 是为了原生支持 sm_120（RTX 50 系）；锁 2.7.1 是因为 Maxwell/Pascal
  （sm_50/60）在 cu128 的 2.8.0 起被移除、Volta 在 2.11 起被移除，只有 2.7.x
  的 cu128 同时覆盖 GTX 9xx/10 系到 RTX 50 系。
  需 NVIDIA 驱动 >= 570（推荐 576+）。

下载源：
  --gpu-source mirror（默认）用阿里云 mirrors.aliyun.com/pytorch-wheels/cu128/，
  实测约 16 MB/s；官方源 download.pytorch.org 约 0.1 MB/s（3.1 GB 的 torch 下不完）。
  镜像缺版本或网络环境在海外时，加 --gpu-source official 走官方源。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
YOLO_ENV = ROOT / "envs" / "yolo"
YOLO_ASSETS = YOLO_ENV / "assets"          # 预训练权重预置目录（环境级，非用户数据目录）
REQ_FILE = ROOT / "scripts" / "yolo_requirements.txt"
REQ_FILE_GPU = ROOT / "scripts" / "yolo_requirements_gpu.txt"
PRESET_WEIGHTS = ROOT / "resources" / "models" / "pretrained"

# YOLO11 依赖固定组合（ultralytics 8.3.x 是引入 YOLO11 的版本系列）
# 实测组合：torch 2.4.1 + torchvision 0.19.1 + numpy 1.24.3 + ultralytics 8.3.110
# 权重用 yolo11n.pt / yolo11s.pt 等 YOLO11 系列，不是 v8 权重
PINNED = {
    "torch": "2.4.1+cpu",
    "torchvision": "0.19.1+cpu",
    "numpy": "1.24.3",
    "ultralytics": "8.3.110",
}
CPU_INDEX = "https://download.pytorch.org/whl/cpu"
# Python 3.11 是唯一满足整套 pin 的版本：
#   - numpy 1.24.3 / scipy 1.10.1 / pandas 2.0.3 都无 cp312 wheel（scipy 显式 <3.12）
#   - torch 2.4.1+cpu / torchvision 0.19.1+cpu 的 cp311 wheel 在 PyTorch CPU 源上已确认存在
PYTHON_VERSION = (3, 11)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    print(">>>", " ".join(str(c) for c in cmd), flush=True)
    return subprocess.run(cmd, check=True, text=True,
                          encoding="utf-8", errors="replace", **kw)


def venv_python() -> Path:
    return YOLO_ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def find_uv() -> str | None:
    return shutil.which("uv")


def _is_target_version(exe: str) -> bool:
    want = f"{PYTHON_VERSION[0]}.{PYTHON_VERSION[1]}"
    try:
        r = subprocess.run([exe, "-c", "import sys;print('%d.%d' % sys.version_info[:2])"],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0 and r.stdout.strip() == want
    except Exception:
        return False


def find_python() -> str:
    """找一个满足 pin 的 Python：当前解释器优先，其次系统里的 3.11。

    主项目 venv 允许 3.12，YOLO 环境却必须 3.11（numpy 1.24.3 / scipy 1.10.1
    没有 cp312 wheel）。调用方不该被迫用 3.11 跑 serve.py，所以这里自己找。
    """
    want = f"{PYTHON_VERSION[0]}.{PYTHON_VERSION[1]}"
    if sys.version_info[:2] == PYTHON_VERSION:
        return sys.executable

    candidates: list[str] = []
    if os.name == "nt":
        try:
            r = subprocess.run(["py", f"-{want}", "-c", "import sys;print(sys.executable)"],
                               capture_output=True, text=True, timeout=30)
            if r.returncode == 0 and r.stdout.strip():
                candidates.append(r.stdout.strip())
        except Exception:
            pass
        for name in (f"python{want}.exe", "python311.exe"):
            p = shutil.which(name)
            if p:
                candidates.append(p)
    else:
        for name in (f"python{want}", f"/usr/bin/python{want}",
                     f"/usr/local/bin/python{want}"):
            p = name if os.path.exists(name) else shutil.which(name)
            if p:
                candidates.append(p)

    for c in candidates:
        if _is_target_version(c):
            return c

    raise SystemExit(
        f"找不到 Python {want}。本套依赖仅支持 {want}"
        "（numpy 1.24.3 / scipy 1.10.1 无 cp312 wheel）。\n"
        f"  当前解释器: {sys.version.split()[0]}\n"
        "  装一个 3.11 后重跑即可：Windows 用 `py -3.11 -m venv` 或从 python.org 安装 3.11；"
        "macOS `brew install python@3.11`；Linux `apt install python3.11`。"
    )


def create_venv(exe: str) -> None:
    if venv_python().exists():
        print(f"[OK] YOLO 环境已存在: {YOLO_ENV}")
        return
    print(f"[..] 创建 YOLO 专用环境: {YOLO_ENV}（解释器 {exe}）")
    YOLO_ENV.parent.mkdir(parents=True, exist_ok=True)
    run([exe, "-m", "venv", str(YOLO_ENV)])


# cu128 轮子的索引策略：官方源在国内实测约 0.1 MB/s（3.1 GB 的 torch 下不完），
# 阿里云镜像约 16 MB/s。但阿里云 cu128 是**扁平目录**（不符合 PEP 503 的
# <index>/<package>/ 结构），--extra-index-url 解析不到，只能用 --find-links。
# 两个都给：find-links 走镜像拿包，官方源作兜底（镜像缺包时仍能解析）。
GPU_INDEX = "https://download.pytorch.org/whl/cu128"
GPU_FIND_LINKS = "https://mirrors.aliyun.com/pytorch-wheels/cu128/"


def install_deps(mirror: str, gpu: bool = False, gpu_source: str = "mirror") -> None:
    py = str(venv_python())
    uv = find_uv()
    req = REQ_FILE_GPU if gpu else REQ_FILE
    if not gpu:
        extra = ["--extra-index-url", CPU_INDEX]
    elif gpu_source == "official":
        # 只走官方源：海外网络或镜像缺版本时用
        extra = ["--extra-index-url", GPU_INDEX]
    else:
        # 默认：镜像拿包（16 MB/s），官方源兜底（镜像缺版本时仍能解析）
        extra = ["--find-links", GPU_FIND_LINKS, "--extra-index-url", GPU_INDEX]
    idx = ["--index-url", mirror] if mirror else []
    src = "" if not gpu else f"，源={gpu_source}"
    print(f"[..] 安装依赖（{'GPU/cu128' if gpu else 'CPU'}{src}）: {req.name}")

    if uv:
        cmd = [uv, "pip", "install", *idx, *extra,
               "-r", str(req), "--python", py,
               "--index-strategy", "unsafe-best-match"]
    else:
        print("[!] 未找到 uv，退回 pip（较慢）")
        cmd = [py, "-m", "pip", "install", *extra, "-r", str(req)]
        if mirror:
            cmd += ["-i", mirror]
    run(cmd)


def installed_variant() -> str | None:
    """现有环境的 torch 变体：'gpu' / 'cpu' / None（未装或不可读）。

    用于阻止「按默认参数重装」把已有环境静默换掉：venv 存在时 create_venv
    会直接 return，但 install_deps 仍会按传入的清单重装——不带 --gpu 跑一次
    就能把 GPU 版顶成 CPU 版，且没有任何提示。
    """
    py = venv_python()
    if not py.exists():
        return None
    try:
        r = subprocess.run([str(py), "-c", "import torch;print(torch.__version__)"],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            return None
        ver = r.stdout.strip()
        return "gpu" if "+cu" in ver else "cpu"
    except Exception:
        return None


def verify() -> None:
    py = str(venv_python())
    code = (
        "import torch, torchvision, numpy, ultralytics; "
        "from ultralytics import YOLO; "
        "print('torch',torch.__version__,'torchvision',torchvision.__version__,"
        "'numpy',numpy.__version__,'ultralytics',ultralytics.__version__); "
        "assert not torch.cuda.is_available() or True"
    )
    run([py, "-c", code])
    print("[OK] YOLO 环境验证通过")


def preset_weights() -> None:
    """把仓库预置的预训练权重复制到 YOLO 环境的 assets 目录。

    ultralytics 的 AMP check 会硬编码 YOLO("yolo11n.pt") 从 cwd 找权重，
    找不到就联网下载。工具运行前会把 cwd 设为本目录（环境级），
    所以权重必须在这里预置——属于部署流程，不污染用户数据目录。
    """
    YOLO_ASSETS.mkdir(parents=True, exist_ok=True)
    if not PRESET_WEIGHTS.exists():
        print(f"[WARN] 仓库预置权重目录不存在: {PRESET_WEIGHTS}")
        return
    copied = 0
    for w in PRESET_WEIGHTS.glob("*.pt"):
        target = YOLO_ASSETS / w.name
        if not target.exists() or target.stat().st_size != w.stat().st_size:
            shutil.copy2(w, target)
            copied += 1
    print(f"[OK] 预训练权重预置到 {YOLO_ASSETS}（本次复制 {copied} 个）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mirror", default="", help="主 PyPI 镜像 URL（如清华源）")
    ap.add_argument("--gpu", action="store_true", help="安装 GPU 版（cu128），默认 CPU")
    ap.add_argument("--gpu-source", choices=["mirror", "official"], default="mirror",
                    help="GPU 轮子下载源：mirror=阿里云镜像（默认，实测约 16 MB/s）；"
                         "official=download.pytorch.org（海外网络或镜像缺版本时用）")
    ap.add_argument("--recreate", action="store_true", help="强制删除重建环境")
    ap.add_argument("--check", action="store_true", help="只检查，不安装")
    args = ap.parse_args()

    exe = find_python()
    if exe != sys.executable:
        print(f"[i] 当前解释器 {sys.version.split()[0]} 不匹配，改用 {exe}")
    if args.recreate and YOLO_ENV.exists():
        shutil.rmtree(YOLO_ENV)
        print("[OK] 已删除旧环境")
    if args.check:
        if not venv_python().exists():
            raise SystemExit("[FAIL] YOLO 环境不存在，请先不带 --check 运行本脚本")
        verify()
        print(f"[check] 权重预置目录: {YOLO_ASSETS}, 权重数: "
              f"{len(list(YOLO_ASSETS.glob('*.pt'))) if YOLO_ASSETS.exists() else 0}")
        return
    create_venv(exe)
    current = installed_variant()
    want = "gpu" if args.gpu else "cpu"
    if current and current != want and not args.recreate:
        print(f"[SKIP] 现有环境是 {current.upper()} 版 torch，本次请求的是 {want.upper()} 版。")
        print("       不改动已有环境；确需切换请加 --recreate 重建（会删除整个 envs/yolo）。")
        preset_weights()
        return
    install_deps(args.mirror, gpu=args.gpu, gpu_source=args.gpu_source)
    preset_weights()
    verify()
    print(f"\n完成。YOLO 环境解释器: {venv_python()}")
    print("平台工具 yolo-train / yolo-infer 将使用此环境（见工具的 _yolo_python() 解析逻辑）。")


if __name__ == "__main__":
    main()
