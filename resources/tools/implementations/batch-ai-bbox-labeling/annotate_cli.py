#!/usr/bin/env python3
"""标注任务 CLI —— 由 dataset-annotate 任务在工具 venv 里执行。

为什么单独一个 CLI：Agent 调平台工具有 300s 硬上限，批量调视觉模型必然超。
改成任务后，工具只负责提交，真正的跑批在这里，进程活多久由任务层管。

契约：
- stdout 只输出最后一行 JSON（日志随便打，任务层会写进 task.log）
- 进度写 <out> 同目录的 progress.json（与 metadata.progress_path 一致；
  TaskManager 也可按命令里的 --out 推断到同一路径）
- 每帧带 --run-id 给的本轮标识，任务卡据此忽略上一轮遗留的帧
- 结果写 --out 指定的文件
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path


def _load_tool():
    tool_py = Path(__file__).resolve().with_name("tool.py")
    spec = importlib.util.spec_from_file_location("annot_tool_mod", tool_py)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--classes", required=True, help="类别表 JSON {id: name}")
    ap.add_argument("--relabel", default="missing")
    ap.add_argument("--provider", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--max-boxes", default="20")
    ap.add_argument("--limit", default="100")
    ap.add_argument("--concurrency", default="4")
    ap.add_argument("--budget", default="240")
    ap.add_argument("--out", required=True, help="结果 JSON 路径")
    ap.add_argument("--run-id", default="", help="本轮标注标识；写进 progress.json 供任务卡校验")
    args = ap.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # 支持三段式 `0:name:hint,1:name:hint`（hint 仅用于 LLM prompt），
    # 也兼容旧的 JSON 格式 {id: name}。统一透传给 _parse_class_names。
    class_arg = args.classes.strip()
    if class_arg.startswith(("{", "[")):
        try:
            classes = json.loads(class_arg)
            class_names = json.dumps(classes, ensure_ascii=False)
        except ValueError as exc:
            result = {"status": "failed", "message": f"类别表不是合法 JSON: {exc}", "data": {}}
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False))
            return 1
    else:
        class_names = class_arg  # 三段式直接透传，_parse_class_names 会分出 hints

    try:
        mod = _load_tool()
        result = mod._run_label({
            "dataset": args.dataset,
            "class_names": class_names,
            "relabel": args.relabel,
            "provider": args.provider,
            "model": args.model,
            "max_boxes": args.max_boxes,
            "limit": args.limit,
            "concurrency": args.concurrency,
            "time_budget_sec": args.budget,
            "_progress_path": str(out_path.parent / "progress.json"),
            "run_id": args.run_id,
        })
    except Exception as exc:  # noqa: BLE001 - 任务层只看退出码与 result.json
        result = {"status": "failed", "message": f"标注执行异常: {exc}", "data": {}}

    try:
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"结果写入失败: {exc}", file=sys.stderr)

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
