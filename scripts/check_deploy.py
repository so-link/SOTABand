#!/usr/bin/env python3
"""部署自检：确认运行资源与 YOLO 环境是否就位。

为什么需要它：`serve.py setup` 只准备运行**环境**（Python/Node 依赖、前端产物），
不导入运行**资源**，也不建 YOLO 训练环境。缺这两步时平台能启动，但表现是
「工具/数据集全空」或「一点训练就报 YOLO 环境不存在」，从界面上看不出来。

本脚本只读，不创建、不修改任何文件。

用法:
    python scripts/check_deploy.py           # 基础检查
    python scripts/check_deploy.py --deep    # 额外调用 YOLO 解释器确认 torch/ultralytics/CUDA
    python scripts/check_deploy.py --json    # 机器可读输出
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PASS, WARN, FAIL = "ok", "warn", "fail"
_MARK = {PASS: "[OK]  ", WARN: "[WARN]", FAIL: "[FAIL]"}


def _count_registry(path: Path) -> tuple[int, str]:
    if not path.exists():
        return 0, "文件不存在"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return 0, f"解析失败: {exc}"
    if not isinstance(data, list):
        return 0, "不是数组"
    return len([e for e in data if isinstance(e, dict) and e.get("id")]), ""


def _impl_dirs(root: Path) -> int:
    d = root / "implementations"
    if not d.is_dir():
        return 0
    return len([p for p in d.iterdir() if p.is_dir() and (p / "tool.py").exists()])


def _run_py(py: Path, code: str) -> tuple[bool, str]:
    try:
        r = subprocess.run([str(py), "-c", code], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
        return r.returncode == 0, (r.stdout.strip() or r.stderr.strip())[:300]
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:300]


def check(deep: bool = False, require_seed: bool = False) -> list[dict]:
    from core.user_paths import USER_HOME_ROOT, SYSTEM_UID, user_home

    items: list[dict] = []

    def add(name: str, level: str, detail: str, hint: str = "") -> None:
        items.append({"name": name, "level": level, "detail": detail, "hint": hint})

    # ── 1. 路径 ──
    # 默认用户数据根 = 项目根父目录下的 SB-USER（Windows 上 resolve() 补盘符显示实际落点）。
    add("项目根", PASS, str(ROOT))
    add("用户数据根", PASS, str(Path(USER_HOME_ROOT).resolve()))

    sys_root = user_home(SYSTEM_UID)
    if not sys_root.exists():
        add("系统资源根", FAIL if require_seed else WARN,
            f"不存在: {sys_root}",
            "最小运行态下按需创建；如需全量出厂资源: python scripts/seed_system_resources.py")
    else:
        add("系统资源根", PASS, str(sys_root.resolve()))

    # ── 2. 出厂资源是否已播种（最小运行态允许为空，工具按需材料化） ──
    empty_level = FAIL if require_seed else WARN
    n_tools, err = _count_registry(sys_root / "tools" / "registry.json")
    if n_tools == 0:
        add("工具注册表", empty_level, f"0 个条目{('，' + err) if err else ''}",
            "最小运行态：工具按需材料化；如需全量播种: python scripts/seed_system_resources.py")
    else:
        add("工具注册表", PASS, f"{n_tools} 个条目")

    n_impl = _impl_dirs(sys_root / "tools")
    if n_impl == 0:
        add("工具实现", empty_level, "0 个可执行实现目录",
            "最小运行态：使用工具时才会复制；如需全量播种: python scripts/seed_system_resources.py")
    else:
        add("工具实现", PASS if n_impl >= n_tools else WARN,
            f"{n_impl} 个（注册表 {n_tools} 个）",
            "" if n_impl >= n_tools else "部分条目没有对应实现目录，检查 seed 输出")

    defs_dir = sys_root / "tools" / "definitions"
    n_defs = len(list(defs_dir.glob("*.md"))) if defs_dir.is_dir() else 0
    add("工具规范文档", PASS if n_defs else WARN, f"{n_defs} 份")

    # ── 2.1 出厂种子目录（懒播种来源） ──
    try:
        from core.resource.seed_catalog import SEED_ROOT, list_seed_tool_entries

        n_seed = len(list_seed_tool_entries())
        seed_file = SEED_ROOT / "tools" / "registry.json"
        if n_seed:
            add("出厂工具目录", PASS, f"{n_seed} 个可材料化工具（{seed_file}）")
        else:
            add("出厂工具目录", WARN, f"未读到可材料化工具: {seed_file}",
                "检查 resources/tools/registry.json 是否完整")
    except Exception as exc:  # noqa: BLE001
        add("出厂工具目录", WARN, f"读取失败: {exc}")

    for space, label in (("agents", "Agent"), ("data", "数据集"), ("models", "模型")):
        n, err = _count_registry(sys_root / space / "registry.json")
        add(f"{label}注册表", PASS if n else WARN,
            f"{n} 个条目{('，' + err) if err else ''}")

    # ── 3. 当前用户的工具空间 ──
    ws_file = user_home() / "workspace_tools.json"
    n_ws = 0
    if ws_file.exists():
        try:
            data = json.loads(ws_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                n_ws = len([t for t in data if isinstance(t, dict) and t.get("id")])
        except Exception:  # noqa: BLE001
            n_ws = 0
    add("我的工具空间", PASS if n_ws else WARN, f"{n_ws} 个工具",
        "" if n_ws else "属正常状态：在「工具仓库」里把要用的工具加入空间即可")

    # ── 4. YOLO 独立环境 ──
    yolo_env = ROOT / "envs" / "yolo"
    yolo_py = yolo_env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not yolo_py.exists():
        add("YOLO 环境", WARN, f"未安装: {yolo_py}",
            "python scripts/setup_yolo_env.py（CPU，默认）或 --gpu（CUDA 11.8）")
    else:
        add("YOLO 环境", PASS, str(yolo_py))
        ok, out = _run_py(yolo_py, "import torch;print(torch.__version__)")
        if ok:
            is_gpu = "cu" in out.lower()
            add("torch 版本", PASS, f"{out}（{'GPU 版' if is_gpu else 'CPU 版'}）")
        else:
            add("torch 版本", FAIL, out, "python scripts/setup_yolo_env.py --recreate")

        if deep:
            ok2, out2 = _run_py(
                yolo_py,
                "import torch,ultralytics,torchvision;"
                "print('ultralytics',ultralytics.__version__,"
                "'torchvision',torchvision.__version__,"
                "'cuda',torch.cuda.is_available())")
            add("依赖可导入", PASS if ok2 else FAIL, out2,
                "" if ok2 else "python scripts/setup_yolo_env.py --recreate")

    # ── 5. 预训练权重 ──
    preset = ROOT / "resources" / "models" / "pretrained"
    n_preset = len(list(preset.glob("*.pt"))) if preset.is_dir() else 0
    add("预训练权重", PASS if n_preset else WARN, f"{n_preset} 个 ({preset})",
        "" if n_preset else "用 YOLO 解释器运行 scripts/fetch_yolo11_weights.py")

    assets = yolo_env / "assets"
    n_assets = len(list(assets.glob("*.pt"))) if assets.is_dir() else 0
    if yolo_py.exists():
        add("环境内权重", PASS if n_assets else WARN, f"{n_assets} 个 ({assets})",
            "" if n_assets else "重跑 setup_yolo_env.py 会自动预置")

    return items


def main() -> int:
    ap = argparse.ArgumentParser(description="SOTABand 部署自检")
    ap.add_argument("--deep", action="store_true",
                    help="额外调用 YOLO 解释器验证 ultralytics / CUDA（较慢）")
    ap.add_argument("--require-seed", action="store_true",
                    help="要求出厂资源已全量播种（空 registry 视为阻塞项）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    items = check(deep=args.deep, require_seed=args.require_seed)
    fatal = [i for i in items if i["level"] == FAIL]

    if args.json:
        print(json.dumps({"ok": not fatal, "items": items},
                         ensure_ascii=False, indent=2))
    else:
        for it in items:
            print(f"{_MARK[it['level']]} {it['name']:<12} {it['detail']}")
            if it["hint"]:
                print(f"        └─ {it['hint']}")
        print()
        if fatal:
            print(f"有 {len(fatal)} 项阻塞，按上面的提示处理后重跑本脚本。")
        else:
            print("基础检查通过。加 --deep 可确认 torch / ultralytics 实际可导入。")

    return 1 if fatal else 0


if __name__ == "__main__":
    raise SystemExit(main())
