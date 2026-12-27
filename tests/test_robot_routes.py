"""机器人调试只读接口：运行进度与按请求编号查审计/结果。"""
from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.api.routes import robot_routes  # noqa: E402
from resources.tools._robot import store as store_mod  # noqa: E402
from resources.tools._robot.store import Store  # noqa: E402

ROUTE_FILE = ROOT / "app" / "api" / "routes" / "robot_routes.py"


def test_robot_progress_and_records(tmp_path, monkeypatch):
    robot_dir = tmp_path / "data" / "robot"
    robot_dir.mkdir(parents=True)
    (robot_dir / "progress-run-1.jsonl").write_text(
        '{"at": 1, "text": "已提交指令"}\n', encoding="utf-8")
    # 路径由 core.user_paths 共享函数提供（路由侧只调用，不自己拼 data/robot）。
    monkeypatch.setattr(robot_routes, "robot_data_dir", lambda *a, **k: robot_dir)
    monkeypatch.setattr(robot_routes, "robot_db_path",
                        lambda *a, **k: robot_dir / "adapter.db")

    prog = asyncio.run(robot_routes.robot_progress(limit=10, run="run-1"))
    assert prog["progress"][0]["text"] == "已提交指令"

    store = Store(str(robot_dir / "adapter.db"))
    store.remember_request("req-1", "ptz_stop", "control", {})
    store.save_result("req-1", {"request_id": "req-1", "tool": "ptz_stop",
                                "phase": "SUCCEEDED"})
    store.audit("req-1", "ptz_stop", "SUCCEEDED", "gateway", None, 12)

    records = asyncio.run(robot_routes.robot_records(limit=5, request_id=None))
    assert records["records"][0]["request_id"] == "req-1"

    detail = asyncio.run(robot_routes.robot_record_detail("req-1"))
    assert detail["result"]["phase"] == "SUCCEEDED"
    assert detail["records"][0]["tool"] == "ptz_stop"

    with pytest.raises(Exception):
        asyncio.run(robot_routes.robot_record_detail("nope"))


def test_robot_progress_filtered_by_run(tmp_path, monkeypatch):
    """只读指定 run 的独立进度文件；不存在返回空；非法 run 拒绝。"""
    robot_dir = tmp_path / "data" / "robot"
    robot_dir.mkdir(parents=True)
    (robot_dir / "progress-run-a.jsonl").write_text('{"at": 2, "text": "运行A"}\n',
                                                    encoding="utf-8")
    (robot_dir / "progress-run-b.jsonl").write_text('{"at": 3, "text": "运行B"}\n',
                                                    encoding="utf-8")
    monkeypatch.setattr(robot_routes, "robot_data_dir", lambda *a, **k: robot_dir)

    prog_a = asyncio.run(robot_routes.robot_progress(limit=10, run="run-a"))
    assert [p["text"] for p in prog_a["progress"]] == ["运行A"]
    prog_b = asyncio.run(robot_routes.robot_progress(limit=10, run="run-b"))
    assert [p["text"] for p in prog_b["progress"]] == ["运行B"]
    prog_missing = asyncio.run(robot_routes.robot_progress(limit=10, run="run-none"))
    assert prog_missing["progress"] == []
    with pytest.raises(robot_routes.HTTPException) as ei:
        asyncio.run(robot_routes.robot_progress(limit=10, run="../evil"))
    assert ei.value.status_code == 400


def test_robot_progress_bounded_tail_read(tmp_path, monkeypatch):
    robot_dir = tmp_path / "data" / "robot"
    robot_dir.mkdir(parents=True)
    lines = "\n".join(json.dumps({"at": i, "text": f"行{i}"}, ensure_ascii=False)
                      for i in range(1, 41)) + "\n"
    (robot_dir / "progress-run-tail.jsonl").write_text(lines, encoding="utf-8")
    monkeypatch.setattr(robot_routes, "robot_data_dir", lambda *a, **k: robot_dir)

    prog = asyncio.run(robot_routes.robot_progress(limit=3, run="run-tail"))
    assert [x["at"] for x in prog["progress"]] == [38, 39, 40]

    # 有界读取：只读尾部字节并丢掉被截断的首行，仍返回最后若干条合法记录
    monkeypatch.setattr(robot_routes, "_MAX_PROGRESS_READ_BYTES", 120)
    prog2 = asyncio.run(robot_routes.robot_progress(limit=3, run="run-tail"))
    ats = [x["at"] for x in prog2["progress"]]
    assert ats and ats[-1] == 40 and ats == list(range(41 - len(ats), 41))
    assert len(ats) <= 3


def test_route_uses_shared_path_helpers():
    """路由不自己拼 adapter.db / progress-<run> 路径，统一走 core.user_paths 共享函数。"""
    src = ROUTE_FILE.read_text(encoding="utf-8")
    for banned in ('"adapter.db"', "'adapter.db'", '"progress.jsonl"', "'progress.jsonl'"):
        assert banned not in src, banned
    for name in ("robot_data_dir", "robot_db_path"):
        assert name in src
    assert "robot_progress_path" not in src


def _route_select_statements() -> list[str]:
    """提取路由文件里的 SELECT 语句（相邻字符串字面量按 Python 规则拼接）。"""
    tree = ast.parse(ROUTE_FILE.read_text(encoding="utf-8"))
    consts = sorted(
        (n for n in ast.walk(tree)
         if isinstance(n, ast.Constant) and isinstance(n.value, str)),
        key=lambda n: (n.lineno, n.col_offset),
    )
    sql: list[str] = []
    buf: str | None = None
    for node in consts:
        val = node.value
        up = val.lstrip().upper()
        if up.startswith("SELECT "):
            if " FROM " in up:
                sql.append(val.strip())
                buf = None
            else:
                buf = val
        elif buf is not None and up.startswith("FROM "):
            sql.append(buf + " " + val.strip())
            buf = None
    assert buf is None, "存在未拼接完整的 SELECT 语句"
    return list(dict.fromkeys(sql))


def test_route_sql_matches_store_schema():
    """路由只读查询用到的表名与列名必须在 _robot/store.py 的 SCHEMA 内。"""
    conn = sqlite3.connect(":memory:")
    conn.executescript(store_mod.SCHEMA)
    statements = _route_select_statements()
    assert any("audit" in s for s in statements)
    assert any("tool_results" in s for s in statements)
    for sql in statements:
        # 空表 + 合法占位值即可验证表名/列名在 SCHEMA 中存在；缺表缺列会抛 OperationalError
        conn.execute(sql, [1] * sql.count("?")).fetchall()
    conn.close()
