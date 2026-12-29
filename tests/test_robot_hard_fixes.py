"""合并前内部安全/逻辑硬问题回归测试（全部离线：假网关桩 + tmp_path + 假时钟，不读 gitignored 样例目录）。"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import (  # noqa: E402
    actions, caps, config, handlers, local_http, media, policy, store,
)

PTZ_TOOL_PY = ROOT / "resources/tools/implementations/ptz-closed-loop-control/tool.py"


class FakeClock:
    def __init__(self):
        self.t = time.time()

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += max(float(s), 0.05)


def _snap(channels=(2, 3), ch_actions=None, control_actions=None):
    ch_actions = ch_actions or {
        2: ["ptz_position", "ptz_move", "ptz_stop", "ptz_center", "ptz_zoom"],
        3: ["ptz_position", "ptz_move", "ptz_stop", "ptz_center"],
    }
    control_actions = control_actions if control_actions is not None else [
        "media_library", "vendor_action", "ptz_position", "ptz_move", "ptz_stop",
        "ptz_center", "ptz_zoom",
    ]
    return {
        "sn": "FAKE-SN-001",
        "capabilities": {
            "core": {
                "ptz": {"channels": [{"channel": c, "actions": ch_actions.get(c, [])} for c in channels]},
                "control_actions": control_actions,
            },
            "extensions": {
                "hmtd": {
                    "channels": list(channels),
                    "actions": [{"name": "temperature_capture"}, {"name": "temperature_mode"}],
                }
            },
        },
        "osd": {
            "extensions": {
                "hmtd": {
                    "measurements": {
                        "position": {
                            "status": "LIVE", "received_at": int(time.time() * 1000),
                            "value": {"p": 0.0, "t": 0.0, "z": 1.0},
                        }
                    }
                }
            }
        },
    }


class _CapsObj:
    def __init__(self, snap):
        self._snap = snap

    def get(self):
        return self._snap


def _base_ctx(gw, tmp_path, **kw):
    db = store.Store(str(tmp_path / "adapter.db"))
    ctx = {
        "gw": gw, "store": db, "caps": _CapsObj(_snap()),
        "mission_id": "M-test", "alert_id": "al-test", "step_id": "step-1",
        "warnings": [], "out_dir": str(tmp_path / "out"),
    }
    ctx.update(kw)
    return ctx


# ── R1 测温严格 request_id 关联与非协议直提清理 ────────────


class _ThermalGw:
    def __init__(self, submit_body_fn=None, query_body=None, snap=None):
        self.submits = []
        self.submit_body_fn = submit_body_fn
        self.query_body = query_body
        self.snap = snap or _snap()

    def status(self):
        return self.snap

    def submit(self, topic, env):
        self.submits.append(env)
        rid = env["id"]
        if self.submit_body_fn is not None:
            body = self.submit_body_fn(rid)
        else:
            body = {"id": rid, "outcome": {
                "phase": "RUNNING", "final": False, "code": "OK", "evidence": "gateway"}, "data": {}}
        return {"status_code": 200, "body": body}

    def query(self, rid, topic="control"):
        if self.query_body is None:
            return None
        body = self.query_body(rid) if callable(self.query_body) else self.query_body
        return {"status_code": 200, "body": body} if body is not None else None


def test_thermal_rejects_wrong_or_missing_request_id_stats(tmp_path):
    # 非终态 RUNNING 回执 data 携带异 request_id 的统计：不得认领为本次成功
    def body_fn(rid):
        return {"id": rid, "outcome": {"phase": "RUNNING", "final": False, "code": "OK", "evidence": "gateway"},
                "data": {"request_id": "OTHER-OLD", "min_temperature": 50.1, "max_temperature": 66.6}}
    gw = _ThermalGw(submit_body_fn=body_fn)
    fc = FakeClock()
    out = handlers.dispatch("thermal_measure_once", {"type": "point", "points": [500, 500]},
                            _base_ctx(gw, tmp_path, clock=fc.now, sleeper=fc.sleep))
    assert out["phase"] == "TIMEOUT" and out["code"] == "TIMEOUT"

    # vendor_event 完全缺 request_id：不认领
    ev_no_rid = {"event": "vendor_event", "name": "hmtd_temperature_result",
                 "data": {"result": {"min_temperature": 88.8, "max_temperature": 90.0}}}
    gw2 = _ThermalGw(query_body=ev_no_rid)
    fc2 = FakeClock()
    out2 = handlers.dispatch("thermal_measure_once", {"type": "point", "points": [500, 500]},
                             _base_ctx(gw2, tmp_path, clock=fc2.now, sleeper=fc2.sleep, step_id="s2"))
    assert out2["phase"] == "TIMEOUT"

    # 非测温事件即使带 data.result 也不认领
    ev_wrong_name = {"event": "vendor_event", "name": "other_event",
                     "data": {"request_id": "WILL-SET", "result": {
                         "request_id": None, "min_temperature": 88.8}}}
    gw3 = _ThermalGw(query_body=lambda rid: {
        **ev_wrong_name, "data": {"request_id": rid, "result": {"min_temperature": 88.8}}})
    fc3 = FakeClock()
    out3 = handlers.dispatch("thermal_measure_once", {"type": "point", "points": [500, 500]},
                             _base_ctx(gw3, tmp_path, clock=fc3.now, sleeper=fc3.sleep, step_id="s3"))
    assert out3["phase"] == "TIMEOUT"


def test_thermal_official_vendor_event_matching_rid_succeeds(tmp_path):
    def query_fn(rid):
        return {
            "event": "vendor_event", "namespace": "astrall", "name": "hmtd_temperature_result",
            "data": {"request_id": rid, "result": {
                "request_id": rid, "min_temperature": 30.12, "max_temperature": 30.12,
                "average_temperature": 30.12, "sample_count": 1, "measured_at": int(time.time() * 1000)}},
        }
    gw = _ThermalGw(query_body=query_fn)
    out = handlers.dispatch("thermal_measure_once", {"type": "point", "points": [500, 500]},
                            _base_ctx(gw, tmp_path, step_id="ok"))
    assert (out["phase"], out["final"], out["code"]) == ("SUCCEEDED", True, "OK")
    assert out["evidence"] == "gateway"
    assert set(out["data"].keys()) == {"request_id", "min", "max", "average", "sample_count",
                                       "evidence_source"}
    assert out["data"]["evidence_source"] == "vendor_event"
    assert out["data"]["min"] == 30.12 and out["data"]["request_id"] == out["request_id"]


def test_thermal_prep_not_deduped_without_saved_result(tmp_path):
    """已取消预切 expert：同一业务键 60s 内重试时不得再出现 temperature_mode 准备报文。"""
    snap = _snap()
    gw = _ThermalGw(snap=snap)
    fc = FakeClock()
    ctx1 = _base_ctx(gw, tmp_path, clock=fc.now, sleeper=fc.sleep, alert_id="al-prep", step_id="fixed-step")
    ctx2 = dict(ctx1, warnings=[])
    handlers.dispatch("thermal_measure_once", {"type": "point", "points": [100, 100]}, ctx1)
    fc.t += 1.0
    handlers.dispatch("thermal_measure_once", {"type": "point", "points": [100, 100]}, ctx2)
    names = [s.get("params", {}).get("name") for s in gw.submits]
    assert names and "temperature_mode" not in names
    cap_ids = [s["id"] for s in gw.submits if s.get("params", {}).get("name") == "temperature_capture"]
    assert len(cap_ids) == 2 and len(set(cap_ids)) == 2  # 第一次结果未成功，60s 内重试按新请求真实下发


def test_photo_download_failed_does_not_hold_success_dedup(tmp_path, monkeypatch):
    gw = _ThermalGw()

    class _GwPhoto(_ThermalGw):
        def submit(self, topic, env):
            if env["action"] == "media_library":
                rid = env["id"]
                return {"status_code": 200, "body": {"id": rid, "outcome": {
                    "phase": "SUCCEEDED", "final": True, "code": "OK", "evidence": "gateway"},
                    "data": {"file_id": f"f-{rid}", "file_name": "a.jpg"}}}
            return super().submit(topic, env)

    gw = _GwPhoto()
    dl_calls = []
    def fail_dl(*a, **kw):
        dl_calls.append(1)
        raise media.MediaError("transient network error")
    monkeypatch.setattr(media, "download", fail_dl)

    c1 = _base_ctx(gw, tmp_path, alert_id="al-photo", step_id="ph-step")
    r1 = handlers.dispatch("photo_capture", {"camera_channel": 1}, c1)
    r2 = handlers.dispatch("photo_capture", {"camera_channel": 1}, c1)
    assert r1["data"]["download_state"] == "FAILED" and r2["data"]["download_state"] == "FAILED"
    assert len(dl_calls) == 2  # 第二次真实重试下载，不返回成功幂等缓存
    assert r1["request_id"] != r2["request_id"] or "dedup_reused" not in (r2.get("warnings") or [])


# ── R2 / R3 / R4 / R10 工具步骤循环（真实 tool.execute + 真 policy/dispatch/store + 假时钟） ──


def _load_ptz_tool():
    spec = importlib.util.spec_from_file_location(f"ptz_tool_fix_{time.time_ns()}", PTZ_TOOL_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _ToolSimGw:
    """模拟网关：记录全部控制报文；支持按动作返回指定回执，其余即时成功且位置随目标更新。"""

    def __init__(self, snap, override=None):
        self.snap = snap
        self.override = override or {}  # action -> (phase, code)
        self.submits = []
        self.target = {"p": 0.0, "t": 0.0, "z": 1.0}
        self.seq = 0

    def status(self):
        s = json.loads(json.dumps(self.snap))
        m = s["osd"]["extensions"]["hmtd"]["measurements"]["position"]
        m["value"] = dict(self.target)
        self.seq += 1
        m["received_at"] = int(time.time() * 1000) + self.seq * 50
        m["status"] = "LIVE"
        return s

    def submit(self, topic, env):
        self.submits.append(env)
        rid = env["id"]
        act = env["action"]
        prm = env.get("params") or {}
        if act in self.override:
            phase, code = self.override[act]
            return {"status_code": 200, "body": {"id": rid, "outcome": {
                "phase": phase, "final": True, "code": code,
                "evidence": "gateway", "message": "injected"}, "data": {}}}
        if act == "ptz_position":
            for k in ("p", "t", "z"):
                if k in prm:
                    self.target[k] = prm[k]
        elif act == "ptz_center":
            self.target = {"p": 0.0, "t": 0.0, "z": 1.0}
        if act == "media_library":
            return {"status_code": 200, "body": {"id": rid, "outcome": {
                "phase": "SUCCEEDED", "final": True, "code": "OK", "evidence": "gateway"},
                "data": {"file_id": f"file-{len(self.submits)}", "file_name": "p.jpg"}}}
        return {"status_code": 200, "body": {"id": rid, "outcome": {
            "phase": "SUCCEEDED", "final": True, "code": "OK", "evidence": "sdk"}, "data": {}}}

    def query(self, rid, topic="control"):
        return None


def _run_tool_main(tmp_path, kwargs, gw, monkeypatch, dl_side_effect=None):
    mod = _load_ptz_tool()
    monkeypatch.setattr(mod.config, "load", lambda **kw: config.RobotConfig(
        gateway_url="http://127.0.0.1:8088", token="tok", hmtd_ws=False))
    monkeypatch.setattr(mod.local_http, "LocalGateway", lambda *a, **kw: gw)
    monkeypatch.setattr(mod, "_robot_data_dir", lambda: tmp_path)
    monkeypatch.setattr(mod, "_out_dir", lambda *a, **kw: tmp_path / "out")
    monkeypatch.setattr(mod, "STEP_INTERVAL_S", 0)
    if dl_side_effect is not None:
        monkeypatch.setattr(media, "download", dl_side_effect)
    else:
        def ok_dl(gw_arg, file_id, out_dir, **kw):
            p = Path(out_dir) / f"{file_id}.jpg"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\xff\xd8fake\xff\xd9")
            return {"file_id": file_id, "local_path": str(p), "sha256": "0" * 64,
                    "size": 10, "download_state": "DOWNLOADED"}
        monkeypatch.setattr(media, "download", ok_dl)
    fc = FakeClock()
    with patch("time.monotonic", fc.now), patch("time.sleep", fc.sleep):
        ret = mod.execute(**kwargs)
    return ret["status"], json.loads(ret["data"]["text"])


def test_operate_retry_cleanup_actually_resends_stop_and_center(tmp_path, monkeypatch):
    tmp = tmp_path / "shared"
    tmp.mkdir()
    gw = _ToolSimGw(_snap(), override={"ptz_position": ("REJECTED", "SDK_REJECTED")})
    st1, rep1 = _run_tool_main(tmp, {"mode": "operate", "action": "position", "channel": 2, "pan_deg": 30}, gw, monkeypatch)
    submits1 = len(gw.submits)
    st2, rep2 = _run_tool_main(tmp, {"mode": "operate", "action": "position", "channel": 2, "pan_deg": 30}, gw, monkeypatch)
    new_actions = [s["action"] for s in gw.submits[submits1:]]
    assert st1 == "failed" and st2 == "failed"
    assert "ptz_stop" in new_actions and "ptz_center" in new_actions
    c1, c2 = rep1["cleanup"][0], rep2["cleanup"][0]
    assert c2["stop"]["request_id"] != c1["stop"]["request_id"]


def test_abort_on_local_priority_stops_without_center_or_followups(tmp_path, monkeypatch):
    gw = _ToolSimGw(_snap(), override={"ptz_center": ("REJECTED", "LOCAL_PRIORITY")})
    st, rep = _run_tool_main(tmp_path, {"mode": "test", "channels": "2", "include_photo": False}, gw, monkeypatch)
    assert st == "failed"
    assert rep["aborted"] is True and rep["chain_ok"] is False
    actions_sent = [s["action"] for s in gw.submits]
    # steps[0] 是 capabilities 只读查询，steps[1] 是触发让渡的 ptz_center（已尝试），steps[2:] 才应全部跳过
    assert rep["steps"][0]["tool_id"] == "robot_capabilities_get"
    assert actions_sent == ["ptz_center"]
    assert all(s.get("skipped") for s in rep["steps"][2:])


def test_operate_position_failure_skips_dependent_photo(tmp_path, monkeypatch):
    gw = _ToolSimGw(_snap(), override={"ptz_position": ("REJECTED", "CONTROL_OCCUPIED")})
    st, rep = _run_tool_main(
        tmp_path, {"mode": "operate", "action": "position", "channel": 2, "pan_deg": 120, "photo_after": True},
        gw, monkeypatch)
    assert st == "failed"
    assert [s["action"] for s in gw.submits] == ["ptz_position"]  # 无 media_library 错误位姿拍照
    assert rep["steps"][1]["skipped"] is True


def test_capability_scope_and_channel_skip_count_consistent(tmp_path, monkeypatch):
    # 仅通道 2 声明：通道 2 全通过时 chain_ok 应为 True、not_run == 0，不再误报 failed
    gw_a = _ToolSimGw(_snap(channels=(2,)))
    st_a, rep_a = _run_tool_main(
        tmp_path / "a", {"mode": "test", "channels": "2,3", "include_photo": False}, gw_a, monkeypatch)
    assert st_a == "success" and rep_a["chain_ok"] is True and rep_a["not_run"] == 0 and rep_a["broken"] == 0

    # 通道 2 仅缺 ptz_zoom：变焦步标不适用跳过，但后续回中复原步骤照常执行
    snap_b = _snap(channels=(2, 3), ch_actions={
        2: ["ptz_position", "ptz_move", "ptz_stop", "ptz_center"],
        3: ["ptz_position", "ptz_move", "ptz_stop", "ptz_center"],
    })
    gw_b = _ToolSimGw(snap_b)
    (tmp_path / "b").mkdir(exist_ok=True)
    st_b, rep_b = _run_tool_main(
        tmp_path / "b", {"mode": "test", "channels": "2", "include_photo": False}, gw_b, monkeypatch)
    zoom_steps = [s for s in rep_b["steps"] if s["tool_id"] == "ptz_zoom"]
    # 变焦步被下发到 policy 后拒绝并标不适用（unavailable=True，不计断链），但不触发整通道跳过
    assert all(s.get("unavailable") for s in zoom_steps)
    center_steps = [s for s in rep_b["steps"] if s["tool_id"] == "ptz_center"]
    assert all(s.get("attempted") and not s.get("skipped") for s in center_steps)
    assert st_b == "success" and rep_b["chain_ok"] is True


# ── R5 caps NaN/Inf 护栏 ──────────────────────────────────


def test_caps_finite_guards_against_nan_and_inf():
    nan = float("nan")
    inf = float("inf")
    assert caps.within_tolerance({"p": nan, "t": 0.0, "z": 1.0}, {"p": 10.0, "t": 0.0, "z": 1.0}) is False
    assert caps.within_tolerance({"p": 10.0, "t": 0.0, "z": 1.0}, {"p": nan, "t": 0.0, "z": 1.0}) is False
    assert caps.within_tolerance({"p": inf, "t": 0.0, "z": 1.0}, {"p": 10.0, "t": 0.0, "z": 1.0}) is False
    for src in (nan, inf):
        assert caps.pose_from_status({"pose": {"x": 1.0, "source_time": src, "valid": True}})["source_time"] is None
        assert caps.normalize_pose({"x": 1.0, "source_time": src, "valid": True})["source_time"] is None
    snap = _snap()
    snap["osd"]["extensions"]["hmtd"]["measurements"]["position"]["value"]["p"] = nan
    got = caps.ptz_from_snapshot(snap)
    assert got is None or got.get("p") is None


# ── R6 Store.ensure_mission 并发原子性 ─────────────────────


def test_ensure_mission_concurrent_distinct_and_shared_alert_ids(tmp_path):
    db = store.Store(str(tmp_path / "conc.db"))
    for rnd in range(2):
        n = 16
        barrier = threading.Barrier(n)

        def one(i):
            barrier.wait(timeout=10)
            return db.ensure_mission(f"alert-{rnd}-{i}")

        with ThreadPoolExecutor(max_workers=n) as pool:
            futs = [pool.submit(one, i) for i in range(n)]
            ids = [f.result(timeout=30) for f in futs]
        assert len(set(ids)) == n

    key = "shared-alert"
    barrier2 = threading.Barrier(8)

    def same(_):
        barrier2.wait(timeout=10)
        return db.ensure_mission(key)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(same, i) for i in range(8)]
        shared_ids = [f.result(timeout=30) for f in futs]
    assert len(set(shared_ids)) == 1


# ── Store.dedup_reserve 单事务占位 + _migrate 钩子 ──────────


def test_dedup_reserve_single_transaction_and_failed_replacement(tmp_path):
    db = store.Store(str(tmp_path / "dedup.db"))
    key = "alert:step:action"

    # 并发同业务键：只有一次占位成功，其余全部返回同一编号
    n = 16
    barrier = threading.Barrier(n)

    def one(i):
        barrier.wait(timeout=10)
        return db.dedup_reserve(key, f"rid-{i}")

    with ThreadPoolExecutor(max_workers=n) as pool:
        futs = [pool.submit(one, i) for i in range(n)]
        results = [f.result(timeout=30) for f in futs]
    created = [r for r in results if r[1]]
    assert len(created) == 1
    winner = created[0][0]
    assert all(r[0] == winner for r in results)

    # 上次结果失败：同一事务内覆盖为新编号并标 previous_failed
    db.save_result(winner, {"phase": "FAILED", "final": True, "code": "TIMEOUT"})
    rid2, created2, prev_failed2 = db.dedup_reserve(
        key, "rid-next", 60,
        is_success=lambda c: c.get("phase") == "SUCCEEDED")
    assert rid2 == "rid-next" and created2 is True and prev_failed2 is True

    # 上次结果成功：窗口内复用，不新发
    db.save_result("rid-next", {"phase": "SUCCEEDED", "code": "OK"})
    rid3, created3, prev_failed3 = db.dedup_reserve(
        key, "rid-third", 60,
        is_success=lambda c: c.get("phase") == "SUCCEEDED")
    assert rid3 == "rid-next" and created3 is False and prev_failed3 is False


def test_store_has_migrate_hook(tmp_path):
    db = store.Store(str(tmp_path / "mig.db"))
    assert callable(getattr(db, "_migrate", None))
    assert db._migrate(None) is None


def test_tool_executor_has_no_run_id_passthrough():
    """进度运行标识已收归工具自有 progress_token，执行器不再透传 run_id。"""
    import inspect
    from core.executor.tool_executor import ToolExecutor

    assert "run_id" not in inspect.signature(ToolExecutor.execute).parameters


# ── R7 下载同源 SSRF 与响应关闭 ────────────────────────────


def test_media_download_rejects_scheme_bypass_and_closes_response(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(local_http.requests, "get", lambda url, **kw: called.append(url))

    class _PostResp:
        status_code = 200
        def json(self):
            return {"url": "HTTP://evil.example:9000/steal"}

    gw = local_http.LocalGateway("http://127.0.0.1:8088", "tok", hmtd_ws=False)
    monkeypatch.setattr(gw, "_request", lambda *a, **kw: _PostResp())
    with pytest.raises(local_http.GatewayError):
        gw.media_download("f1", str(tmp_path / "a.jpg"))
    assert called == []

    # 协议相对跨源 //evil.example 同样拒绝
    class _PostResp2(_PostResp):
        def json(self):
            return {"url": "//evil.example/x"}
    monkeypatch.setattr(gw, "_request", lambda *a, **kw: _PostResp2())
    with pytest.raises(local_http.GatewayError):
        gw.media_download("f1", str(tmp_path / "b.jpg"))
    assert called == []

    # 正常同源下载与非 200 响应关闭（带 close() 的假响应）
    class _StreamResp:
        def __init__(self, code):
            self.status_code = code
            self.closed = False
        def iter_content(self, n):
            yield b"\xff\xd8data"
        def close(self):
            self.closed = True

    r_ok = _StreamResp(200)
    monkeypatch.setattr(local_http.requests, "get", lambda *a, **kw: r_ok)
    monkeypatch.setattr(gw, "_request", lambda *a, **kw: _PostResp())
    # 同源大写 scheme 也不误判
    class _SameOriginUpper:
        status_code = 200
        def json(self):
            return {"url": "HTTP://127.0.0.1:8088/media-library/download/tk"}
    monkeypatch.setattr(gw, "_request", lambda *a, **kw: _SameOriginUpper())
    gw.media_download("f1", str(tmp_path / "ok.jpg"))
    assert r_ok.closed is True

    r_err = _StreamResp(500)
    monkeypatch.setattr(local_http.requests, "get", lambda *a, **kw: r_err)
    with pytest.raises(local_http.GatewayError):
        gw.media_download("f1", str(tmp_path / "err.jpg"))
    assert r_err.closed is True


# ── N3 下载原子写盘与路径段编码 ────────────────────────────


def test_media_download_atomic_write_keeps_old_file_and_cleans_temp(tmp_path, monkeypatch):
    class _PostResp:
        status_code = 200
        def json(self):
            return {"url": "/media-library/download/tk"}

    gw = local_http.LocalGateway("http://127.0.0.1:8088", "tok", hmtd_ws=False)
    monkeypatch.setattr(gw, "_request", lambda *a, **kw: _PostResp())
    dest = tmp_path / "a.jpg"
    dest.write_bytes(b"old-good-bytes")

    class _BrokenResp:
        status_code = 200
        def iter_content(self, n):
            yield b"partial"
            raise local_http.requests.exceptions.ChunkedEncodingError("broken")
        def close(self):
            pass

    monkeypatch.setattr(local_http.requests, "get", lambda *a, **kw: _BrokenResp())
    with pytest.raises(local_http.GatewayError):
        gw.media_download("f1", str(dest))
    # 断流只清理临时文件：已有同名旧文件不被截断/删除，也不留 .part 残留
    assert dest.read_bytes() == b"old-good-bytes"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.jpg"]

    class _OkResp:
        status_code = 200
        def iter_content(self, n):
            yield b"new-bytes"
        def close(self):
            pass

    monkeypatch.setattr(local_http.requests, "get", lambda *a, **kw: _OkResp())
    gw.media_download("f1", str(dest))
    assert dest.read_bytes() == b"new-bytes"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.jpg"]


def test_local_http_quotes_path_segments_and_rejects_bad_result_id(tmp_path, monkeypatch):
    seen = []

    class _Resp:
        status_code = 200
        def json(self):
            return {"url": "/media-library/download/tk"}
        def iter_content(self, n):
            yield b"x"
        def close(self):
            pass

    def fake_request(method, url, **kwargs):
        seen.append(url)
        return _Resp()

    monkeypatch.setattr(local_http.requests, "request", fake_request)
    monkeypatch.setattr(local_http.requests, "get", lambda *a, **kw: _Resp())
    gw = local_http.LocalGateway("http://127.0.0.1:8088", "tok", hmtd_ws=False)
    gw.ai_result("../status")
    assert seen[-1] == "http://127.0.0.1:8088/api/ai/results/..%2Fstatus"
    gw.media_download("a/b?c", str(tmp_path / "a.jpg"))
    assert seen[-1] == "http://127.0.0.1:8088/api/media-library/files/a%2Fb%3Fc/download"

    for bad in ("../status", "a/b", "a?b", "a#b", "a\\b", "a\x00b"):
        err = actions.validate_detail("ai_results_get", {"result_id": bad})
        assert err is not None and err.get("field") == "result_id", bad
    assert actions.validate_detail("ai_results_get", {"result_id": "res-001"}) is None


# ── R8 / N4 / N7 参数、policy 与配置解析一致性 ─────────────


def test_policy_none_default_uses_same_capability_precheck(tmp_path):
    snap3 = _snap(channels=(3,))
    ctx = {"caps": _CapsObj(snap3), "store": store.Store(str(tmp_path / "p.db")),
           "step_id": "s", "alert_id": "a"}
    d1 = policy.guard("ptz_center", {"channel": None}, dict(ctx))
    assert d1.allowed is False and d1.result["code"] == "ACTION_UNSUPPORTED"
    d2 = policy.guard("photo_capture", {"camera_channel": None}, dict(ctx))  # 默认 1 → 需通道 2
    assert d2.allowed is False and d2.result["code"] == "ACTION_UNSUPPORTED"
    # 显式 K40T 0 仍按既有 selector skip 契约交参数层拒绝
    d3 = policy.guard("photo_capture", {"camera_channel": 0}, dict(ctx))
    assert d3.allowed is True


def test_config_read_env_bom_and_quoted_inline_comment(tmp_path):
    p = tmp_path / "gw.conf"
    content = 'ROBOT_GATEWAY_URL="http://127.0.0.1:8088" # 网关地址\nROBOT_TOKEN="abc123" # 注释\n'
    p.write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))
    cfg = config.load(env_file=p, hmtd_ws=False)
    assert cfg.gateway_url == "http://127.0.0.1:8088" and cfg.token == "abc123"


def test_actions_none_defaults_and_overflow_param_error():
    assert actions.validate_detail("ai_results_get", {"limit": None}) is None
    assert actions.validate_detail("media_files_get", {"page": None, "page_size": None}) is None
    err = actions.validate_detail("ptz_position_set", {"channel": 2, "p": 10**400})
    assert err is not None and "Overflow" not in err.get("message", "")


def test_observe_fail_gateway_maps_timed_out_to_timeout(tmp_path):
    gw_err = local_http.GatewayError("timeout", timed_out=True)
    obs = __import__("resources.tools._robot.handlers.observe", fromlist=["_fail_gateway"])
    out = obs._fail_gateway({}, "ai_results_get", "rid-1", gw_err, time.monotonic(), "读取算法结果")
    assert out["code"] == "TIMEOUT" and out["retryable"] is True


# ── R11 ai_results 过滤泄漏与普通路径 count 失真（内联真机 05 返回形状） ──


def test_ai_results_filtered_count_and_null_group_task_id_no_leak(tmp_path):
    # 真机 12-21 05_ai_results_filtered 返回形状：无顶层 count、groups 仍含全量分组、results 为筛选结果
    body = {
        "groups": [
            {"model_id": "m1", "task_id": "t1", "count": 2},
            {"model_id": "m2", "task_id": "t2", "count": 5},
        ],
        "results": [{"result_id": "r-t1-1", "model_id": "m1", "task_id": "t1"}],
    }

    class GwFiltered:
        def ai_results(self, **filters):
            return body
    out = handlers.dispatch("ai_results_get", {"model_id": "m1", "task_id": "t1"},
                            _base_ctx(GwFiltered(), tmp_path, step_id="c1"))
    assert out["data"]["count"] == len(out["data"]["results"]) == 1

    # groups 回退中 task_id=None 的分组不得混入按 task_id="t1" 过滤的结果
    calls = []

    class GwGroups:
        def ai_results(self, **filters):
            calls.append(dict(filters))
            if "model_id" not in filters:
                return {"groups": [
                    {"model_id": "m1", "task_id": "t1", "count": 2},
                    {"model_id": "m3", "task_id": None, "count": 4},
                ], "results": []}
            if filters.get("model_id") == "m1":
                return {"results": [{"result_id": "ok-1", "task_id": "t1"}]}
            return {"results": [{"result_id": "LEAK-other-task", "task_id": "t-OTHER"}]}
    out2 = handlers.dispatch("ai_results_get", {"task_id": "t1"},
                             _base_ctx(GwGroups(), tmp_path / "sub", step_id="c2"))
    ids = [r["result_id"] for r in out2["data"]["results"]]
    assert ids == ["ok-1"] and "LEAK-other-task" not in ids


# ── P1 groups 回退总预算与全失败判定 ───────────────────────


def test_ai_results_groups_all_fail_returns_failure_not_success(tmp_path):
    class GwAllFail:
        def ai_results(self, **filters):
            if not filters:
                return {"groups": [
                    {"model_id": "m1", "task_id": "t1", "count": 2},
                    {"model_id": "m2", "task_id": "t2", "count": 3},
                ], "results": []}
            raise local_http.GatewayError("down", status_code=500)

    out = handlers.dispatch("ai_results_get", {},
                            _base_ctx(GwAllFail(), tmp_path, step_id="p1a"))
    assert out["phase"] == "FAILED" and out["code"] == "INTERNAL_ERROR"
    assert "ai_group_query_failed" in out["warnings"]


def test_ai_results_groups_budget_exhausted_stops_early(tmp_path):
    fc = FakeClock()
    calls = []

    class GwSlow:
        def ai_results(self, **filters):
            if not filters:
                return {"groups": [
                    {"model_id": "m1", "task_id": "t1", "count": 2},
                    {"model_id": "m2", "task_id": "t2", "count": 3},
                    {"model_id": "m3", "task_id": "t3", "count": 4},
                ], "results": []}
            calls.append(dict(filters))
            fc.t += 12.0
            return {"results": [{"result_id": f"r-{filters['model_id']}",
                                 "model_id": filters["model_id"], "task_id": "t"}]}

    ctx = _base_ctx(GwSlow(), tmp_path, step_id="p1b", clock=fc.now)
    out = handlers.dispatch("ai_results_get", {"limit": 10}, ctx)
    assert out["phase"] == "SUCCEEDED"
    assert "ai_groups_budget_exhausted" in out["warnings"]
    assert len(calls) == 2  # 12s < 20s 启动第二次，24s 后第三次不再启动


# ── P2 资源上限（下载流 / 图片解码 / EXIF 读取） ────────────


def test_media_download_size_limit_aborts_and_cleans_temp(tmp_path, monkeypatch):
    monkeypatch.setattr(local_http, "MAX_MEDIA_DOWNLOAD_BYTES", 8)

    class _PostResp:
        status_code = 200
        def json(self):
            return {"url": "/media-library/download/tk"}

    class _BigResp:
        status_code = 200
        def iter_content(self, n):
            yield b"12345"
            yield b"67890"
        def close(self):
            pass

    gw = local_http.LocalGateway("http://127.0.0.1:8088", "tok", hmtd_ws=False)
    monkeypatch.setattr(gw, "_request", lambda *a, **kw: _PostResp())
    monkeypatch.setattr(local_http.requests, "get", lambda *a, **kw: _BigResp())
    dest = tmp_path / "big.jpg"
    dest.write_bytes(b"old")
    with pytest.raises(local_http.GatewayError) as ei:
        gw.media_download("f1", str(dest))
    assert ei.value.retryable is False
    assert dest.read_bytes() == b"old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["big.jpg"]


def test_fetch_ai_result_rejects_oversized_base64(tmp_path, monkeypatch):
    class Gw:
        def ai_result(self, rid):
            return {"result_id": rid, "image": {"base64": "A" * 100}}

    monkeypatch.setattr(media, "_MAX_IMAGE_BYTES", 12)
    with pytest.raises(media.MediaError) as ei:
        media.fetch_ai_result(Gw(), "r1", str(tmp_path))
    assert "过大" in str(ei.value)


def test_read_exif_metadata_reads_bounded_head(tmp_path, monkeypatch):
    p = tmp_path / "x.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
    monkeypatch.setattr(media, "_MAX_EXIF_READ_BYTES", 4)
    assert media.read_exif_metadata(str(p)) is None


# ── P3 整轮时间预算 ────────────────────────────────────────


def test_test_mode_round_budget_exhausted_skips_remaining(tmp_path, monkeypatch):
    mod = _load_ptz_tool()
    gw = _ToolSimGw(_snap())
    fc = FakeClock()
    orig_submit = gw.submit

    def slow_submit(topic, env):
        fc.t += 15.0
        return orig_submit(topic, env)

    gw.submit = slow_submit
    monkeypatch.setattr(mod.config, "load", lambda **kw: config.RobotConfig(
        gateway_url="http://127.0.0.1:8088", token="tok", hmtd_ws=False))
    monkeypatch.setattr(mod.local_http, "LocalGateway", lambda *a, **kw: gw)
    monkeypatch.setattr(mod, "_robot_data_dir", lambda: tmp_path)
    monkeypatch.setattr(mod, "_out_dir", lambda *a, **kw: tmp_path / "out")
    monkeypatch.setattr(mod, "STEP_INTERVAL_S", 0)
    monkeypatch.setattr(mod, "ROUND_BUDGET_S", 20.0)
    with patch("time.monotonic", fc.now), patch("time.sleep", fc.sleep):
        ret = mod.execute(mode="test", channels="2", include_photo=False)
    rep = json.loads(ret["data"]["text"])
    assert ret["status"] == "failed"
    assert rep["budget_exhausted"] is True and rep["chain_ok"] is False
    assert rep["not_run"] > 0
    assert any("时间预算" in r for r in rep["reasons"])
    assert any(s.get("skipped") for s in rep["steps"])


def test_operate_mode_unsupported_channel_marks_unavailable_and_skips_stop(tmp_path, monkeypatch):
    """operate 模式遇未声明通道应标记 unavailable、broken=0，且不得补发 ptz_stop。"""
    mod = _load_ptz_tool()
    gw = _ToolSimGw(_snap(channels=()))
    monkeypatch.setattr(mod.config, "load", lambda **kw: config.RobotConfig(
        gateway_url="http://127.0.0.1:8088", token="tok", hmtd_ws=False))
    monkeypatch.setattr(mod.local_http, "LocalGateway", lambda *a, **kw: gw)
    monkeypatch.setattr(mod, "_robot_data_dir", lambda: tmp_path)
    monkeypatch.setattr(mod, "STEP_INTERVAL_S", 0)
    ret = mod.execute(mode="operate", action="position", channel=2, pan_deg=30)
    rep = json.loads(ret["data"]["text"])
    assert ret["status"] == "failed"
    assert rep["broken"] == 0
    assert rep["cleanup"] == []
    assert rep["steps"][0]["channel"] == 2
    assert rep["steps"][0]["unavailable"] is True
    assert gw.submits == []


def test_store_prunes_bounded_rows_and_ptz_prunes_progress_files(tmp_path, monkeypatch):
    """adapter.db 流水表与 progress-*.jsonl 均按上限清理，避免长期运行无限增长。"""
    db = store.Store(str(tmp_path / "bounded.db"))
    monkeypatch.setattr(store.Store, "_MAX_LOG_ROWS", 3)
    for i in range(6):
        rid = f"req-{i:02d}"
        db.remember_request(rid, "robot_capabilities_get", "status", {"i": i})
        db.save_result(rid, {"phase": "SUCCEEDED", "i": i})
        db.audit(rid, "robot_capabilities_get", "SUCCEEDED", "gateway", None, i)
        db.record_media(f"file-{i}", f"{i}.jpg", None, None)
    with db._conn() as conn:
        for table in ("requests", "tool_results", "audit", "media"):
            cnt = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            assert cnt == 3, f"{table} expected 3 rows, got {cnt}"
        assert db.get_result("req-05") == {"phase": "SUCCEEDED", "i": 5}
        assert db.get_result("req-00") is None

    mod = _load_ptz_tool()
    for i in range(8):
        p = tmp_path / f"progress-old-{i:02d}.jsonl"
        p.write_text('{"text": "x"}\n', encoding="utf-8")
        os.utime(p, (1000 + i, 1000 + i))
    mod._prune_progress_files(tmp_path, keep=4)
    kept = sorted(p.name for p in tmp_path.glob("progress-*.jsonl"))
    assert len(kept) == 4
    assert kept == ["progress-old-04.jsonl", "progress-old-05.jsonl",
                    "progress-old-06.jsonl", "progress-old-07.jsonl"]
