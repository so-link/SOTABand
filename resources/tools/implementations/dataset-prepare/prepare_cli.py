#!/usr/bin/env python3
"""训练集准备 CLI —— 由 dataset-prepare 任务在工具 venv 里执行。

为什么单独一个 CLI：Agent 调平台工具有 300s 硬上限，大数据集建工作副本 +
逐张校验 + 划分必然超。改成任务后，工具只做只读校验与提交，真正的划分在这里，
进程活多久由任务层管。

契约：
- stdout 只输出最后一行 JSON（日志随便打，任务层会写进 task.log）
- 进度写 --progress 指定的 progress.json（每帧带 --run-id，任务卡据此忽略上一轮）
- 结果写 --result 指定的文件

本文件不含业务逻辑：动态加载同目录的 tool.py 并调用其 ``_run_prepare``，
与 batch-ai-bbox-labeling/annotate_cli.py 同一模式。tool.py 的模板头负责把
SOTABAND_ROOT 插进 sys.path，因此这里不需要自己处理项目根。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path


def _load_tool():
    tool_py = Path(__file__).resolve().with_name("tool.py")
    spec = importlib.util.spec_from_file_location("prepare_tool_mod", tool_py)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--ratios", required=True)
    ap.add_argument("--seed", default="42")
    ap.add_argument("--names", default="")
    ap.add_argument("--run-id", default="")
    ap.add_argument("--progress", default="", help="progress.json 路径")
    ap.add_argument("--result", required=True, help="结果 JSON 路径")
    args = ap.parse_args()

    out_path = Path(args.result)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        mod = _load_tool()
        result = mod._run_prepare({
            "dataset": args.dataset,
            "ratios": args.ratios,
            "seed": args.seed,
            "names": args.names,
            "run_id": args.run_id,
            "_progress_path": args.progress,
            "_result_path": str(out_path),
        })
    except Exception as exc:  # noqa: BLE001 - 任务层只看退出码与 result.json
        result = {"status": "failed", "message": f"划分执行异常: {exc}", "data": {}}

    # _run_prepare 成功时已自己写 result.json；失败路径在这里补写，
    # 否则任务卡只能看到退出码，拿不到失败原因。
    if result.get("status") != "success":
        try:
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                encoding="utf-8")
        except OSError as exc:
            print(f"结果写入失败: {exc}", file=sys.stderr)

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
