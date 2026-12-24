"""handlers 层单测：分派、只读四件套、云台/拍照/测温、幂等与超时。

全部用进程内假网关，不发起真实网络请求。
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import caps, handlers, store  # noqa: E402
from tests._robot_helpers import is_complete  # noqa: E402

JPEG = b"\xff\xd8\xff" + bytes(range(64)) * 4


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


class FakeGw:
    def __init__(self):
        self.ptz = {"p": 0.0, "t": 0.0, "z": 1.0}
        self.submitted = []
        self.receipts = {}
        self.files = {}
        self.ai = {}
        self.ai_list = {"count": 0, "results": []}
        self.http_override = None
        self.force_ptz_stuck = False
        self.photo_evidence = "server"
        self.thermal_vendor_event = False
        self.thermal_request_id_mismatch = False
        self.temperature_mode_declared = False
        self.thermal_phase = "RUNNING"
        self.thermal_capture = None
        self.status_calls = 0
        self._seq = 0
        self.action_phases = {}
        self.frozen_position_ts = False

    # ── 只读接口 ──
    def status(self):
        self.status_calls += 1
        return {
            "sn": "SIM-ASTRALL-SW01-001",
            "robot_online": True,
            "capabilities": {
                "core": {"control_actions": ["stop", "ptz_position", "ptz_stop",
                                             "media_library", "vendor_action"],
                         "ptz": {"channels": [
                             {"channel": 2, "name": "HM 可见光"},
                             {"channel": 3, "name": "HM 红外"}]}},
                "extensions": {"hmtd": {
                    "version": 1, "channels": [2, 3],
                    "actions": [{"name": "status"}, {"name": "temperature_capture"}]
                    + ([{"name": "temperature_mode"}]
                       if self.temperature_mode_declared else [])}},
            },
            "pose": {"x": 1.5, "y": 2.5, "yaw": 10.0, "valid": True,
                     "map_id": "map-1"},
            "osd": {"extensions": {"hmtd": {
                "enabled": True,
                "channels": [2, 3],
                "measurements": self._measurements(),
            }}},
        }

    def _measurements(self):
        measurements = {"position": {
            "status": "LIVE",
            "received_at": 1 if self.frozen_position_ts else self.status_calls,
            "age_ms": 2, "value": dict(self.ptz)}}
        if self.thermal_capture is not None:
            measurements["temperature_capture"] = {
                "status": "LIVE", "received_at": 1, "age_ms": 2,
                "value": dict(self.thermal_capture)}
        return measurements

    def streams(self):
        return {"scope": "loopback", "server": "RUNNING", "error": None,
                "streams": [
                    {"channel": 0, "name": "机器狗本体", "stream_id": "SN-0",
                     "state": "READY", "error": None, "rtsp_url": "x"},
                    {"channel": 2, "name": "云台可见光", "stream_id": "SN-2",
                     "state": "READY", "error": None, "rtsp_url": "x"},
                    {"channel": 3, "name": "云台红外", "stream_id": "SN-3",
                     "state": "READY", "error": None},
                ]}

    def media_list(self, **filters):
        self.media_filters = filters
        return {"total": 1, "items": [
            {"id": "f1", "file_name": "f1.jpg", "kind": "photo",
             "camera": {"type": "extension", "channel": 1},
             "state": "ready", "task_id": "task-1",
             "upload_state": "never", "created_at": 123, "size": 456},
        ]}

    def ai_result(self, result_id):
        return self.ai.get(result_id, {"detail": "not found"})

    def ai_results(self, **filters):
        return self.ai_list

    # ── 指令与回执 ──
    def submit(self, topic, envelope):
        self.submitted.append((topic, envelope))
        rid = envelope["id"]
        if self.http_override:
            status, body = self.http_override
            if callable(body):
                body = body(envelope)
            return {"status_code": status, "body": body or {}}
        action = envelope["action"]
        params = envelope["params"]
        if action == "ptz_position":
            if not self.force_ptz_stuck:
                for axis in ("p", "t", "z"):
                    if axis in params:
                        val = float(params[axis])
                        self.ptz[axis] = val % 360.0 if axis == "p" else val
            receipt = self._receipt(rid, "SUCCEEDED", True, "OK", "telemetry")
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
            receipt = self._override_or(rid, action, "SUCCEEDED", True, "OK", "telemetry")
        elif action == "ptz_center":
            self.ptz["p"] = 0.0
            self.ptz["t"] = 0.0
            receipt = self._override_or(rid, action, "SUCCEEDED", True, "OK", "telemetry")
        elif action == "ptz_zoom":
            direction = params.get("direction")
            duration = int(params.get("duration_ms", 300))
            if direction == "in":
                self.ptz["z"] = min(32.0, self.ptz["z"] + duration / 1000.0 * 4.0)
            elif direction == "out":
                self.ptz["z"] = max(1.0, self.ptz["z"] - duration / 1000.0 * 4.0)
            receipt = self._override_or(rid, action, "SUCCEEDED", True, "OK", "telemetry")
        elif action == "ptz_stop":
            receipt = self._receipt(rid, "SUCCEEDED", True, "OK", "gateway")
        elif action == "media_library":
            self._seq += 1
            fid = f"sim-file-{self._seq:04d}"
            self.files[fid] = JPEG
            receipt = self._receipt(
                rid, "SUCCEEDED", True, "OK", self.photo_evidence,
                data={"file_id": fid, "file_name": fid + ".jpg",
                      "pose": {"x": 1.5, "y": 2.5, "yaw": 10.0, "valid": True,
                               "map_id": "map-1"},
                      "ptz": dict(self.ptz)},
            )
        elif action == "vendor_action":
            receipt = self._receipt(rid, self.thermal_phase, False, "OK", "sdk")
        else:
            receipt = self._receipt(rid, "REJECTED", True,
                                    "ACTION_UNSUPPORTED", "gateway",
                                    message="unsupported")
        self.receipts[rid] = receipt
        return {"status_code": 200, "body": receipt}

    def _override_or(self, rid, action, phase, final, code, evidence):
        override = self.action_phases.get(action)
        if override:
            phase, final, code, evidence = override
        return self._receipt(rid, phase, final, code, evidence)

    def query(self, request_id, topic="control"):
        rid = request_id
        if self.thermal_vendor_event and rid in self.receipts:
            assoc = "another-request-id" if self.thermal_request_id_mismatch else rid
            body = {
                "version": "1.1", "event": "vendor_event",
                "namespace": "astrall", "name": "hmtd_temperature_result",
                "data": {"request_id": assoc, "result": {
                    "request_id": assoc, "type": "region",
                    "min_temperature": 30.1, "max_temperature": 42.5,
                    "average_temperature": 35.2, "sample_count": 12}},
            }
            return {"status_code": 200, "body": body}
        body = self.receipts.get(rid)
        if body is None:
            return None
        return {"status_code": 200, "body": body}

    def media_download(self, file_id, dest_path):
        path = Path(dest_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.files.get(file_id, JPEG))
        return str(path)

    @staticmethod
    def _receipt(rid, phase, final, code, evidence, *, message=None, data=None):
        return {
            "version": "1.1", "id": rid, "event": "command_result",
            "outcome": {"phase": phase, "final": final, "code": code,
                        "message": message, "evidence": evidence},
            "data": data or {},
        }


def _ctx(gw, tmp_path, **extra):
    db = store.Store(str(tmp_path / "adapter.db"))
    ctx = {
        "gw": gw,
        "store": db,
        "caps": caps.Caps(gw),
        "mission_id": "M-20261216-0001",
        "step_id": "recheck-01",
        "alert_id": "alert-garbage-001",
        "out_dir": str(tmp_path / "evidence"),
        "warnings": [],
    }
    ctx.update(extra)
    return ctx


def test_dispatch_unknown_tool_not_implemented(tmp_path):
    gw = FakeGw()
    out = handlers.dispatch("robot_move_body", {}, _ctx(gw, tmp_path))
    assert is_complete(out)
    assert out["phase"] == "REJECTED"
    assert out["final"] is True
    assert out["code"] == "ACTION_UNSUPPORTED"
    assert out["data"]["reason"] == "not_implemented"
    assert "not_implemented" in out["warnings"]


def test_observe_capabilities_streams_media(tmp_path):
    gw = FakeGw()
    ctx = _ctx(gw, tmp_path)

    cap = handlers.dispatch("robot_capabilities_get", {}, ctx)
    assert cap["phase"] == "SUCCEEDED" and cap["evidence"] == "gateway"
    assert cap["data"]["sn"] == "SIM-ASTRALL-SW01-001"
    assert cap["data"]["ptz_channels"] == [2, 3]
    assert cap["data"]["hmtd_enabled"] is True
    assert cap["data"]["online"] is True
    assert "media_library" in cap["data"]["control_actions"]
    assert isinstance(cap["data"]["fetched_at"], int)

    streams = handlers.dispatch("video_streams_get", {}, ctx)
    assert streams["data"]["server"] == "RUNNING"
    assert [s["channel"] for s in streams["data"]["streams"]] == [0, 2, 3]
    assert streams["data"]["streams"][0]["state"] == "READY"
    assert streams["data"]["streams"][0]["rtsp_url"] == "x"
    assert "source" in streams["data"]["streams"][0]

    media = handlers.dispatch("media_files_get",
                              {"page": 2, "page_size": 5, "task_id": "task-1",
                               "request_id": "req-1"}, ctx)
    assert gw.media_filters == {"page": 2, "page_size": 5, "task_id": "task-1",
                                "request_id": "req-1"}
    assert media["data"]["total"] == 1
    row = media["data"]["files"][0]
    assert row["file_name"] == "f1.jpg" and row["type"] == "photo"
    assert row["camera"] == {"type": "extension", "channel": 1}
    assert row["state"] == "ready" and row["task_id"] == "task-1"
    assert row["created_at"] == 123 and row["size_bytes"] == 456
    assert row["file_id"] == "f1"
    assert row["upload_state"] == "never"
    assert row["request_id"] is None


def test_observe_ai_results_single_strips_base64(tmp_path):
    gw = FakeGw()
    gw.ai["r1"] = {
        "result_id": "r1",
        "image": {"format": "jpeg", "base64": base64.b64encode(JPEG).decode()},
        "detections": [{"class_name": "garbage", "bbox": [1, 2, 3, 4]}],
        "pose": {"x": 1, "y": 2, "yaw": 3, "valid": True},
        "ptz": {"p": 0, "t": 0, "z": 1},
        "synthetic": True,
    }
    ctx = _ctx(gw, tmp_path)
    out = handlers.dispatch("ai_results_get", {"result_id": "r1"}, ctx)
    assert out["phase"] == "SUCCEEDED"
    data = out["data"]
    assert Path(data["image_path"]).is_file()
    assert data["detections"][0]["class_name"] == "garbage"
    assert "base64" not in json.dumps(out, ensure_ascii=False)


def test_observe_ai_results_list_has_no_image(tmp_path):
    gw = FakeGw()
    gw.ai_list = {"count": 3, "results": [
        {"result_id": "r1", "detections": [], "image": {"base64": "AAAA"}},
        {"result_id": "r2", "detections": []},
        {"result_id": "r3", "detections": []},
    ]}
    out = handlers.dispatch("ai_results_get", {"limit": 2}, _ctx(gw, tmp_path))
    assert out["data"]["count"] == 3
    assert [r["result_id"] for r in out["data"]["results"]] == ["r1", "r2"]
    assert "image" not in out["data"]["results"][0]
    assert "base64" not in json.dumps(out, ensure_ascii=False)


def test_ptz_position_invalid_params_no_submit(tmp_path):
    gw = FakeGw()
    ctx = _ctx(gw, tmp_path)
    out = handlers.dispatch("ptz_position_set", {"channel": 3, "z": 2}, ctx)
    assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"
    out2 = handlers.dispatch("ptz_position_set", {"channel": 2}, ctx)
    assert out2["code"] == "INVALID_PARAMS"
    assert gw.submitted == []


def test_ptz_position_capability_gate(tmp_path):
    gw = FakeGw()
    orig_status = gw.status

    def status_no_ch2():
        snap = orig_status()
        snap["capabilities"]["extensions"]["hmtd"]["channels"] = [3]
        snap["capabilities"]["core"]["ptz"]["channels"] = [{"channel": 3, "name": "HM 红外"}]
        return snap

    gw.status = status_no_ch2
    out = handlers.dispatch("ptz_position_set", {"channel": 2, "p": 10},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED"
    assert out["code"] == "ACTION_UNSUPPORTED"
    assert gw.submitted == []


def test_ptz_position_verifies_realtime_snapshot(tmp_path):
    gw = FakeGw()
    out = handlers.dispatch(
        "ptz_position_set",
        {"channel": 2, "p": 30, "t": -10, "z": 2}, _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    assert out["final"] is True and out["code"] == "OK"
    assert out["evidence"] == "telemetry"
    data = out["data"]
    assert data["settled"] is True
    assert data["target"] == {"p": 30.0, "t": -10.0, "z": 2.0}
    assert data["reported"]["p"] == 30.0
    assert data["delta"]["p"] == 0.0

    topic, env = gw.submitted[0]
    assert topic == "control"
    assert env["version"] == "1.1"
    assert env["action"] == "ptz_position"
    assert env["params"] == {"channel": 2, "p": 30.0, "t": -10.0, "z": 2.0}
    assert "mission_id" not in env["params"] and "step_id" not in env["params"]


def test_ptz_position_timeout_without_settling(tmp_path):
    gw = FakeGw()
    gw.force_ptz_stuck = True
    clock = FakeClock()
    ctx = _ctx(gw, tmp_path, clock=clock, sleeper=clock.sleep)
    out = handlers.dispatch("ptz_position_set", {"channel": 2, "p": 45}, ctx)
    assert out["phase"] == "TIMEOUT"
    assert out["code"] == "TIMEOUT"
    assert out["final"] is True and out["retryable"] is False
    assert out["data"]["settled"] is False
    assert gw.status_calls > 1  # 轮询实时状态快照，不是只看回执


def test_ptz_position_verify_false_marks_unverified_not_settled(tmp_path):
    gw = FakeGw()
    gw.force_ptz_stuck = True
    clock = FakeClock()
    ctx = _ctx(gw, tmp_path, clock=clock, sleeper=clock.sleep)
    out = handlers.dispatch("ptz_position_set",
                            {"channel": 2, "p": 30, "verify": False}, ctx)
    assert out["phase"] == "SUCCEEDED"
    assert out["data"]["settled"] is False
    assert "position_not_verified" in out["warnings"]


def test_ptz_position_dedup_reuses_request_id(tmp_path):
    gw = FakeGw()
    ctx = _ctx(gw, tmp_path)
    first = handlers.dispatch("ptz_position_set",
                              {"channel": 2, "p": 30}, ctx)
    second = handlers.dispatch("ptz_position_set",
                               {"channel": 2, "p": 30}, ctx)
    assert first["request_id"] == second["request_id"]
    assert len(gw.submitted) == 1
    assert second["phase"] == "SUCCEEDED"
    assert "dedup_reused" in second["warnings"]

    # 同一业务键即便调用方重新推导出不同目标，也返回原结果，不重发也不再验位
    before_calls = gw.status_calls
    third = handlers.dispatch("ptz_position_set",
                              {"channel": 2, "p": 45}, ctx)
    assert third["request_id"] == first["request_id"]
    assert third["phase"] == "SUCCEEDED"
    assert third["data"]["reported"]["p"] == 30.0
    assert len(gw.submitted) == 1
    assert gw.status_calls == before_calls


def test_ptz_position_failed_result_does_not_block_retry_with_same_business_key(tmp_path):
    """上次同业务键的结果明确失败时，不占用 60 秒幂等窗口；同参重试会重新下发。"""
    gw = FakeGw()
    ctx = _ctx(gw, tmp_path)
    gw.http_override = (429, {"code": "RATE_LIMITED", "message": "queue full"})
    first = handlers.dispatch("ptz_position_set", {"channel": 2, "p": 30}, ctx)
    assert first["phase"] == "FAILED"
    assert first["code"] == "RATE_LIMITED"
    assert len(gw.submitted) == 1

    gw.http_override = None
    second = handlers.dispatch("ptz_position_set", {"channel": 2, "p": 30}, ctx)
    assert second["phase"] == "SUCCEEDED"
    assert second["request_id"] != first["request_id"]
    assert "dedup_reused" not in second["warnings"]
    assert len(gw.submitted) == 2


def test_ptz_position_timeout_does_not_block_explicit_retry(tmp_path):
    """上一次超时（未确认成功）后，显式同参重试按新请求下发，不直接返回旧失败缓存。"""
    gw = FakeGw()
    gw.force_ptz_stuck = True
    clock = FakeClock()
    ctx = _ctx(gw, tmp_path, clock=clock, sleeper=clock.sleep)
    first = handlers.dispatch("ptz_position_set", {"channel": 2, "p": 30}, ctx)
    assert first["phase"] == "TIMEOUT"
    assert len(gw.submitted) == 1

    gw.force_ptz_stuck = False
    second = handlers.dispatch("ptz_position_set", {"channel": 2, "p": 30}, ctx)
    assert second["phase"] == "SUCCEEDED"
    assert second["request_id"] != first["request_id"]
    assert "dedup_reused" not in second["warnings"]
    assert len(gw.submitted) == 2


def test_ptz_move_short_lease_auto_stop_and_no_auto_retry(tmp_path):
    gw = FakeGw()
    out = handlers.dispatch(
        "ptz_move",
        {"channel": 2, "direction": "right", "duration_ms": 300, "speed": 20},
        _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED" and out["final"] is True
    assert out["retryable"] is False
    assert out["data"]["accepted"] is True
    assert out["data"]["stop"]["accepted"] is True
    actions = [env["action"] for _, env in gw.submitted]
    assert actions == ["ptz_move", "ptz_stop"]
    assert gw.submitted[0][1]["params"] == {
        "channel": 2, "direction": "right", "duration_ms": 300, "speed": 20}

    # 提交后一直非终态：只发一次 ptz_move，结束后仍补发 ptz_stop，不自动重发
    gw2 = FakeGw()
    gw2.action_phases["ptz_move"] = ("RUNNING", False, "OK", "gateway")
    clock = FakeClock()
    ctx = _ctx(gw2, tmp_path, clock=clock, sleeper=clock.sleep,
               step_id="recheck-02")
    timeout = handlers.dispatch(
        "ptz_move",
        {"channel": 2, "direction": "left", "duration_ms": 300}, ctx)
    assert timeout["phase"] == "TIMEOUT"
    assert timeout["code"] == "TIMEOUT"
    assert timeout["retryable"] is False
    actions2 = [env["action"] for _, env in gw2.submitted]
    assert actions2.count("ptz_move") == 1
    assert actions2.count("ptz_stop") == 1
    assert timeout["data"]["stop"]["accepted"] is True

    gw3 = FakeGw()
    bad = handlers.dispatch(
        "ptz_move", {"direction": "right", "duration_ms": 50}, _ctx(gw3, tmp_path))
    assert bad["phase"] == "REJECTED" and bad["code"] == "INVALID_PARAMS"
    assert bad["retryable"] is False
    assert gw3.submitted == []


def test_ptz_zoom_only_channel2_and_auto_stop(tmp_path):
    gw = FakeGw()
    bad = handlers.dispatch(
        "ptz_zoom", {"channel": 3, "direction": "in", "duration_ms": 300},
        _ctx(gw, tmp_path))
    assert bad["phase"] == "REJECTED" and bad["code"] == "INVALID_PARAMS"
    assert gw.submitted == []

    out = handlers.dispatch(
        "ptz_zoom", {"channel": 2, "direction": "in", "duration_ms": 300},
        _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED" and out["retryable"] is False
    assert out["data"]["accepted"] is True and out["data"]["stop"]["accepted"] is True
    actions = [env["action"] for _, env in gw.submitted]
    assert actions == ["ptz_zoom", "ptz_stop"]

    gw2 = FakeGw()
    stop_out = handlers.dispatch(
        "ptz_zoom", {"channel": 2, "direction": "stop"},
        _ctx(gw2, tmp_path, step_id="recheck-02"))
    assert stop_out["phase"] == "SUCCEEDED"
    assert stop_out["data"]["duration_ms"] is None
    assert [env["action"] for _, env in gw2.submitted] == ["ptz_zoom"]
    assert gw2.submitted[0][1]["params"] == {"channel": 2, "direction": "stop"}


def test_ptz_center_requires_fresh_stable_telemetry(tmp_path):
    gw = FakeGw()
    gw.ptz = {"p": 45.0, "t": 20.0, "z": 2.0}
    clock = FakeClock()
    ctx = _ctx(gw, tmp_path, clock=clock, sleeper=clock.sleep)
    out = handlers.dispatch("ptz_center", {"channel": 3}, ctx)
    assert out["phase"] == "SUCCEEDED" and out["final"] is True
    assert out["evidence"] == "telemetry"
    assert out["data"]["settled"] is True
    assert out["data"]["reported"]["p"] == 0.0
    assert out["data"]["reported"]["t"] == 0.0
    assert [env["action"] for _, env in gw.submitted] == ["ptz_center"]
    assert gw.submitted[0][1]["params"] == {"channel": 3}

    gw2 = FakeGw()
    gw2.frozen_position_ts = True
    clock2 = FakeClock()
    timeout = handlers.dispatch(
        "ptz_center", {"channel": 2},
        _ctx(gw2, tmp_path, clock=clock2, sleeper=clock2.sleep,
             step_id="recheck-02"))
    assert timeout["phase"] == "TIMEOUT"
    assert timeout["code"] == "TIMEOUT"
    assert timeout["retryable"] is False
    assert timeout["data"]["settled"] is False
    assert [env["action"] for _, env in gw2.submitted] == ["ptz_center"]


def test_ptz_stop_and_http_error_mapping(tmp_path):
    gw = FakeGw()
    out = handlers.dispatch("ptz_stop", {}, _ctx(gw, tmp_path))
    assert out["data"]["accepted"] is True
    assert gw.submitted[-1][1]["params"] == {"channel": 2}

    gw2 = FakeGw()
    gw2.http_override = (403, {"detail": "forbidden"})
    out2 = handlers.dispatch("ptz_stop", {}, _ctx(gw2, tmp_path, step_id="s2"))
    assert out2["phase"] == "REJECTED"
    assert out2["code"] == "PRECONDITION_FAILED"
    assert "非本机访问" in (out2["message"] or "")

    gw3 = FakeGw()
    gw3.http_override = (429, {"detail": "queue full"})
    out3 = handlers.dispatch("ptz_stop", {}, _ctx(gw3, tmp_path, step_id="s3"))
    assert out3["code"] == "RATE_LIMITED" and out3["retryable"] is True

    gw4 = FakeGw()
    gw4.http_override = (504, {"detail": "dispatch timeout"})
    out4 = handlers.dispatch("ptz_stop", {}, _ctx(gw4, tmp_path, step_id="s4"))
    assert out4["code"] == "TIMEOUT" and out4["retryable"] is False


def test_photo_success_downloads_and_hashes(tmp_path):
    gw = FakeGw()
    out = handlers.dispatch("photo_capture", {"camera_channel": 1},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED" and out["final"] is True
    data = out["data"]
    assert data["file_id"].startswith("sim-file-")
    local = Path(data["local_path"])
    assert local.is_file()
    assert data["sha256"] == hashlib.sha256(local.read_bytes()).hexdigest()
    assert data["ptz"]["p"] == 0.0
    assert data["pose"]["map_id"] == "map-1"
    action = gw.submitted[0][1]["action"]
    params = gw.submitted[0][1]["params"]
    assert action == "media_library"
    assert params == {"operation": "photo",
                      "camera": {"type": "extension", "channel": 1}}


def test_photo_rejects_k40t_and_missing_file_id(tmp_path):
    gw = FakeGw()
    out = handlers.dispatch("photo_capture", {"camera_channel": 0},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"
    assert gw.submitted == []

    gw2 = FakeGw()
    gw2.http_override = (200, {
        "version": "1.1", "id": "placeholder", "event": "command_result",
        "outcome": {"phase": "SUCCEEDED", "final": True, "code": "OK",
                    "message": None, "evidence": "server"},
        "data": {},
    })

    def fix_id(env):
        return {
            "version": "1.1", "id": env["id"], "event": "command_result",
            "outcome": {"phase": "SUCCEEDED", "final": True, "code": "OK",
                        "message": None, "evidence": "server"},
            "data": {},
        }

    gw2.http_override = (200, fix_id)
    out2 = handlers.dispatch("photo_capture", {"camera_channel": 1},
                             _ctx(gw2, tmp_path, step_id="s2"))
    assert out2["phase"] == "FAILED"
    assert out2["code"] == "MEDIA_FAILED" and out2["retryable"] is True


def test_thermal_success_by_request_id(tmp_path):
    gw = FakeGw()
    gw.thermal_vendor_event = True
    out = handlers.dispatch(
        "thermal_measure_once",
        {"type": "region", "points": [420, 610, 600, 700]},
        _ctx(gw, tmp_path),
    )
    assert out["phase"] == "SUCCEEDED" and out["code"] == "OK"
    assert out["data"] == {"request_id": out["request_id"], "min": 30.1,
                           "max": 42.5, "average": 35.2, "sample_count": 12}
    params = gw.submitted[0][1]["params"]
    assert params["namespace"] == "hmtd"
    assert params["name"] == "temperature_capture"
    assert params["arguments"] == {
        "type": "region",
        "points": [{"x": 420, "y": 610}, {"x": 600, "y": 700}],
    }


def test_thermal_mismatch_and_validation(tmp_path):
    gw = FakeGw()
    clock = FakeClock()
    out = handlers.dispatch(
        "thermal_measure_once", {"type": "point", "points": [500, 500]},
        _ctx(gw, tmp_path, clock=clock, sleeper=clock.sleep))
    assert out["phase"] == "TIMEOUT"
    assert out["code"] == "TIMEOUT" and out["retryable"] is False
    assert gw.submitted[-1][1]["params"]["arguments"]["points"] == [
        {"x": 500, "y": 500}]

    gw2 = FakeGw()
    out2 = handlers.dispatch(
        "thermal_measure_once", {"type": "region", "points": [1, 2, 3]},
        _ctx(gw2, tmp_path, step_id="s2"))
    assert out2["phase"] == "REJECTED" and out2["code"] == "INVALID_PARAMS"
    assert gw2.submitted == []


def test_thermal_falls_back_to_status_temperature_capture(tmp_path):
    """本地查询只给 command_result、没有厂商事件时，从状态快照的
    temperature_capture 测量项按 request_id 取结果。"""
    gw = FakeGw()

    def submit(topic, env):
        gw.submitted.append((topic, env))
        rid = env["id"]
        receipt = FakeGw._receipt(rid, "SUCCEEDED", True, "OK", "gateway")
        gw.receipts[rid] = receipt
        gw.thermal_capture = {
            "request_id": rid, "type": "point",
            "min_temperature": 30.1, "max_temperature": 30.1,
            "average_temperature": 30.1, "sample_count": 1,
        }
        return {"status_code": 200, "body": receipt}

    gw.submit = submit
    out = handlers.dispatch(
        "thermal_measure_once", {"type": "point", "points": [500, 500]},
        _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED" and out["code"] == "OK"
    assert out["evidence"] == "telemetry"
    assert out["data"]["max"] == 30.1 and out["data"]["sample_count"] == 1
    assert "hmtd_position_unavailable" not in out["warnings"]


def test_thermal_status_fallback_rejects_other_request_id(tmp_path):
    gw = FakeGw()

    def submit(topic, env):
        gw.submitted.append((topic, env))
        rid = env["id"]
        receipt = FakeGw._receipt(rid, "SUCCEEDED", True, "OK", "gateway")
        gw.receipts[rid] = receipt
        gw.thermal_capture = {
            "request_id": "another-request-id", "type": "point",
            "min_temperature": 30.1, "max_temperature": 30.1,
            "average_temperature": 30.1, "sample_count": 1,
        }
        return {"status_code": 200, "body": receipt}

    gw.submit = submit
    clock = FakeClock()
    out = handlers.dispatch(
        "thermal_measure_once", {"type": "point", "points": [500, 500]},
        _ctx(gw, tmp_path, clock=clock, sleeper=clock.sleep))
    assert out["phase"] == "TIMEOUT" and out["code"] == "TIMEOUT"


def test_submit_timeout_is_unknown_not_retryable(tmp_path):
    from resources.tools._robot.local_http import GatewayError
    gw = FakeGw()

    def raise_timeout(topic, env):
        raise GatewayError("read timeout", timed_out=True)

    gw.submit = raise_timeout
    out = handlers.dispatch("ptz_stop", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "TIMEOUT"
    assert out["code"] == "TIMEOUT"
    assert out["retryable"] is False


def test_observe_ai_results_fetches_groups_like_real_gateway(tmp_path):
    gw = FakeGw()
    gw.ai_list = {"groups": [
        {"model_id": "m1", "task_id": "t1", "count": 1},
        {"model_id": "m2", "task_id": "t2", "count": 1},
    ], "results": [], "retention": "最近200条 / 32 MiB"}
    calls = []

    def ai_results(**filters):
        if not filters:
            return gw.ai_list
        calls.append(filters)
        if filters.get("model_id") == "m1":
            return {"results": [{"result_id": "r1", "model_id": "m1",
                                 "task_id": "t1", "detections": [],
                                 "pose": {}, "ptz": {}}]}
        return {"results": [{"result_id": "r2", "model_id": "m2",
                             "task_id": "t2", "detections": [],
                             "pose": {}, "ptz": {"p": 1.0}}]}

    gw.ai_results = ai_results
    ctx = _ctx(gw, tmp_path)
    out = handlers.dispatch("ai_results_get", {"limit": 5}, ctx)
    assert out["phase"] == "SUCCEEDED"
    assert out["data"]["count"] == 2
    assert [r["result_id"] for r in out["data"]["results"]] == ["r1", "r2"]
    assert calls == [{"model_id": "m1", "task_id": "t1"},
                     {"model_id": "m2", "task_id": "t2"}]


def test_follow_stop_does_not_overwrite_step_policy_decision(tmp_path):
    for action, params in (
        ("ptz_move", {"channel": 2, "direction": "right",
                      "duration_ms": 300, "speed": 20}),
        ("ptz_zoom", {"channel": 2, "direction": "in", "duration_ms": 300}),
    ):
        gw = FakeGw()
        ctx = _ctx(gw, tmp_path, alert_id=f"alert-{action}", step_id="s1")
        out = handlers.dispatch(action, params, ctx)
        assert out["phase"] == "SUCCEEDED", action
        assert ctx["_policy_decision"]["action"] == action
        assert ctx["_policy_decision"]["risk"] == "R1"
        actions = [env["action"] for _, env in gw.submitted]
        assert action in actions and "ptz_stop" in actions


def _jpeg_with_exif_description(description: str) -> bytes:
    desc_bytes = description.encode("utf-8") + b"\x00"
    data_offset = 8 + 2 + 12 + 4
    ifd = (1).to_bytes(2, "little")
    ifd += (0x010E).to_bytes(2, "little") + (2).to_bytes(2, "little")
    ifd += len(desc_bytes).to_bytes(4, "little") + data_offset.to_bytes(4, "little")
    ifd += (0).to_bytes(4, "little")
    tiff = b"II" + (42).to_bytes(2, "little") + (8).to_bytes(4, "little") + ifd + desc_bytes
    payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    return b"\xff\xd8" + app1 + b"\xff\xd9"


def test_photo_uses_exif_capture_pose_ptz_and_marks_synthetic(tmp_path, monkeypatch):
    from resources.tools._robot.handlers import ptz as ptz_handlers
    desc = {
        "version": 1, "ts": 1797730338351,
        "pose": {"x": -7.35, "y": 5.68, "z": -0.69, "yaw": 1.57,
                 "valid": True, "frame": "platform_map", "yaw_unit": "rad",
                 "source_time": 1, "map_id": "exif-map"},
        "ptz": {"channel": 2, "p": 12.5, "t": -4.0, "z": 2.0,
                "valid": True, "angle_unit": "deg", "zoom_unit": "ratio",
                "source_time": 2},
        "extensions": {"task_id": "task-exif"},
        "synthetic": True,
    }
    jpeg = _jpeg_with_exif_description(json.dumps(desc, ensure_ascii=False))

    def fake_download(gw, file_id, out_dir, store=None, retry=1):
        path = Path(out_dir) / f"{file_id}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(jpeg)
        return {"file_id": file_id, "local_path": str(path),
                "sha256": hashlib.sha256(jpeg).hexdigest(), "size": len(jpeg),
                "download_state": "DOWNLOADED"}

    monkeypatch.setattr(ptz_handlers.media, "download", fake_download)
    gw = FakeGw()
    out = handlers.dispatch("photo_capture", {"camera_channel": 1}, _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    data = out["data"]
    # EXIF 拍摄时刻 pose/ptz 覆盖回执的 map-1 / p=0.0
    assert data["pose"]["x"] == -7.35 and data["pose"]["map_id"] == "exif-map"
    assert data["ptz"]["p"] == 12.5 and data["ptz"]["t"] == -4.0
    assert data["exif"]["extensions"]["task_id"] == "task-exif"
    assert data["synthetic"] is True
    assert "synthetic_media" in out["warnings"]


def test_photo_download_failure_keeps_capture_success(tmp_path, monkeypatch):
    """回执成功拿到 file_id 后下载失败：拍照步骤仍算成功，下载失败另记。"""
    from resources.tools._robot import media as robot_media
    from resources.tools._robot.handlers import ptz as ptz_handlers

    def fail_download(gw, file_id, out_dir, store=None, retry=1):
        raise robot_media.MediaError("download broken")

    monkeypatch.setattr(ptz_handlers.media, "download", fail_download)
    gw = FakeGw()
    out = handlers.dispatch("photo_capture", {"camera_channel": 1},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED" and out["final"] is True
    assert out["retryable"] is False
    assert out["data"]["file_id"].startswith("sim-file-")
    assert out["data"]["local_path"] is None and out["data"]["sha256"] is None
    assert out["data"]["download_state"] == "FAILED"
    assert out["data"]["download_error"] == "download broken"
    assert "media_download_failed" in out["warnings"]


def test_photo_exif_ptz_invalid_falls_back_to_receipt(tmp_path, monkeypatch):
    from resources.tools._robot.handlers import ptz as ptz_handlers
    desc = {
        "version": 1, "ts": 1,
        "pose": {"x": 1.0, "y": 2.0, "z": 0.0, "yaw": 0.1, "valid": True,
                 "map_id": "m"},
        "ptz": {"channel": 2, "p": 10.0, "t": -5.0, "z": 2.0, "valid": False},
    }
    jpeg = _jpeg_with_exif_description(json.dumps(desc, ensure_ascii=False))

    def fake_download(gw, file_id, out_dir, store=None, retry=1):
        path = Path(out_dir) / f"{file_id}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(jpeg)
        return {"file_id": file_id, "local_path": str(path),
                "sha256": hashlib.sha256(jpeg).hexdigest(), "size": len(jpeg),
                "download_state": "DOWNLOADED"}

    monkeypatch.setattr(ptz_handlers.media, "download", fake_download)
    gw = FakeGw()
    out = handlers.dispatch("photo_capture", {"camera_channel": 1},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    assert "exif_ptz_invalid" in out["warnings"]
    # 回退到回执的 ptz（FakeGw 拍照时的云台角度），而不是 EXIF 里 invalid 的 10/-5/2
    assert out["data"]["ptz"] == {"p": 0.0, "t": 0.0, "z": 1.0}


def test_thermal_switches_expert_mode_before_capture(tmp_path):
    gw = FakeGw()
    gw.temperature_mode_declared = True
    gw.thermal_vendor_event = True

    def submit(topic, env):
        gw.submitted.append((topic, env))
        rid = env["id"]
        name = (env.get("params") or {}).get("name")
        if name == "temperature_mode":
            receipt = FakeGw._receipt(rid, "SUCCEEDED", True, "OK", "sdk")
        else:
            receipt = FakeGw._receipt(rid, "RUNNING", False, "OK", "sdk")
        gw.receipts[rid] = receipt
        return {"status_code": 200, "body": receipt}

    gw.submit = submit
    out = handlers.dispatch(
        "thermal_measure_once", {"type": "point", "points": [500, 500]},
        _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED" and out["code"] == "OK"
    assert "temperature_mode_not_confirmed" not in out["warnings"]
    submits = [env["params"] for _, env in gw.submitted
               if env["action"] == "vendor_action"]
    assert [p.get("name") for p in submits] == ["temperature_mode", "temperature_capture"]
    assert submits[0]["namespace"] == "hmtd"
    assert submits[0]["arguments"] == {"mode": "expert"}


def test_ptz_position_requires_fresh_telemetry_after_command(tmp_path):
    gw = FakeGw()
    gw.frozen_position_ts = True
    clock = FakeClock()
    out = handlers.dispatch("ptz_position_set", {"channel": 2, "p": 30},
                            _ctx(gw, tmp_path, clock=clock, sleeper=clock.sleep))
    assert out["phase"] == "TIMEOUT" and out["code"] == "TIMEOUT"
    assert out["data"]["settled"] is False

    gw2 = FakeGw()
    out2 = handlers.dispatch("ptz_position_set", {"channel": 2, "p": 30},
                             _ctx(gw2, tmp_path, step_id="s2"))
    assert out2["phase"] == "SUCCEEDED" and out2["data"]["settled"] is True


def test_poll_terminal_maps_http_error_status(tmp_path):
    gw = FakeGw()
    gw.query = lambda request_id, topic="control": {
        "status_code": 403, "body": {"code": "LOCAL_ONLY"}}
    out = handlers.dispatch(
        "thermal_measure_once", {"type": "point", "points": [500, 500]},
        _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED"
    assert out["code"] == "PRECONDITION_FAILED"
    assert "非本机访问" in (out["message"] or "")


def test_missing_evidence_receipt_is_not_treated_as_gateway_success(tmp_path):
    """网关回执缺 evidence 时不补 gateway；ptz_move 这类接受 gateway 的动作也不能判达标。"""
    from resources.tools._robot.handlers import ptz as ptz_handlers

    norm = ptz_handlers._normalize_receipt(
        {"id": "r-evid", "outcome": {"phase": "SUCCEEDED", "final": True, "code": "OK"}},
        "r-evid",
    )
    assert norm["outcome"].get("evidence") is None

    gw = FakeGw()
    gw.action_phases["ptz_move"] = ("SUCCEEDED", True, "OK", None)
    out = handlers.dispatch("ptz_move", {"channel": 2, "direction": "up", "duration_ms": 100},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    assert out["evidence"] is None


def test_success_receipt_without_code_is_not_treated_as_success(tmp_path):
    """终态 phase=SUCCEEDED 但缺 code：降级为 FAILED + INTERNAL_ERROR，不伪造 accepted。"""
    gw = FakeGw()
    gw.action_phases["ptz_move"] = ("SUCCEEDED", True, None, "telemetry")
    out = handlers.dispatch("ptz_move", {"channel": 2, "direction": "up", "duration_ms": 100},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED"
    assert out["code"] == "INTERNAL_ERROR"
    assert "回执缺少 code" in (out["message"] or "")
    assert out["evidence"] == "telemetry"
    assert out["data"]["accepted"] is False

    # 终态 SUCCEEDED 但错误码：未知 code 经归一化落 INTERNAL_ERROR，阶段降级为 FAILED
    gw2 = FakeGw()
    gw2.action_phases["ptz_move"] = ("SUCCEEDED", True, "WHATEVER", "telemetry")
    out2 = handlers.dispatch("ptz_move", {"channel": 2, "direction": "up", "duration_ms": 100},
                             _ctx(gw2, tmp_path))
    assert out2["phase"] == "FAILED"
    assert out2["code"] == "INTERNAL_ERROR"
    assert "回执 code 非 OK" in (out2["message"] or "")
