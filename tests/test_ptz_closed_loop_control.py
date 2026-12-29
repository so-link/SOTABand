"""云台控制测试工具（Adapter 版）：dry_run、operate、test 与本地假网关回执。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TOOL_ID = "ptz-closed-loop-control"
TOOLS = ROOT / "resources" / "tools"
DEFINITION = TOOLS / "definitions" / f"{TOOL_ID}.md"
SPEC = TOOLS / "implementations" / TOOL_ID / "spec.md"
TOOL_PY = TOOLS / "implementations" / TOOL_ID / "tool.py"
REGISTRY = TOOLS / "registry.json"


def _load_rt():
    spec = importlib.util.spec_from_file_location(
        "robot_tools_helpers_for_ptz", ROOT / "tests" / "test_robot_tools.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _payload(outer):
    assert outer["status"] in ("success", "failed")
    assert outer["output_format"] == "text"
    return json.loads(outer["data"]["text"])


def _entry():
    return next(e for e in json.loads(REGISTRY.read_text(encoding="utf-8"))
                if e["id"] == TOOL_ID)


def test_four_piece_kit_and_no_bridge_reference():
    assert DEFINITION.read_bytes() == SPEC.read_bytes()
    src = TOOL_PY.read_text(encoding="utf-8")
    assert src.startswith("# === SOTABand 工具标准模板 ===")
    assert "# === 头部结束，以下由 LLM 生成 ===" in src
    compile(src, str(TOOL_PY), "exec")
    body = src.split("# === 头部结束，以下由 LLM 生成 ===", 1)[1]
    for banned in ("robot-tool-bridge", "/api/tool/", "os.system", "shell=True",
                   "eval(", "exec(", "subprocess", "os.environ", "http://",
                   "https://", "127.0.0.1", "bearer"):
        assert banned not in body, banned
    assert "resources.tools._robot" in body
    entry = _entry()
    assert entry["version"] == "0.6.0"
    assert [m["id"] for m in entry["modes"]] == ["test", "operate"]


def test_dry_run_offline_plan():
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    body = _payload(tool.execute(mode="test", dry_run=True))
    assert body["planned_only"] is True
    assert body["used_params"]["channel"] == 2
    assert body["used_params"]["channels"] == "2,3"
    assert all(s["dispatched"] is False for s in body["steps"])
    ids = [s["tool_id"] for s in body["steps"]]
    assert ids[0] == "robot_capabilities_get"
    assert {"ptz_position_set", "ptz_move", "ptz_zoom", "ptz_center",
            "ptz_stop", "photo_capture"} <= set(ids)
    assert len(ids) == 24
    # 通道 3 不支持连续变焦，不生成 ptz_zoom 步骤
    zoom_ch = [s["channel"] for s in body["steps"] if s["tool_id"] == "ptz_zoom"]
    assert zoom_ch and set(zoom_ch) == {2}
    text = json.dumps(body, ensure_ascii=False)
    assert "http://" not in text and "127.0.0.1" not in text


def test_operate_position_stop_photo_with_fake_gateway(tmp_path, monkeypatch):
    rt = _load_rt()
    with rt.FakeGatewayServer() as server:
        _prepare = rt._prepare_env
        _prepare(tmp_path, monkeypatch, server.base_url)
        tool = rt._load_tool(TOOL_ID)
        tool.STEP_INTERVAL_S = 0

        pos = _payload(tool.execute(mode="operate", action="position",
                                    channel=2, pan_deg=30, tilt_deg=-10, zoom=2))
        assert pos["chain_ok"] is True and pos["passed"] == 1
        res = pos["steps"][0]["result"]
        assert res["phase"] == "SUCCEEDED" and res["evidence"] == "telemetry"
        assert res["data"]["settled"] is True
        assert server.state.ptz["p"] == 30.0

        stop = _payload(tool.execute(mode="operate", action="stop"))
        assert stop["chain_ok"] is True
        assert stop["steps"][0]["result"]["evidence"] == "gateway"

        photo = _payload(tool.execute(mode="operate", action="photo",
                                      camera_channel=1))
        assert photo["chain_ok"] is True
        pdata = photo["steps"][0]["result"]["data"]
        assert pdata["file_id"] and pdata["sha256"]
        local = Path(pdata["local_path"])
        assert local.is_file()
        assert pdata["sha256"] == hashlib.sha256(local.read_bytes()).hexdigest()


def test_operate_move_zoom_center_with_fake_gateway(tmp_path, monkeypatch):
    rt = _load_rt()
    with rt.FakeGatewayServer() as server:
        rt._prepare_env(tmp_path, monkeypatch, server.base_url)
        tool = rt._load_tool(TOOL_ID)
        tool.STEP_INTERVAL_S = 0

        move = _payload(tool.execute(
            mode="operate", action="move", channel=2, direction="right",
            duration_ms=300, speed=20))
        assert move["chain_ok"] is True
        mdata = move["steps"][0]["result"]["data"]
        assert mdata["accepted"] is True and mdata["stop"]["accepted"] is True

        zoom_in = _payload(tool.execute(
            mode="operate", action="zoom", channel=2, direction="in",
            duration_ms=300))
        assert zoom_in["chain_ok"] is True
        zdata = zoom_in["steps"][0]["result"]["data"]
        assert zdata["accepted"] is True and zdata["stop"]["accepted"] is True

        zoom_stop = _payload(tool.execute(
            mode="operate", action="zoom", channel=2, direction="stop"))
        assert zoom_stop["chain_ok"] is True
        assert zoom_stop["steps"][0]["result"]["data"]["stop"] is None

        center = _payload(tool.execute(
            mode="operate", action="center", channel=2))
        assert center["chain_ok"] is True
        cdata = center["steps"][0]["result"]["data"]
        assert cdata["settled"] is True
        assert center["steps"][0]["result"]["evidence"] == "telemetry"

        thermal = _payload(tool.execute(
            mode="operate", action="thermal", type="point", points=[500, 500]))
        assert thermal["chain_ok"] is True
        tdata = thermal["steps"][0]["result"]["data"]
        assert tdata["average"] == 37.4 and tdata["sample_count"] == 64
        assert thermal["steps"][0]["result"]["evidence"] == "gateway"
        assert tdata["evidence_source"] == "vendor_event"


def test_operate_rejects_unsupported_inputs(tmp_path, monkeypatch):
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    for kwargs in (
        {"mode": "operate", "action": "move", "direction": "sideways"},
        {"mode": "operate", "action": "move", "duration_ms": 50},
        {"mode": "operate", "action": "move", "speed": 0},
        {"mode": "operate", "action": "zoom", "channel": 3, "direction": "in"},
        {"mode": "operate", "action": "center", "channel": 1},
        {"mode": "operate", "action": "thermal"},
        {"mode": "operate", "action": "thermal", "type": "bad", "points": [500, 500]},
        {"mode": "operate", "action": "thermal", "type": "point", "points": "bad"},
        {"mode": "operate", "channel": 1, "action": "stop"},
        {"mode": "operate", "channel": 3, "action": "position", "zoom": 2},
        {"mode": "operate", "action": "position"},
        {"mode": "nope"},
    ):
        out = tool.execute(**kwargs)
        assert out["status"] == "failed", kwargs
        assert _payload(out)["chain_ok"] is False


def test_full_test_mode_photo_download_missing_keeps_receipt_success(tmp_path, monkeypatch):
    """网关下载接口缺失（HTTP 405）：拍照回执仍成功，下载记 FAILED，不伪造文件/哈希。"""
    rt = _load_rt()
    with rt.FakeGatewayServer(download_missing=True) as server:
        rt._prepare_env(tmp_path, monkeypatch, server.base_url)
        tool = rt._load_tool(TOOL_ID)
        tool.STEP_INTERVAL_S = 0
        body = _payload(tool.execute(mode="test", channels="2",
                                     include_photo=True))
        assert body["chain_ok"] is True
        assert body["passed"] == body["planned_total"] == 14
        photos = [s for s in body["steps"] if s["tool_id"] == "photo_capture"]
        assert len(photos) == 2
        for step in photos:
            res = step["result"]
            assert res["phase"] == "SUCCEEDED"
            assert res["data"]["download_state"] == "FAILED"
            assert res["data"]["local_path"] is None
            assert res["data"]["sha256"] is None
            assert res["data"]["download_error"]
            assert "download_skipped" not in res["data"]
            assert "media_download_failed" in res["warnings"]
            assert "media_download_skipped" not in res["warnings"]


def test_full_test_continues_after_failure_with_stop_and_center_cleanup(tmp_path, monkeypatch):
    """test 模式单步失败不中止：补停 + 回中复原后继续执行后续步骤。"""
    rt = _load_rt()
    from resources.tools._robot import handlers as robot_handlers
    from resources.tools._robot import result as robot_result

    with rt.FakeGatewayServer() as server:
        rt._prepare_env(tmp_path, monkeypatch, server.base_url)
        tool = rt._load_tool(TOOL_ID)
        tool.STEP_INTERVAL_S = 0
        original = robot_handlers.HANDLERS["ptz_position_set"]

        def fail_one(params, ctx):
            if params.get("channel") == 2 and float(params.get("p", -1)) == 90.0:
                receipt = {"outcome": {
                    "phase": "FAILED", "final": True, "code": "SDK_REJECTED",
                    "message": "模拟水平定位失败", "evidence": "sdk"}}
                return robot_result.build(
                    tool="ptz_position_set", request_id="req-fail-1",
                    mission_id=ctx.get("mission_id") or "",
                    step_id=ctx.get("step_id") or "",
                    receipt=receipt, data={"reason": "boom"},
                    quality={"status": "UNKNOWN"}, warnings=[], retryable=False,
                )
            return original(params, ctx)

        monkeypatch.setitem(robot_handlers.HANDLERS, "ptz_position_set", fail_one)
        try:
            body = _payload(tool.execute(mode="test", channels="2", include_photo=True))
        finally:
            monkeypatch.setitem(robot_handlers.HANDLERS, "ptz_position_set", original)

        assert body["chain_ok"] is False
        assert body["aborted"] is False and body["not_run"] == 0
        assert body["total"] == 14 and body["planned_total"] == 14
        assert body["passed"] == 13 and body["broken"] == 1
        steps = body["steps"]
        assert len(steps) == 14
        assert all(not s.get("skipped") for s in steps)
        failed = steps[2]
        assert failed["tool_id"] == "ptz_position_set"
        assert failed["code"] == "SDK_REJECTED"
        assert failed["policy"]["allowed"] is True
        cleanup = failed["cleanup"]
        assert cleanup["stop"]["accepted"] is True
        assert cleanup["center"]["phase"] == "SUCCEEDED"
        assert cleanup["restored"] is True
        assert body["cleanup"] and body["cleanup"][0]["restored"] is True
        # 失败后的下一步继续执行并成功
        assert steps[3]["tool_id"] == "ptz_position_set"
        assert steps[3]["phase"] == "SUCCEEDED" and steps[3]["result"]["data"]["settled"] is True
        actions = [c["action"] for c in server.state.commands]
        # 失败收尾：补停 + 回中，然后后续定位继续下发
        # 第 2 步回中后，第 3 步失败触发的补停+回中，随后第 4 步继续定位
        assert actions[:4] == ["ptz_center", "ptz_stop", "ptz_center", "ptz_position"]


def test_operate_position_records_policy_elapsed_verify_and_progress(tmp_path, monkeypatch):
    rt = _load_rt()
    with rt.FakeGatewayServer() as server:
        user_home, _ = rt._prepare_env(tmp_path, monkeypatch, server.base_url)
        # 工具自有参数 progress_token 指定本次运行标识 → 进度写到独立文件
        tool = rt._load_tool(TOOL_ID)
        tool.STEP_INTERVAL_S = 0
        body = _payload(tool.execute(mode="operate", action="position",
                                     channel=2, pan_deg=15,
                                     progress_token="run-progress-test"))
        step = body["steps"][0]
        assert step["policy"]["allowed"] is True
        checks = {c["name"]: c["status"] for c in step["policy"]["checks"]}
        assert checks["risk"] == "pass"
        assert checks["capability"] == "pass"
        assert checks["estop"] == "unknown"
        assert isinstance(step["elapsed_ms"], int)
        verify = step["result"]["data"]["verify"]
        assert verify["polls"] >= 1 and verify["samples"]
        robot_dir = user_home / "data" / "robot"
        progress_text = (robot_dir / "progress-run-progress-test.jsonl").read_text(encoding="utf-8")
        assert "已提交指令" in progress_text
        assert "遥测" in progress_text
        # 不再写固定 progress.jsonl（避免并发运行互相清空/覆盖）
        assert not (robot_dir / "progress.jsonl").exists()


def test_progress_file_isolated_without_progress_token(tmp_path, monkeypatch):
    """progress_token 缺失/非法或宿主残留 SOTABAND_RUN_ID 时工具自生成安全标识。"""
    rt = _load_rt()
    with rt.FakeGatewayServer() as server:
        user_home, _ = rt._prepare_env(tmp_path, monkeypatch, server.base_url)
        monkeypatch.setenv("SOTABAND_RUN_ID", "evil-env")
        tool = rt._load_tool(TOOL_ID)
        _payload(tool.execute(mode="operate", action="stop", channel=2,
                              progress_token="../evil"))
        robot_dir = user_home / "data" / "robot"
        files = sorted(robot_dir.glob("progress-*.jsonl"))
        assert files, "应生成独立进度文件"
        assert "evil" not in files[0].name
        assert not (robot_dir / "progress.jsonl").exists()
        assert not list(user_home.rglob("progress-evil*"))


def test_ptz_stop_accepts_sdk_evidence_on_real_hm():
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    ok, why = tool._terminal({
        "phase": "SUCCEEDED", "final": True, "code": "OK", "evidence": "sdk",
    }, "ptz_stop")
    assert ok, why


def test_terminal_rejects_missing_code():
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    ok, why = tool._terminal({
        "phase": "SUCCEEDED", "final": True, "evidence": "telemetry",
    }, "ptz_position_set")
    assert not ok
    ok2, why2 = tool._terminal({
        "phase": "SUCCEEDED", "final": True, "code": None, "evidence": "telemetry",
    }, "ptz_move")
    assert not ok2
    assert "前置 error" in why2[0]


def test_position_verify_false_terminal_requires_marker_for_gateway_evidence():
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    base = {"phase": "SUCCEEDED", "final": True, "code": "OK", "evidence": "sdk"}
    ok, why = tool._terminal({**base, "warnings": ["position_not_verified"]},
                             "ptz_position_set")
    assert ok, why
    ok2, _ = tool._terminal(base, "ptz_position_set")
    assert not ok2
    ok3, why3 = tool._terminal({**base, "evidence": "telemetry", "warnings": []},
                               "ptz_position_set")
    assert ok3, why3


def test_default_mode_is_safe_operate_not_test():
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    # 不传 mode：按 operate 单动作处理（dry_run 也不碰网关）
    body = _payload(tool.execute(action="center", dry_run=True))
    assert body["mode"] == "operate"
    assert body["planned_only"] is True
    assert len(body["steps"]) == 1
    assert body["steps"][0]["tool_id"] == "ptz_center"

    # 不传 mode 且不给动作参数：走 operate 的单动作参数校验直接失败，不会生成 test 24 步计划
    no_axes = _payload(tool.execute(dry_run=True))
    assert no_axes["chain_ok"] is False
    assert no_axes["steps"] == []
    assert any("pan_deg" in r for r in no_axes["reasons"])


def test_operate_same_call_reuses_request_within_dedup_window(tmp_path, monkeypatch):
    """工具层把稳定的 alert_id 传入 ctx：相同调用 60 秒内重试复用原请求，不同参数重新下发。"""
    rt = _load_rt()
    with rt.FakeGatewayServer() as server:
        rt._prepare_env(tmp_path, monkeypatch, server.base_url)
        tool = rt._load_tool(TOOL_ID)
        tool.STEP_INTERVAL_S = 0

        first = _payload(tool.execute(mode="operate", action="position",
                                      channel=2, pan_deg=30))
        first_res = first["steps"][0]["result"]
        assert first["chain_ok"] is True
        assert len(server.state.commands) == 1

        second = _payload(tool.execute(mode="operate", action="position",
                                       channel=2, pan_deg=30))
        second_res = second["steps"][0]["result"]
        assert second["chain_ok"] is True
        assert second_res["request_id"] == first_res["request_id"]
        assert "dedup_reused" in second_res["warnings"]
        assert len(server.state.commands) == 1  # 重试没有重复下发

        # 参数变了就不再是同一业务步骤，必须发新请求
        third = _payload(tool.execute(mode="operate", action="position",
                                      channel=2, pan_deg=45))
        third_res = third["steps"][0]["result"]
        assert third["chain_ok"] is True
        assert third_res["request_id"] != first_res["request_id"]
        assert "dedup_reused" not in third_res["warnings"]
        assert len(server.state.commands) == 2


def test_operate_move_zoom_step_keeps_r1_policy_after_follow_stop(tmp_path, monkeypatch):
    rt = _load_rt()
    with rt.FakeGatewayServer() as server:
        rt._prepare_env(tmp_path, monkeypatch, server.base_url)
        tool = rt._load_tool(TOOL_ID)
        tool.STEP_INTERVAL_S = 0
        for action, extra in (
            ("move", {"direction": "right", "duration_ms": 300, "speed": 20}),
            ("zoom", {"direction": "in", "duration_ms": 300}),
        ):
            body = _payload(tool.execute(mode="operate", action=action,
                                         channel=2, **extra))
            assert body["chain_ok"] is True
            step = body["steps"][0]
            assert step["policy"]["action"] == f"ptz_{action}"
            assert step["policy"]["risk"] == "R1"
            checks = {c["name"]: c["status"] for c in step["policy"]["checks"]}
            assert checks["risk"] == "pass" and checks["capability"] == "pass"
            assert step["result"]["data"]["stop"]["accepted"] is True


def test_operate_strict_rejects_malformed_inputs_and_dry_run_validates():
    """2026-12-23：operate 入口改严——非法字符串/越界坐标不再静默回默认或出假计划。"""
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    for kwargs in (
        {"mode": "operate", "action": "position", "channel": "abc", "pan_deg": 10},
        {"mode": "operate", "action": "position", "pan_deg": "abc", "tilt_deg": -10},
        {"mode": "operate", "action": "photo", "camera_channel": "abc"},
        {"mode": "operate", "action": "move", "direction": "up", "duration_ms": "abc"},
        {"mode": "operate", "action": "thermal", "type": "region", "points": [1, 1, 1, 500]},
        {"mode": "operate", "action": "thermal", "type": "point", "points": [9999, 1]},
        {"mode": "operate", "action": "position", "pan_deg": 30, "dry_run": "maybe"},
    ):
        out = tool.execute(**kwargs)
        assert out["status"] == "failed", kwargs
        assert _payload(out)["chain_ok"] is False


def test_operate_dry_run_uses_canonical_params_and_keeps_defaults():
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    body = _payload(tool.execute(action="position", pan_deg=30, tilt_deg=-10,
                                 zoom=2, photo_after=True, camera_channel=2,
                                 dry_run=True))
    assert body["planned_only"] is True
    assert [s["tool_id"] for s in body["steps"]] == ["ptz_position_set", "photo_capture"]
    assert body["steps"][0]["params"] == {"channel": 2, "p": 30.0, "t": -10.0, "z": 2.0}
    assert body["steps"][1]["params"] == {"camera_channel": 2}
    assert body["steps"][1]["completion"] == "定位后拍照，回执成功拿到 file_id"
    assert body["used_params"]["mode"] == "operate"
    assert body["used_params"]["action"] == "position"

    # None/空白按未提供处理，默认值保持
    move = _payload(tool.execute(mode="operate", action="move", direction="",
                                 duration_ms=None, speed="", dry_run=True))
    assert move["steps"][0]["params"] == {
        "channel": 2, "direction": "right", "duration_ms": 300, "speed": 20}

    thermal = _payload(tool.execute(action="thermal", type="point",
                                    points=[500, 500], dry_run=True))
    assert thermal["steps"][0]["params"] == {
        "type": "point", "points": [{"x": 500, "y": 500}]}
    assert thermal["used_params"]["points"] == [500, 500]


def test_terminal_uses_state_rules_single_source():
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    base = {"phase": "SUCCEEDED", "final": True, "code": "OK"}
    ok, _ = tool._terminal({**base, "evidence": "gateway"}, "ptz_center")
    assert not ok
    ok2, _ = tool._terminal({**base, "evidence": "telemetry"}, "ptz_center")
    assert ok2
    ok3, _ = tool._terminal({**base, "evidence": "sdk"}, "ptz_stop")
    assert ok3


def test_operate_rejects_unknown_parameter():
    rt = _load_rt()
    tool = rt._load_tool(TOOL_ID)
    out = tool.execute(mode="operate", action="photo", camera_channle=2, dry_run=True)
    assert out["status"] == "failed"
    assert "未知参数" in out["message"]


def test_operate_dedup_uses_canonical_steps(tmp_path, monkeypatch):
    """photo 的 channel 不参与下发报文：channel 2/3 应复用同一请求。"""
    rt = _load_rt()
    with rt.FakeGatewayServer() as server:
        rt._prepare_env(tmp_path, monkeypatch, server.base_url)
        tool = rt._load_tool(TOOL_ID)
        tool.STEP_INTERVAL_S = 0
        first = _payload(tool.execute(mode="operate", action="photo",
                                      camera_channel=1, channel=2))
        second = _payload(tool.execute(mode="operate", action="photo",
                                       camera_channel=1, channel=3))
        r1 = first["steps"][0]["result"]
        r2 = second["steps"][0]["result"]
        assert first["chain_ok"] is True and second["chain_ok"] is True
        assert r2["request_id"] == r1["request_id"]
        assert "dedup_reused" in r2["warnings"]
        photos = [c for c in server.state.commands if c["action"] == "media_library"]
        assert len(photos) == 1
