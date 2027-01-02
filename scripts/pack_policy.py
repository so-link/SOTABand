"""发布包依赖分层规则：哪些包进「基础包 wheelhouse」，哪些进可选重依赖卷。

打包脚本自动发现所有依赖（平台 pyproject + 各工具 requirements.txt），
下载完整闭包后按**包名**套用本表：

- 未命中任何规则的包 → 自动进入 ``base/``（因此新增小依赖无需改任何脚本）；
- 命中规则的包 → 归入对应命名 packs（torch / cv / volcengine / scientific / pandoc）。

新增一类重型库时，在此表补一行规则即可。
"""

from __future__ import annotations

import re
from re import Pattern

# 顺序敏感：先匹配者胜出。包名已按 PEP 503 归一化（小写、- 连接）。
HEAVY_RULES: list[tuple[str, list[str]]] = [
    ("torch", [
        r"torch", r"torchvision", r"torchaudio", r"triton", r"nvidia-.*",
        r"pytorch-.*",
    ]),
    ("volcengine", [
        r"volcengine.*", r"volcenginesdk.*", r"volcengine-python-sdk.*",
    ]),
    ("cv", [
        r"mediapipe", r"opencv-.*", r"onnxruntime.*", r"ultralytics.*",
        r"tensorflow.*", r"keras.*", r"paddlepaddle.*", r"insightface",
        r"face-recognition.*", r"dlib", r"timm", r"transformers",
        r"sentence-transformers", r"diffusers", r"moviepy", r"imageio-ffmpeg",
    ]),
    ("scientific", [
        r"scikit-learn", r"scipy", r"xgboost", r"lightgbm", r"catboost",
        r"statsmodels", r"numba.*", r"pyarrow", r"polars.*",
    ]),
    ("pandoc", [
        r"pypandoc-binary", r"pypandoc",
    ]),
]

# 可选卷的输出顺序（--packs all 时使用）
PACK_ORDER: list[str] = ["torch", "cv", "volcengine", "scientific", "pandoc"]

_COMPILED: list[tuple[str, list[Pattern]]] = [
    (pack, [re.compile(rf"^(?:{pat})$") for pat in patterns])
    for pack, patterns in HEAVY_RULES
]


def normalize_dist_name(name: str) -> str:
    """PEP 503 归一化：小写，连续 -_. 折成单个 -。"""
    return re.sub(r"[-_.]+", "-", name or "").strip().lower()


def classify_package(dist_name: str) -> str:
    """返回包所属卷名；未命中任何重型规则返回 ``"base"``。"""
    norm = normalize_dist_name(dist_name)
    for pack, patterns in _COMPILED:
        if any(p.match(norm) for p in patterns):
            return pack
    return "base"


def wheel_dist_name(filename: str) -> str:
    """从 wheel 文件名解析分发包名（wheel 规范 dist 段用 _ 替代 -）。"""
    base = filename.rsplit("/", 1)[-1]
    dist = base.split("-", 1)[0]
    return normalize_dist_name(dist)


def classify_wheel(filename: str) -> str:
    return classify_package(wheel_dist_name(filename))
