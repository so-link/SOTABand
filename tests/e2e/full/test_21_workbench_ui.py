"""方案装配与任务监控页面：真实浏览器驱动工作台接口并消费返回数据。

覆盖 PR #29 新增的两块工作台 UI：
- 编排 → 方案装配（OrchestrationView）：列表/自动打开首个方案、新建、
  静态校验失败与通过、保存、刷新读取、更新、启停、删除确认；
- 监控 → 任务监控（TaskMonitorView）：运行总览、任务列表、详情
  （审计时间轴 / 补报队列 / 证据产物）、事件类型与阶段筛选。

任务数据由用例在临时租户 home 里写入 mission.db / mission_audit.db 模拟
（与 test_17 模拟旧 fork-base 同一思路），只影响本次临时 SOTABAND_HOME。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from uuid import uuid4

import pytest

from core.mission.artifacts import ArtifactStore
from core.mission.models import (
    ArtifactRef,
    AuthorityState,
    MissionState,
    OutboxRecord,
    now_ms,
)
from core.mission.store import MissionStore
from core.observability.mission_audit import MissionAuditStore
from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e

_DB_FILES = (
    "mission.db",
    "mission.db-wal",
    "mission.db-shm",
    "mission_audit.db",
    "mission_audit.db-wal",
    "mission_audit.db-shm",
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _active_agent_id(api) -> str:
    agents = api.get("/api/agent/list").json()["agents"]
    return next(
        a["id"]
        for a in agents
        if a.get("status", "active") == "active"
        and not a.get("governance", {}).get("capabilities_required")
    )


def _cleanup_scheme(api, scheme_id: str) -> None:
    detail = api.get(f"/api/schemes/{scheme_id}")
    if detail.status != 200:
        return
    if detail.json().get("enabled"):
        api.post(f"/api/schemes/{scheme_id}/disable")
    api.delete(f"/api/schemes/{scheme_id}")


def test_orchestration_scheme_ui_flow(page, api):
    suffix = uuid4().hex[:8]
    seed_id = f"e2e_seed_{suffix}"
    seed_name = f"E2E 种子方案 {suffix}"
    sid = f"e2e_ui_{suffix}"
    name = f"E2E UI 方案 {suffix}"
    new_name = name + "-改"
    trigger = f"e2e_trigger_{suffix}"
    aid = _active_agent_id(api)

    seeded = api.post(
        "/api/schemes",
        json_body={
            "scheme_id": seed_id,
            "name": seed_name,
            "trigger_types": [f"e2e_seed_trigger_{suffix}"],
            "entry_role": "entry",
            "roles": {"entry": {"agent_id": aid}},
        },
    )
    assert seeded.ok, seeded.text
    try:
        with (
            page.expect_response(
                lambda r: r.url.endswith("/api/schemes") and r.request.method == "GET",
                timeout=20_000,
            ) as list_info,
            page.expect_response(
                lambda r: r.url.endswith(f"/api/schemes/{seed_id}")
                and r.request.method == "GET",
                timeout=20_000,
            ) as get_info,
        ):
            page.get_by_test_id(S.open_orchestration).click()

        root = page.get_by_test_id(S.orchestration_root)
        root.wait_for(state="visible", timeout=15_000)

        list_payload = list_info.value.json()
        assert list_info.value.status == 200, list_payload
        assert any(
            s["scheme_id"] == seed_id and s["name"] == seed_name
            for s in list_payload["schemes"]
        ), list_payload
        get_payload = get_info.value.json()
        assert get_info.value.status == 200, get_payload
        assert get_payload["scheme_id"] == seed_id and get_payload["name"] == seed_name

        # 列表与首个方案的 GET /{id} 都真的被页面消费
        wait_until(
            lambda: seed_name in root.inner_text()
            and root.get_by_label("方案 ID").input_value() == seed_id,
            timeout=15,
            description="方案装配页应渲染列表并自动打开首个方案",
        )

        # 新建方案草稿
        root.get_by_role("button", name="新建方案").first.click()
        root.get_by_label("方案 ID").fill(sid)
        root.get_by_label("名称", exact=True).fill(name)
        root.get_by_label("触发类型").fill(trigger)

        # 静态校验失败：空角色 → 渲染未通过原因
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/schemes/{sid}/validate")
            and r.request.method == "POST",
            timeout=15_000,
        ) as invalid_info:
            root.get_by_role("button", name="静态校验").click()
        invalid = invalid_info.value.json()
        assert invalid_info.value.status == 200, invalid
        assert invalid["valid"] is False and invalid["errors"], invalid
        first_error = invalid["errors"][0]
        wait_until(
            lambda: "项未通过" in root.inner_text()
            and _norm(first_error) in _norm(root.inner_text()),
            timeout=10,
            description="静态校验失败应渲染错误明细",
        )

        # 添加角色并绑定 Agent → 校验通过
        root.get_by_label("角色名").fill("entry")
        root.get_by_role("button", name="添加角色").click()
        root.get_by_label("绑定 Agent").select_option(aid)
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/schemes/{sid}/validate")
            and r.request.method == "POST",
            timeout=15_000,
        ) as valid_info:
            root.get_by_role("button", name="静态校验").click()
        assert valid_info.value.json()["valid"] is True, valid_info.value.text()
        wait_until(
            lambda: "校验通过" in root.inner_text(),
            timeout=10,
            description="静态校验通过结果应渲染",
        )

        # 保存（POST /api/schemes）
        with page.expect_response(
            lambda r: r.url.endswith("/api/schemes") and r.request.method == "POST",
            timeout=15_000,
        ) as save_info:
            root.get_by_role("button", name="保存", exact=True).click()
        assert save_info.value.status == 200, save_info.value.text()
        sent = save_info.value.request.post_data_json
        assert sent["scheme_id"] == sid, sent
        assert sent["name"] == name, sent
        assert sent["trigger_types"] == [trigger], sent
        assert sent["roles"]["entry"]["agent_id"] == aid, sent
        assert sent["enabled"] is False, sent
        wait_until(
            lambda: "方案已保存" in root.inner_text() and name in root.inner_text(),
            timeout=10,
            description="保存后应提示并刷新左侧方案列表",
        )

        # 刷新触发 GET /api/schemes/{id}
        with (
            page.expect_response(
                lambda r: r.url.endswith("/api/schemes") and r.request.method == "GET",
                timeout=15_000,
            ),
            page.expect_response(
                lambda r: r.url.endswith(f"/api/schemes/{sid}")
                and r.request.method == "GET",
                timeout=15_000,
            ) as refresh_info,
        ):
            root.get_by_role("button", name="刷新方案").click()
        assert refresh_info.value.status == 200
        assert refresh_info.value.json()["name"] == name
        wait_until(
            lambda: root.get_by_label("名称", exact=True).input_value() == name,
            timeout=10,
            description="刷新后表单应回填服务端方案内容",
        )

        # 更新（PUT /api/schemes/{id}）
        root.get_by_label("名称", exact=True).fill(new_name)
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/schemes/{sid}")
            and r.request.method == "PUT",
            timeout=15_000,
        ) as put_info:
            root.get_by_role("button", name="保存", exact=True).click()
        assert put_info.value.status == 200, put_info.value.text()
        assert put_info.value.request.post_data_json["name"] == new_name
        wait_until(lambda: "方案已保存" in root.inner_text(), timeout=10)
        assert api.get(f"/api/schemes/{sid}").json()["name"] == new_name

        # 启用 → 停用（toggleRow 与列表回读）
        switch = root.locator(f'[aria-label="启停方案 {sid}"]')
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/schemes/{sid}/enable")
            and r.request.method == "POST",
            timeout=15_000,
        ) as enable_info:
            root.get_by_role("button", name="启用", exact=True).click()
        assert enable_info.value.status == 200, enable_info.value.text()
        assert enable_info.value.json()["enabled"] is True
        wait_until(
            lambda: "方案已启用" in root.inner_text()
            and switch.get_attribute("aria-checked") == "true",
            timeout=10,
            description="启用后提示与左侧开关应同步",
        )
        assert api.get(f"/api/schemes/{sid}").json()["enabled"] is True

        with page.expect_response(
            lambda r: r.url.endswith(f"/api/schemes/{sid}/disable")
            and r.request.method == "POST",
            timeout=15_000,
        ) as disable_info:
            root.get_by_role("button", name="停用", exact=True).click()
        assert disable_info.value.status == 200, disable_info.value.text()
        assert disable_info.value.json()["enabled"] is False
        wait_until(
            lambda: "方案已停用" in root.inner_text()
            and switch.get_attribute("aria-checked") == "false",
            timeout=10,
            description="停用后提示与左侧开关应同步",
        )
        assert api.get(f"/api/schemes/{sid}").json()["enabled"] is False

        # 删除：必须经过确认框（DELETE /api/schemes/{id}）
        root.get_by_role("button", name="删除", exact=True).click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible", timeout=10_000)
        assert "删除此方案" in dialog.inner_text()
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/schemes/{sid}")
            and r.request.method == "DELETE",
            timeout=15_000,
        ) as delete_info:
            dialog.get_by_role("button", name="删除", exact=True).click()
        assert delete_info.value.status == 200, delete_info.value.text()
        wait_until(
            lambda: "方案已删除" in root.inner_text()
            and root.get_by_label("方案 ID").input_value() == seed_id
            and sid not in root.inner_text(),
            timeout=10,
            description="删除后应回到剩余方案并移除该行",
        )
    finally:
        _cleanup_scheme(api, sid)
        _cleanup_scheme(api, seed_id)


def test_mission_monitor_ui(page, fixtures):
    uid = str((fixtures.get("user") or {}).get("id") or "")
    assert uid, fixtures
    home = Path(os.environ["SOTABAND_HOME"]) / uid
    home.mkdir(parents=True, exist_ok=True)
    suffix = uuid4().hex[:10]
    mid = f"e2emission{suffix}"
    alert = f"e2ealert{suffix}"
    sid = f"e2e_scheme_{suffix}"
    idem = f"e2e-idem-{mid}"
    sha = f"e2e-sha-{suffix}"

    backups = {
        name: (home / name).read_bytes()
        for name in _DB_FILES
        if (home / name).exists()
    }
    for name in _DB_FILES:
        (home / name).unlink(missing_ok=True)

    store = MissionStore(home / "mission.db")
    try:
        mission = MissionState(
            mission_id=mid,
            alert_id=alert,
            scheme_id=sid,
            trigger_type="e2e_trigger_ui",
            phase="COMPLETED",
            authority_epoch=3,
            deadline_ms=now_ms() + 60_000,
            review_count=2,
            disposition="E2E 已处置",
        )
        state = AuthorityState(
            authority_epoch=3, status="LOCAL_HELD", holder_mission_id=mid
        )
        fact = OutboxRecord(
            kind="result",
            idempotency_key=idem,
            payload_json={
                "mission_id": mid,
                "alert_id": alert,
                "note": "E2E_OUTBOX_NOTE",
            },
            status="PENDING",
            ttl_ms=60_000,
        )
        store.save(state, [mission], [fact])
        artifact = ArtifactRef(
            file_id="f_" + uuid4().hex[:12],
            file_name="e2e-evidence.png",
            media_type="image/png",
            upload_state="uploaded",
            sha256=sha,
            quality={"blur": 0.12},
            mission_id=mid,
            alert_id=alert,
        )
        ArtifactStore(store).register(artifact)
    finally:
        store.close()
    audit = MissionAuditStore(home / "mission_audit.db")
    try:
        audit.record("mission_created", mid, alert, scheme_id=sid)
        audit.record("tool_executed", mid, alert, note="E2E_AUDIT_TOOL_DONE")
    finally:
        audit.close()

    seen = []

    def _on_response(response):
        if "/api/missions" in response.url:
            seen.append(response)

    page.on("response", _on_response)
    try:
        page.get_by_test_id(S.open_task_monitor).click()
        root = page.get_by_test_id(S.task_monitor_root)
        root.wait_for(state="visible", timeout=15_000)

        def _has(predicate) -> bool:
            return any(r.request.method == "GET" and predicate(r.url) for r in seen)

        def _wait_response(predicate, description: str) -> None:
            # 同步 Playwright 的事件回调只在调用 Playwright API 时派发，
            # 纯 time.sleep 轮询会永远看不到后续响应，这里用 wait_for_timeout 泵一下。
            def _probe() -> bool:
                page.wait_for_timeout(100)
                return _has(predicate)

            wait_until(_probe, timeout=15, description=description)

        _wait_response(
            lambda u: u.endswith("/api/missions/runtime-overview"),
            "任务监控页应请求运行总览",
        )
        _wait_response(
            lambda u: u.split("?")[0].endswith("/api/missions") and "?" in u,
            "任务监控页应请求任务列表",
        )
        _wait_response(
            lambda u: u.split("?")[0].endswith(f"/api/missions/{mid}"),
            "有任务时应自动请求详情",
        )
        _wait_response(
            lambda u: u.split("?")[0].endswith(f"/api/missions/{mid}/audit"),
            "有任务时应自动请求审计事件",
        )

        overview_resp = next(
            r for r in seen if r.url.endswith("/api/missions/runtime-overview")
        )
        overview = overview_resp.json()
        assert overview_resp.status == 200, overview
        assert overview["source"] == "workbench", overview
        assert overview["authority"]["status"] == "LOCAL_HELD", overview
        assert overview["authority"]["authority_epoch"] == 3, overview
        assert overview["host"]["alive"] is False, overview
        assert overview["outbox"] == {"pending": 1, "expired": 0}, overview

        blob = _norm(root.inner_text())
        assert "个人运行库" in blob, blob
        assert "LOCAL_HELD" in blob, blob
        assert f"代次 {overview['authority']['authority_epoch']}" in blob, blob
        assert f"已启用 {overview['enabled_scheme_count']} 个方案" in blob, blob
        assert f"待报 {overview['outbox']['pending']}" in blob, blob
        assert f"转人工 {overview['outbox']['expired']}" in blob, blob
        assert "宿主离线 · 仅显示已落盘的状态，无法中止任务" in blob, blob

        list_resp = next(
            r
            for r in seen
            if r.request.method == "GET"
            and r.url.split("?")[0].endswith("/api/missions")
            and "?" in r.url
        )
        listing = list_resp.json()
        row = next(m for m in listing["missions"] if m["mission_id"] == mid)
        assert row["scheme_id"] == sid and row["trigger_type"] == "e2e_trigger_ui", row
        assert row["phase"] == "COMPLETED" and row["sync_status"] == "PENDING", row
        wait_until(
            lambda: all(v in _norm(root.inner_text()) for v in (mid, sid, "e2e_trigger_ui", "COMPLETED", "PENDING", "代次 3")),
            timeout=10,
            description="任务列表应渲染接口返回的任务行",
        )

        detail_resp = next(
            r
            for r in seen
            if r.request.method == "GET"
            and r.url.split("?")[0].endswith(f"/api/missions/{mid}")
            and not r.url.split("?")[0].endswith("/audit")
        )
        detail = detail_resp.json()
        assert detail["mission"]["disposition"] == "E2E 已处置", detail
        assert detail["artifacts"][0]["file_name"] == "e2e-evidence.png", detail
        assert detail["outbox"][0]["idempotency_key"] == idem, detail

        audit_resp = next(
            r
            for r in seen
            if r.request.method == "GET"
            and r.url.split("?")[0].endswith(f"/api/missions/{mid}/audit")
        )
        events = audit_resp.json()["events"]
        assert [e["event_type"] for e in events] == [
            "tool_executed",
            "mission_created",
        ], events

        wait_until(
            lambda: all(
                v in _norm(root.inner_text())
                for v in (
                    alert,
                    "复审 2 次",
                    "E2E 已处置",
                    "tool_executed",
                    "mission_created",
                )
            ),
            timeout=10,
            description="任务详情头部与审计时间轴应渲染接口数据",
        )
        def pre_text() -> str:
            return "\n".join(root.locator("pre").all_inner_texts())
        wait_until(
            lambda: "E2E_AUDIT_TOOL_DONE" in pre_text() and sid in pre_text(),
            timeout=10,
            description="审计事件 details 应渲染",
        )

        # 补报队列
        root.get_by_role("button", name=re.compile("补报队列")).click()
        wait_until(
            lambda: idem in root.inner_text(),
            timeout=10,
            description="补报队列页签应渲染 outbox 记录",
        )
        outbox_view = _norm(root.inner_text())
        assert "result · archive" in outbox_view, outbox_view
        assert "已尝试 0 次" in outbox_view, outbox_view

        # 证据产物
        root.get_by_role("button", name=re.compile("证据产物")).click()
        wait_until(
            lambda: "e2e-evidence.png" in root.inner_text(),
            timeout=10,
            description="证据产物页签应渲染 artifact 记录",
        )
        files_view = _norm(root.inner_text())
        assert artifact.file_id in files_view, files_view
        assert sha in files_view, files_view
        assert "image/png" in files_view and "uploaded" in files_view, files_view
        assert "0.12" in files_view, files_view

        # 审计事件类型筛选
        root.get_by_role("button", name=re.compile("审计时间轴")).click()
        wait_until(
            lambda: "E2E_AUDIT_TOOL_DONE" in pre_text(),
            timeout=10,
            description="切回审计时间轴应恢复事件列表",
        )
        with page.expect_response(
            lambda r: f"/api/missions/{mid}/audit" in r.url
            and "event_type=mission_created" in r.url,
            timeout=15_000,
        ) as filtered_info:
            root.get_by_label("事件类型").select_option("mission_created")
        filtered = filtered_info.value.json()["events"]
        assert [e["event_type"] for e in filtered] == ["mission_created"], filtered
        wait_until(
            lambda: "E2E_AUDIT_TOOL_DONE" not in pre_text() and sid in pre_text(),
            timeout=10,
            description="按事件类型筛选后应只渲染 mission_created",
        )

        # 执行阶段筛选：RUNNING 无匹配 → 回到全部
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/missions")
            and "phase=RUNNING" in r.url,
            timeout=15_000,
        ) as running_info:
            root.get_by_label("执行阶段").select_option("RUNNING")
        assert running_info.value.json()["missions"] == [], running_info.value.text()
        wait_until(
            lambda: "暂无匹配任务" in root.inner_text()
            and "选择一条任务查看审计与证据" in root.inner_text(),
            timeout=10,
            description="阶段筛选无结果时应显示空态",
        )
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/missions")
            and "phase=" not in r.url,
            timeout=15_000,
        ):
            root.get_by_label("执行阶段").select_option("")
        wait_until(
            lambda: mid in root.inner_text(),
            timeout=10,
            description="恢复全部阶段后任务行应重新出现",
        )

        # 关闭自动刷新，避免清理临时库后仍有定时请求
        auto = root.get_by_label(re.compile("自动刷新"))
        if auto.is_checked():
            auto.uncheck()
    finally:
        # 清理隔离根因：仅 uncheck「自动刷新」会触发 useEffect([auto, refresh]) 无条件再发一轮 refresh，
        # 若立即 unlink mission.db 会撞后端未返回请求持有的只读 sqlite 句柄（Windows WinError 32）。
        # 先切回对话页卸载 TaskMonitorView（走 effect 卸载 clearInterval、不再新发 refresh），
        # 确认组件 detach 并等 networkidle 排空在途请求（snapshot() 连接随响应返回前关闭）后再删库。
        try:
            tab = page.locator('[data-view="chat"]')
            if tab.count() > 0 and tab.first.is_visible():
                tab.first.click()
            page.get_by_test_id(S.task_monitor_root).wait_for(state="detached", timeout=10_000)
            page.wait_for_load_state("networkidle", timeout=15_000)
        finally:
            for name in _DB_FILES:
                (home / name).unlink(missing_ok=True)
            for name, data in backups.items():
                (home / name).write_bytes(data)
