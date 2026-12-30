"""工具层离线用例：本地假网关验证 robot-observe + 工具三件套校验。

假网关只模拟企业网关的本地 HTTP 对外行为（报文接收、回执、状态快照、
媒体下载、算法结果），不依赖真机与外部网关。
"""
from __future__ import annotations

import ast
import base64
import importlib.util
import io
import json
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


TOOLS_DIR = ROOT / "resources" / "tools"
TOOL_IDS = ("robot-observe",)
TOKEN = "test-token-123"


def _make_jpeg() -> bytes:
    im = Image.new("RGB", (160, 120), (235, 235, 235))
    draw = ImageDraw.Draw(im)
    for x in range(0, 160, 8):
        draw.line([(x, 0), (x, 120)], fill=(20, 20, 20), width=2)
    for y in range(0, 120, 8):
        draw.line([(0, y), (160, y)], fill=(90, 90, 90), width=1)
    draw.rectangle([60, 40, 100, 80], fill=(180, 30, 30))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


JPEG = _make_jpeg()


class GatewayState:
    def __init__(self, token=TOKEN, support_ir=True, thermal=True,
                 initial_ptz=None, ptz_stuck=False, download_missing=False):
        self.token = token
        self.support_ir = support_ir
        self.thermal = thermal
        self.ptz_stuck = ptz_stuck
        self.download_missing = download_missing
        self.ptz = dict(initial_ptz or {"p": 0.0, "t": 0.0, "z": 1.0})
        self.pose = {"x": 12.4, "y": 8.1, "yaw": 95.0, "valid": True,
                     "map_id": "map-001"}
        self.commands = []
        self.receipts = {}
        self.files = {}
        self.media_rows = []
        self.ai_results = {}
        self._seq = 0
        self.lock = threading.Lock()

    def snapshot(self):
        channels = [2, 3] if self.support_ir else [2]
        ptz_channels = [{"channel": 2, "name": "HM 可见光", "shared_gimbal": "hmtd"}]
        if self.support_ir:
            ptz_channels.append({"channel": 3, "name": "HM 红外", "shared_gimbal": "hmtd"})
        return {
            "sn": "FAKE-ASTRALL-001",
            "robot_online": True,
            "capabilities": {
                "core": {"control_actions": ["stop", "ptz_position", "ptz_stop",
                                             "media_library", "vendor_action"],
                         "ptz": {"channels": ptz_channels}},
                "extensions": {"hmtd": {
                    "version": 1, "channels": list(channels),
                    "actions": [{"name": "status"}, {"name": "temperature_capture"}]}},
            },
            "pose": dict(self.pose),
            "osd": {"extensions": {"hmtd": {
                "enabled": True,
                "channels": list(channels),
                "measurements": {"position": {
                    "status": "LIVE", "received_at": int(time.time() * 1000),
                    "age_ms": 5, "value": dict(self.ptz)}},
            }}},
        }

    @staticmethod
    def receipt(rid, phase, final, code, evidence, *, message=None, data=None):
        return {
            "version": "1.1", "id": rid, "event": "command_result",
            "outcome": {"phase": phase, "final": final, "code": code,
                        "message": message, "evidence": evidence},
            "data": data or {},
        }

    def handle_command(self, body):
        rid = body.get("id")
        action = body.get("action")
        params = body.get("params") or {}
        if body.get("version") != "1.1" or not rid or not action:
            return 400, self.receipt(rid, "REJECTED", True, "INVALID_PARAMS",
                                     "gateway", message="bad envelope")
        with self.lock:
            self.commands.append({"id": rid, "action": action, "params": params})
            if action == "ptz_position":
                if not self.ptz_stuck:
                    for axis in ("p", "t", "z"):
                        if axis in params:
                            val = float(params[axis])
                            self.ptz[axis] = val % 360.0 if axis == "p" else val
                receipt = self.receipt(rid, "SUCCEEDED", True, "OK", "telemetry")
            elif action == "ptz_move":
                direction = params.get("direction")
                speed = float(params.get("speed", 20))
                duration = int(params.get("duration_ms", 300))
                delta = (speed / 100.0) * (duration / 1000.0) * 30.0
                if direction == "left":
                    self.ptz["p"] = (self.ptz["p"] - delta) % 360.0
                elif direction == "right":
                    self.ptz["p"] = (self.ptz["p"] + delta) % 360.0
                elif direction == "up":
                    self.ptz["t"] = min(90.0, self.ptz["t"] + delta)
                elif direction == "down":
                    self.ptz["t"] = max(-90.0, self.ptz["t"] - delta)
                receipt = self.receipt(rid, "SUCCEEDED", True, "OK", "telemetry")
            elif action == "ptz_center":
                self.ptz["p"] = 0.0
                self.ptz["t"] = 0.0
                receipt = self.receipt(rid, "SUCCEEDED", True, "OK", "telemetry")
            elif action == "ptz_zoom":
                direction = params.get("direction")
                duration = int(params.get("duration_ms", 300))
                if direction == "in":
                    self.ptz["z"] = min(32.0, self.ptz["z"] + duration / 1000.0 * 4.0)
                elif direction == "out":
                    self.ptz["z"] = max(1.0, self.ptz["z"] - duration / 1000.0 * 4.0)
                receipt = self.receipt(rid, "SUCCEEDED", True, "OK", "telemetry")
            elif action == "ptz_stop":
                receipt = self.receipt(rid, "SUCCEEDED", True, "OK", "gateway")
            elif action == "media_library":
                if params.get("operation") != "photo":
                    receipt = self.receipt(rid, "REJECTED", True,
                                           "ACTION_UNSUPPORTED", "gateway")
                else:
                    self._seq += 1
                    fid = f"file-{self._seq:04d}"
                    fname = f"{fid}.jpg"
                    self.files[fid] = JPEG
                    self.media_rows.append({
                        "file_id": fid, "file_name": fname,
                        "state": "ready", "upload_state": "never",
                        "created_at": int(time.time() * 1000),
                    })
                    receipt = self.receipt(
                        rid, "SUCCEEDED", True, "OK", "server",
                        data={"file_id": fid, "file_name": fname,
                              "pose": dict(self.pose), "ptz": dict(self.ptz)})
            elif action == "vendor_action":
                if not self.thermal:
                    receipt = self.receipt(rid, "REJECTED", True,
                                           "ACTION_UNSUPPORTED", "gateway")
                else:
                    # 测温结果走厂商事件，按 request_id 关联（无 outcome 信封）
                    return 200, {
                        "version": "1.1", "sn": "FAKE-ASTRALL-001",
                        "ts": int(time.time() * 1000), "event": "vendor_event",
                        "namespace": "astrall",
                        "name": "hmtd_temperature_result",
                        "data": {
                            "request_id": rid,
                            "result": {
                                "request_id": rid, "type": "region",
                                "points": (params.get("arguments") or {}).get("points"),
                                "min_temperature": 31.2,
                                "max_temperature": 45.6,
                                "average_temperature": 37.4,
                                "sample_count": 64,
                            },
                        },
                    }
            else:
                receipt = self.receipt(rid, "REJECTED", True,
                                       "ACTION_UNSUPPORTED", "gateway")
            self.receipts[rid] = receipt
            return 200, receipt

    def ai_row(self, result_id):
        if result_id not in self.ai_results:
            return None
        return self.ai_results[result_id]

    def register_ai_result(self, result_id="res-001"):
        row = {
            "result_id": result_id,
            "task_id": "task-1",
            "model_id": "yolo-garbage",
            "model_version": "3.2",
            "local_stream_id": "FAKE-ASTRALL-001-2",
            "frame_timestamp": int(time.time() * 1000),
            "received_at": int(time.time() * 1000),
            "pose": dict(self.pose),
            "ptz": dict(self.ptz),
            "image": {"format": "jpeg", "width": 160, "height": 120,
                      "base64": base64.b64encode(JPEG).decode("ascii")},
            "detections": [{"class_id": 0, "class_name": "garbage",
                            "confidence": 0.91, "bbox": [60, 40, 100, 80]}],
            "synthetic": True,
        }
        self.ai_results[result_id] = row
        return row


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _json(self, status, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _bytes(self, status, data, ctype="image/jpeg"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth_ok(self):
        if self.headers.get("Authorization") != f"Bearer {self.server.state.token}":
            self._json(401, {"detail": "令牌无效"})
            return False
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        state = self.server.state
        if path.startswith("/files/"):
            fid = path.split("/files/", 1)[1]
            data = state.files.get(fid)
            if data is None:
                self._json(404, {"detail": "file not found"})
                return
            self._bytes(200, data)
            return
        if not self._auth_ok():
            return
        if path == "/api/status":
            self._json(200, state.snapshot())
        elif path == "/api/local-streams":
            self._json(200, {
                "scope": "loopback", "server": "RUNNING", "error": None,
                "streams": [
                    {"channel": 0, "name": "机器狗本体", "stream_id": "SN-0",
                     "state": "READY", "source": "small_brain", "error": None},
                    {"channel": 2, "name": "云台可见光", "stream_id": "SN-2",
                     "state": "READY", "source": "camera", "error": None},
                    {"channel": 3, "name": "云台红外", "stream_id": "SN-3",
                     "state": "READY" if state.support_ir else "WAITING",
                     "source": "camera",
                     "error": None if state.support_ir else "未就绪"},
                ],
            })
        elif path == "/api/media-library":
            q = parse_qs(parsed.query)
            page = int((q.get("page") or ["1"])[0])
            size = int((q.get("page_size") or ["20"])[0])
            rows = list(reversed(state.media_rows))
            start = (page - 1) * size
            items = [{
                "id": r.get("file_id"),
                "file_name": r.get("file_name"),
                "request_id": r.get("request_id"),
                "created_at": r.get("created_at"),
                "camera": {"type": "extension", "channel": 1},
                "channel": 2,
                "kind": "photo",
                "state": r.get("state"),
                "size": r.get("size", 0),
                "upload_state": r.get("upload_state"),
            } for r in rows[start:start + size]]
            self._json(200, {"total": len(rows), "page": page, "page_size": size,
                             "items": items})
        elif path == "/api/ai/results":
            q = parse_qs(parsed.query)
            model_id = (q.get("model_id") or [None])[0]
            task_id = (q.get("task_id") or [None])[0]
            groups: dict[tuple[str, str], int] = {}
            for row in state.ai_results.values():
                key = (str(row.get("model_id") or ""), str(row.get("task_id") or ""))
                groups[key] = groups.get(key, 0) + 1
            group_rows = [{"model_id": m, "task_id": t, "count": c}
                          for (m, t), c in groups.items()]
            results = []
            if model_id or task_id:
                for row in reversed(list(state.ai_results.values())):
                    if model_id and row.get("model_id") != model_id:
                        continue
                    if task_id and row.get("task_id") != task_id:
                        continue
                    image = row.get("image")
                    meta = {k: v for k, v in row.items()
                            if k not in ("image", "synthetic")}
                    if isinstance(image, dict):
                        meta["image"] = {k: v for k, v in image.items()
                                         if k != "base64"}
                    results.append(meta)
                    if len(results) >= 10:
                        break
            self._json(200, {"groups": group_rows, "results": results,
                             "retention": "最近200条 / 32 MiB"})
        elif path.startswith("/api/ai/results/"):
            rid = path.split("/api/ai/results/", 1)[1]
            row = state.ai_row(rid)
            if row is None:
                self._json(404, {"detail": "no result"})
            else:
                self._json(200, row)
        elif path.startswith("/api/local/command/"):
            rid = path.split("/api/local/command/", 1)[1]
            receipt = state.receipts.get(rid)
            if receipt is None:
                self._json(404, {"detail": "no receipt"})
            else:
                self._json(200, receipt)
        else:
            self._json(404, {"detail": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        state = self.server.state
        if not self._auth_ok():
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            self._json(400, {"detail": "bad json"})
            return
        if path == "/api/local/command":
            status, payload = state.handle_command(body)
            self._json(status, payload)
        elif path.startswith("/api/media-library/files/") and path.endswith("/download"):
            if state.download_missing:
                self._json(405, {"detail": "download not implemented"})
                return
            fid = path[len("/api/media-library/files/"):-len("/download")]
            if fid not in state.files:
                self._json(404, {"detail": "no file"})
                return
            base = f"http://127.0.0.1:{self.server.server_address[1]}"
            self._json(200, {"url": f"{base}/files/{fid}",
                             "expires_in": 60})
        else:
            self._json(404, {"detail": "not found"})


class FakeGatewayServer:
    def __init__(self, **state_kwargs):
        self.state = GatewayState(**state_kwargs)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.state = self.state
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=3)


def _prepare_env(tmp_path, monkeypatch, base_url):
    user_home = tmp_path / "user"
    user_home.mkdir(parents=True, exist_ok=True)
    import core.user_paths as user_paths
    from resources.tools._robot import config as robot_config
    monkeypatch.setattr(user_paths, "user_home", lambda *a, **k: user_home)
    monkeypatch.setenv("SOTABAND_ROOT", str(ROOT))
    monkeypatch.setenv("SOTABAND_USER_HOME", str(user_home))
    # 机器人网关配置只从项目根 .env.robot.local 读取（不读进程环境变量）：测试写到 tmp_path/.env.robot.local，
    # 并把配置模块的默认路径指向它，避免读真实项目根的 .env.robot.local。
    env_file = tmp_path / ".env.robot.local"
    env_file.write_text(
        f"ROBOT_GATEWAY_URL={base_url}\n"
        f"ROBOT_TOKEN={TOKEN}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(robot_config, "default_env_file", lambda: env_file)
    # 测试用的假网关是纯 HTTP（无 HM 只读 WS 通道）：WS 遥测叠加是内部默认行为、
    # 已无用户配置项，测试里显式关闭它保持行为确定。
    real_load = robot_config.load
    monkeypatch.setattr(
        robot_config, "load",
        lambda **kw: real_load(**{"hmtd_ws": False, **kw}))
    return user_home, TOKEN


def _load_tool(tool_id: str):
    path = TOOLS_DIR / "implementations" / tool_id / "tool.py"
    name = f"robot_tool_{tool_id.replace('-', '_')}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_tool(tool_id: str, **params):
    tool = _load_tool(tool_id)
    return tool.execute(**params)


def _payload(outer):
    assert outer["status"] in ("success", "failed")
    assert outer["output_format"] == "text"
    assert "text" in outer["data"]
    return json.loads(outer["data"]["text"])


# ── 三件套与静态检查 ─────────────────────────────────────────────

def test_three_piece_kits_and_registry_consistency():
    from core.resource.builder.tool_builder import TOOL_TEMPLATE, ToolCodeBuilder
    from core.security.code_scan import scan_code

    registry = {e["id"]: e for e in json.loads(
        (TOOLS_DIR / "registry.json").read_text(encoding="utf-8"))}
    for tool_id in TOOL_IDS:
        definition = TOOLS_DIR / "definitions" / f"{tool_id}.md"
        impl = TOOLS_DIR / "implementations" / tool_id
        spec_md = impl / "spec.md"
        tool_py = impl / "tool.py"
        req = impl / "requirements.txt"

        assert definition.is_file() and spec_md.is_file() and tool_py.is_file()
        assert definition.read_bytes() == spec_md.read_bytes()
        req_text = req.read_text(encoding="ascii")
        assert req_text.strip()

        src = tool_py.read_text(encoding="utf-8")
        assert src.startswith("# === SOTABand 工具标准模板 ===")
        marker = "# === 头部结束，以下由 LLM 生成 ==="
        assert marker in src
        template_header = TOOL_TEMPLATE.split(marker, 1)[0]
        assert src.split(marker, 1)[0] == template_header
        compile(src, str(tool_py), "exec")
        scan = scan_code(src)
        assert scan.errors == [], scan.errors

        entry = registry[tool_id]
        assert entry["spec_path"] == f"definitions/{tool_id}.md"
        assert entry["impl_path"] == f"implementations/{tool_id}/"

        md_text = definition.read_text(encoding="utf-8")
        parsed_params = {p["name"] for p in ToolCodeBuilder._parse_spec_inputs(md_text)}
        meta_params = {p["name"] for p in entry["param_meta"]}
        code_params = set()
        for node in ast.walk(ast.parse(src)):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "kwargs"
                    and node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                code_params.add(node.args[0].value)
        assert parsed_params == meta_params == (code_params - {"mode"})

        parsed_modes = [m["id"] for m in ToolCodeBuilder.parse_modes(md_text)]
        meta_modes = [m["id"] for m in entry.get("modes", [])]
        assert parsed_modes == meta_modes

        # 参数说明必须是中文人话
        for p in entry["param_meta"]:
            assert any("\u4e00" <= ch <= "\u9fff" for ch in p["desc"]), p["name"]


# ── 工具层：robot-observe ──────────────────────────────────────

def test_robot_observe_requires_gateway_config(tmp_path, monkeypatch):
    with FakeGatewayServer() as server:
        _prepare_env(tmp_path, monkeypatch, server.base_url)
        env_file = tmp_path / ".env.robot.local"
        env_file.write_text(f"ROBOT_TOKEN={TOKEN}\n", encoding="utf-8")
        outer = _run_tool("robot-observe", mode="capabilities")
        assert outer["status"] == "failed"
        assert "缺少网关地址" in outer["message"]

        env_file.write_text(f"ROBOT_GATEWAY_URL={server.base_url}\n", encoding="utf-8")
        outer2 = _run_tool("robot-observe", mode="capabilities")
        assert outer2["status"] == "failed"
        assert "缺少网关令牌" in outer2["message"]


def test_robot_observe_tool_modes(tmp_path, monkeypatch):
    with FakeGatewayServer() as server:
        server.state.register_ai_result("res-001")
        _prepare_env(tmp_path, monkeypatch, server.base_url)

        cap_outer = _run_tool("robot-observe", mode="capabilities")
        cap = _payload(cap_outer)
        assert cap["phase"] == "SUCCEEDED" and cap["evidence"] == "gateway"
        assert cap["data"]["sn"] == "FAKE-ASTRALL-001"
        assert cap["data"]["ptz_channels"] == [2, 3]
        assert cap["data"]["hmtd_enabled"] is True
        assert "mission_placeholder" in cap["warnings"]

        streams_outer = _run_tool("robot-observe", mode="streams")
        streams = _payload(streams_outer)
        assert streams["data"]["server"] == "RUNNING"
        assert [s["channel"] for s in streams["data"]["streams"]] == [0, 2, 3]

        ai_outer = _run_tool("robot-observe", mode="ai_results",
                             result_id="res-001")
        ai = _payload(ai_outer)
        assert ai["data"]["result_id"] == "res-001"
        assert Path(ai["data"]["image_path"]).is_file()
        assert "base64" not in json.dumps(ai, ensure_ascii=False)

        media_outer = _run_tool("robot-observe", mode="media_files")
        media = _payload(media_outer)
        assert media["data"]["total"] == 0

        bad_outer = _run_tool("robot-observe", mode="nope")
        assert bad_outer["status"] == "failed"

        # 参数被内层拒绝（如 limit=0）→ 外层 status 也必须为 failed，不能假成功
        invalid_outer = _run_tool("robot-observe", mode="ai_results", limit=0)
        assert invalid_outer["status"] == "failed"
        invalid_inner = _payload(invalid_outer)
        assert invalid_inner["phase"] == "REJECTED"


def test_robot_observe_outer_status_failed_on_401(tmp_path, monkeypatch):
    with FakeGatewayServer() as server:
        _prepare_env(tmp_path, monkeypatch, server.base_url)
        (tmp_path / ".env.robot.local").write_text(
            f"ROBOT_GATEWAY_URL={server.base_url}\nROBOT_TOKEN=wrong-token\n",
            encoding="utf-8",
        )
        outer = _run_tool("robot-observe", mode="capabilities")
        assert outer["status"] == "failed"
        inner = _payload(outer)
        assert inner["phase"] != "SUCCEEDED"


def test_robot_observe_rejects_unknown_params():
    outer = _run_tool("robot-observe", mode="capabilities", bogus=1)
    assert outer["status"] == "failed"
    assert "未知参数" in outer["message"]
