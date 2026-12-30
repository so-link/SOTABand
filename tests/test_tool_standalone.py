"""提交前自检：工具必须能脱离平台/Agent/浏览器，用独立解释器直接跑通。

不是联调路径，只用来抓出缺包、路径写死、环境变量泄漏、异常外抛。
用 dry_run 保证完全离线；两组不同注入环境跑同一份用例，结果结构须一致。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMPL = ROOT / "resources" / "tools" / "implementations"

RUNNER = """
import os, sys, json, importlib.util
spec = importlib.util.spec_from_file_location("standalone_tool", os.environ["STANDALONE_TOOL_PATH"])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
params = json.loads(os.environ["STANDALONE_TOOL_PARAMS"])
result = mod.execute(**params)
sys.stdout.write(json.dumps(result, ensure_ascii=False, default=str))
"""

# dry_run：只生成下发计划，不联网、不调用桥，因此本自检完全离线。
# 未传 mode 时默认 operate（安全单动作）；显式给一个单动作让计划可生成。
CASE = ("ptz-closed-loop-control", {"action": "center", "dry_run": True})


def _run(tool_id, params, root, user_home):
    env = dict(os.environ)
    env.update({
        "PYTHONIOENCODING": "utf-8",
        "SOTABAND_ROOT": str(root),
        "SOTABAND_USER_HOME": str(user_home),
        "TOOL_DIR": str(IMPL / tool_id),
        "STANDALONE_TOOL_PATH": str(IMPL / tool_id / "tool.py"),
        "STANDALONE_TOOL_PARAMS": json.dumps(params, ensure_ascii=False),
    })
    proc = subprocess.run([sys.executable, "-c", RUNNER], env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=40)
    assert proc.returncode == 0, proc.stderr[-600:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_tool_runs_without_platform_and_agent(tmp_path):
    tool_id, params = CASE
    r = _run(tool_id, params, ROOT, tmp_path / "standalone_a")
    assert r["status"] == "success"
    assert r["output_format"] == "text"
    body = json.loads(r["data"]["text"])
    assert body["planned_only"] is True
    assert all(s["dispatched"] is False for s in body["steps"])
    assert body["used_params"]["channel"] == 2
    assert "http://" not in r["data"]["text"] and "127.0.0.1" not in r["data"]["text"]


def test_two_injection_environments_give_same_structure(tmp_path):
    tool_id, params = CASE
    a = _run(tool_id, params, ROOT, tmp_path / "standalone_a")
    b = _run(tool_id, params, tmp_path / "alt_root", tmp_path / "alt_home")
    assert set(a.keys()) == set(b.keys())
    ba, bb = json.loads(a["data"]["text"]), json.loads(b["data"]["text"])
    assert ba["used_params"] == bb["used_params"]
    assert ba["reasons"] == bb["reasons"]
    blob = a["data"]["text"]
    assert str(ROOT) not in blob
    assert "SOTABAND_ROOT" not in blob
    assert "SOTABAND_USER_HOME" not in blob


def test_non_dry_run_honors_explicit_sotaband_user_home(tmp_path):
    """独立进程非 dry_run 运行必须尊重显式 SOTABAND_USER_HOME，不得写到默认 SB-USER。"""
    import http.server
    import threading

    class _StatusHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({
                "sn": "STANDALONE-001",
                "capabilities": {"core": {"ptz": {"channels": []}}, "extensions": {}},
                "osd": {},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _StatusHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        alt_root = tmp_path / "alt_root"
        alt_root.mkdir(parents=True, exist_ok=True)
        (alt_root / ".env.robot.local").write_text(
            f"ROBOT_GATEWAY_URL=http://127.0.0.1:{port}\nROBOT_TOKEN=tok\n",
            encoding="utf-8",
        )
        alt_home = tmp_path / "isolated_user_home"
        r = _run("robot-observe", {"mode": "capabilities"}, alt_root, alt_home)
        assert r["status"] == "success"
        assert (alt_home / "data" / "robot" / "adapter.db").is_file()
        assert not (alt_root.parent / "SB-USER").exists()
    finally:
        server.shutdown()
        server.server_close()
