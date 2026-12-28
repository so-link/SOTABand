"""交互 Agent 跨轮附件恢复、路径参数识别与选工具/选模式取消的浏览器回归。

覆盖本地两个提交（df531e9 收紧路径参数识别、8e7a217 跨轮附件恢复与取消统一）：
- 候选工具卡、模式卡真实点击后，前端只发选择消息（attachments=[]），
  后端必须用首轮 pending 保存的 original_query 与附件继续填参；
- 参数收集阶段附件只填未填的路径参数，按声明顺序映射且不覆盖已填值；
  仅剩非路径参数时只发附件不写空串/路径，页面给出明确提示且状态保持；
- sample_ids 等说明里带「图像」的 ID 参数被当普通字符串接收（c201 不再要求找文件）；
- 多候选选工具、选模式阶段支持取消词（含大小写），取消后旧 pending 不复活；
- 工具真实经网关确认门执行，回执 message 原样回显参数并在结果卡渲染到 DOM。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e

_TOOL_CODE = (
    "def execute(**kwargs):\n"
    "    items = [f\"{k}={kwargs[k]}\" for k in sorted(kwargs)]\n"
    "    return {\"status\": \"success\", \"message\": \"E2E_AM_RECEIPT \" + \" | \".join(items), \"data\": dict(kwargs)}\n"
)

_MODES_MD = """
## 模式定义
### 模式 1：train
- 模式标识：train
- 描述：训练模式
### 模式 2：predict
- 模式标识：predict
- 描述：预测模式
"""


def _run_id() -> str:
    return os.environ.get("E2E_RUN_ID", "local")


def _home_root() -> Path:
    return Path(os.environ["SOTABAND_HOME"]).resolve()


def _tool_spec(title: str, rows: list[tuple], multi: bool) -> str:
    table = ["| 参数名 | 类型 | 必填 | 默认值 | 说明 |", "| --- | --- | --- | --- | --- |"]
    for name, ptype, required, default, desc in rows:
        table.append(f"| {name} | {ptype} | {'是' if required else '否'} | {default} | {desc} |")
    modes_block = _MODES_MD if multi else ""
    return (
        f"# {title}\n\n"
        "## 功能概述\n\n"
        "E2E 交互 Agent 回归临时夹具，原样回显收到的执行参数。\n\n"
        "## 输入规范\n\n" + "\n".join(table) + "\n"
        + modes_block
        + "\n## 输出规范\n\n返回包含参数键值的结果与 message。\n\n"
        "## 依赖环境\n\n无第三方依赖。\n\n"
        "## 运行机制\n\n调用 execute(**kwargs) 返回输入参数。\n"
    )


def _register_tools(api, specs: list[dict]) -> list[str]:
    created: list[str] = []
    for item in specs:
        tid, name = item["id"], item["name"]
        spec_md = _tool_spec(name, item["rows"], item["multi"])
        resp = api.post(
            "/api/tool/register",
            json_body={
                "specMd": spec_md,
                "code": _TOOL_CODE,
                "toolId": tid,
                "toolName": name,
                "version": "0.1.0",
                "tags": ["E2EAM"],
            },
        )
        assert resp.status == 200, f"注册工具 {tid} 失败：HTTP {resp.status} {resp.text[:400]}"

        detail = api.get(f"/api/tool/{tid}")
        assert detail.status == 200, detail.text[:300]
        body = detail.json() or {}
        expected_names = [r[0] for r in item["rows"] if r[0] != "mode"]
        actual_meta = [p for p in (body.get("param_meta") or []) if p.get("name") != "mode"]
        assert [p.get("name") for p in actual_meta] == expected_names, (
            f"{tid} param_meta 未按表格确定性解析：{actual_meta}"
        )
        assert all(p.get("required") for p in actual_meta), f"{tid} 必填参数丢失：{actual_meta}"
        mode_ids = [m.get("id") for m in (body.get("modes") or [])]
        assert mode_ids == (["train", "predict"] if item["multi"] else []), (
            f"{tid} modes 与预期不符：{mode_ids}"
        )

        ws = api.post(
            "/api/tool/workspace",
            json_body={"id": tid, "name": name, "tags": ["E2EAM"]},
        )
        assert ws.status == 200, f"加入工具空间失败 {tid}：{ws.text[:300]}"
        created.append(tid)
    return created


def _cleanup(api, tool_ids: list[str], session_ids: set[str]) -> None:
    for sid in sorted(session_ids):
        api.get(f"/api/chat/sessions/{sid}")
        api.delete(f"/api/chat/sessions/{sid}")
    for tid in tool_ids:
        api.delete(f"/api/tool/workspace/{tid}")
        api.delete(f"/api/tool/{tid}")


def _is_chat_send(response) -> bool:
    return response.url.split("?", 1)[0].endswith("/api/chat/send") and response.request.method == "POST"


def _record_session(body: dict, session_ids: set[str]) -> None:
    sid = body.get("sessionId") or body.get("session_id")
    assert sid, f"/api/chat/send 请求缺少 sessionId：{body}"
    session_ids.add(str(sid))


def _open_fresh_chat(page) -> None:
    # 工作空间工具由测试在页面首载后经 API 写入；刷新一次让 MainLayout 重新拉取 workspace 清单。
    page.reload(wait_until="domcontentloaded")
    # 先等网络静默：既保证 React 已挂载（domcontentloaded 时 tab.count() 可能还是 0），
    # 也保证 prefs-sync 异步 GET /api/auth/prefs 已把远端 activeView/openViews/confirmPolicy 应用到 store。
    # 远端 ui.views 是用户级 platform.db 持久化的，前序用例可能把 activeView 留成 tool-editor 等。
    page.wait_for_load_state("networkidle", timeout=20_000)

    def _ensure_chat_view() -> bool:
        page.wait_for_timeout(100)
        inp = page.get_by_test_id(S.chat_input)
        if inp.count() > 0 and inp.first.is_visible():
            return True
        tab = page.locator('[data-view="chat"]').first
        if tab.count() > 0 and tab.is_visible():
            tab.click()
        return False

    wait_until(_ensure_chat_view, timeout=20, description="真实点击并稳定在对话视图（chat-input 可见）")

    # 与首屏 loadMessagesFromApi / switchSession 收敛后，再点击「新建对话」开启独立 sessionId。
    new_btn = page.get_by_test_id("chat-new-session")
    if new_btn.count() > 0 and new_btn.first.is_visible():
        new_btn.first.click()
        wait_until(
            lambda: page.locator('[data-role="user"]').count() == 0
            and page.locator('[data-role="agent"]').count() == 0,
            timeout=10,
            description="新建对话后旧消息清空",
        )

    def _ensure_manual_policy() -> bool:
        policy = page.get_by_test_id("chat-confirm-policy")
        if policy.input_value() != "manual":
            policy.select_option("manual")
        page.wait_for_timeout(100)
        return policy.input_value() == "manual" and policy.is_enabled()

    wait_until(_ensure_manual_policy, timeout=10, description="确认策略稳定为 manual（不被远端偏好覆盖）")
    assert page.get_by_test_id(S.chat_input).is_visible(), "设置策略后仍处于对话视图"


def _drop_files(page, files: list[tuple[str, str]]) -> list[str]:
    """向聊天视图真实派发 OS 文件 drop，返回按页面 chip 顺序排列的 fileId。"""
    assert not page.get_by_test_id(S.chat_root).locator('div[title^="f_"]').count(), (
        "上一次发送后输入框仍残留附件 chip"
    )
    payload = [{"name": name, "content": content} for name, content in files]
    uploads: list = []

    def _on_response(resp) -> None:
        if resp.request.method == "POST" and resp.url.split("?", 1)[0].endswith("/api/file/upload"):
            uploads.append(resp)

    page.on("response", _on_response)
    try:
        # 候选卡按钮在忙窗内也可点击，不能把「按钮可点」当成「流已空闲」：ChatView.handleDrop 在
        # isSending=True 时直接 return 根本不发 /api/file/upload。先等输入框恢复 enabled（isSending=False）再派发 drop。
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_enabled(),
            timeout=20,
            description="拖入文件前等待聊天流空闲（chat-input 可用）",
        )
        page.evaluate(
            """(items) => {
                const dt = new DataTransfer();
                for (const item of items) {
                    dt.items.add(new File([item.content], item.name, { type: 'text/csv' }));
                }
                const view = document.querySelector('[data-testid="chat-view"]');
                if (!view) throw new Error('chat-view missing');
                view.dispatchEvent(new DragEvent('drop', {
                    bubbles: true, cancelable: true, dataTransfer: dt,
                }));
            }""",
            payload,
        )

        def _all_uploaded() -> bool:
            page.wait_for_timeout(100)
            return len(uploads) >= len(files)

        wait_until(_all_uploaded, timeout=30, description=f"{len(files)} 个聊天附件上传完成")
    finally:
        page.remove_listener("response", _on_response)

    assert len(uploads) == len(files), f"上传请求数异常：{len(uploads)} != {len(files)}"
    assert all(r.status == 200 for r in uploads), f"附件上传非 200：{[r.status for r in uploads]}"

    chips = page.get_by_test_id(S.chat_root).locator('div[title^="f_"]')
    expected_labels = [f"@{name}" for name, _ in files]
    wait_until(
        lambda: [t.strip() for t in chips.all_inner_texts()] == expected_labels,
        timeout=20,
        description=f"附件 chip 按顺序渲染：{expected_labels}",
    )
    fids = [chips.nth(i).get_attribute("title") or "" for i in range(chips.count())]
    assert all(re.fullmatch(r"f_[0-9a-f]{12}", fid) for fid in fids), f"非法 fileId 凭证：{fids}"
    return fids


def _send_text(
    page, text: str, session_ids: set[str], expected_file_ids: list[str] | None = None
) -> dict:
    page.get_by_test_id(S.chat_input).fill(text)
    with page.expect_response(_is_chat_send, timeout=30_000) as info:
        page.get_by_test_id(S.chat_send).click()
    resp = info.value
    assert resp.status == 200, f"/api/chat/send 非 200：{resp.status}"
    body = resp.request.post_data_json or {}
    _record_session(body, session_ids)
    assert body.get("content") == text, f"发送文本与页面输入不一致：{body.get('content')!r} != {text!r}"
    if expected_file_ids is not None:
        got_ids = [a.get("fileId") for a in (body.get("attachments") or [])]
        assert got_ids == list(expected_file_ids), f"附件凭证载荷不符：{got_ids} != {expected_file_ids}"
    return body


def _click_chat_action(
    page, locator, session_ids: set[str], expected_content: str
) -> dict:
    locator.wait_for(state="visible", timeout=20_000)
    # 流式期间卡片按钮按 isSending 暂不可点：用条件等待恢复（非固定 sleep），不放宽最终可点断言。
    wait_until(
        lambda: locator.is_enabled(),
        timeout=20,
        description=f"卡片按钮恢复可点击：{expected_content}",
    )
    with page.expect_response(_is_chat_send, timeout=30_000) as info:
        locator.click()
    resp = info.value
    assert resp.status == 200, f"卡片动作 /api/chat/send 非 200：{resp.status}"
    body = resp.request.post_data_json or {}
    _record_session(body, session_ids)
    assert body.get("content") == expected_content, (
        f"卡片发送的选择文本不符：{body.get('content')!r} != {expected_content!r}"
    )
    # 关键契约：卡片点击只发选择消息、不带附件，跨轮附件必须由后端 pending 恢复。
    assert (body.get("attachments") or []) == [], f"卡片点击不应重复携带附件：{body.get('attachments')}"
    return body


def _wait_agent_text(
    page, contains: list[str], not_contains: list[str] | None = None, timeout: float = 45
) -> str:
    last = page.locator('[data-role="agent"]').last
    forbidden = not_contains or []

    def _check() -> bool:
        txt = last.inner_text()
        return all(c in txt for c in contains) and not any(b in txt for b in forbidden)

    wait_until(
        _check,
        timeout=timeout,
        description=f"最后一条助手消息包含 {contains} 且不含 {forbidden}",
    )
    return last.inner_text()


def _receipt_kv(page, index: int) -> dict[str, str]:
    items = page.locator('[data-testid="chat-message-list"] p').filter(has_text="E2E_AM_RECEIPT ")
    wait_until(
        lambda: items.count() >= index,
        timeout=45,
        description=f"第 {index} 张工具执行结果卡回执渲染",
    )
    text = items.nth(index - 1).inner_text()
    payload = text.split("E2E_AM_RECEIPT ", 1)[1].strip()
    kv: dict[str, str] = {}
    for part in payload.split(" | "):
        key, value = part.split("=", 1)
        kv[key] = value
    return kv


def test_am1_cross_selection_restore_and_exec_confirm(page, api):
    run = _run_id()
    tid_a, tid_b, tid_g = f"e2e-am-a-{run}", f"e2e-am-b-{run}", f"e2e-am-g-{run}"
    name_a, name_b, name_g = "E2E奶昔分析甲", "E2E奶昔分析乙", "E2E城市天气丙"
    tools = [
        {
            "id": tid_a, "name": name_a, "multi": True,
            "rows": [
                ("csv_file", "string", True, "-", "CSV 数据文件的路径"),
                ("model_type", "string", True, "-", "回归模型类型"),
            ],
        },
        {
            "id": tid_b, "name": name_b, "multi": True,
            "rows": [
                ("csv_file", "string", True, "-", "CSV 数据文件的路径"),
                ("model_type", "string", True, "-", "回归模型类型"),
            ],
        },
        {
            "id": tid_g, "name": name_g, "multi": False,
            "rows": [("city", "string", True, "-", "城市名称")],
        },
    ]
    session_ids: set[str] = set()
    created: list[str] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        csv_content = "col_a,col_b\n1,2\nE2E_AM_FILE_ONE\n"
        fids = _drop_files(page, [(f"am1-data-{run}.csv", csv_content)])
        fid_a = fids[0]
        marker = f"E2EAM_M1_{run}"
        query = f"我要分析这份奶昔数据，用工具跑，模型用 random_forest {marker}"
        assert name_a not in query and name_b not in query and tid_a not in query

        body1 = _send_text(page, query, session_ids, expected_file_ids=[fid_a])
        ws_ids = body1.get("workspaceToolIds") or []
        assert {tid_a, tid_b, tid_g}.issubset(set(ws_ids)), f"工具空间未随请求传递：{ws_ids}"

        _wait_agent_text(page, ["请确认要使用的工具", "找到 2 个可能匹配的工具"])
        buttons = page.locator('[data-testid="chat-message-list"] button')
        btn_a = buttons.filter(has_text=name_a)
        btn_b = buttons.filter(has_text=name_b)
        assert btn_a.count() == 1 and btn_b.count() == 1
        assert btn_a.inner_text().strip().startswith("1")
        assert btn_b.inner_text().strip().startswith("2")

        # 真实点击候选工具卡 → 进入模式选择，原卡被消费禁用。
        _click_chat_action(page, btn_a, session_ids, f"我选择第1个工具：{name_a}")
        _wait_agent_text(page, [f"「{name_a}」支持以下模式", "请选择要使用的模式"])
        assert btn_a.is_disabled(), "候选工具点选后应防止重复选择"
        assert page.get_by_text(f"已选择 {name_a}", exact=True).first.is_visible()

        # 真实点击模式卡 predict：本轮只发 "predict"，csv_file 与模型参数须来自首轮恢复。
        mode_btns = page.get_by_role("button", name=re.compile(r"predict"))
        assert mode_btns.count() == 1
        _click_chat_action(page, mode_btns.first, session_ids, "predict")
        _wait_agent_text(page, ["请确认执行工具", f"即将执行工具 {name_a}"])
        assert page.get_by_text("已选择 predict", exact=True).first.is_visible()

        # 对抗：确认门只接受显式确认/取消，模糊回复不执行工具。
        _send_text(page, "再想想", session_ids, expected_file_ids=[])
        _wait_agent_text(page, ["请在确认卡上回复「确认」执行，或「取消」放弃。"])
        assert "E2E_AM_RECEIPT" not in page.get_by_test_id(S.chat_messages).inner_text()

        # 显式确认后真实执行，核对工具实际收到的全部参数与文件内容。
        _send_text(page, "确认", session_ids, expected_file_ids=[])
        kv = _receipt_kv(page, 1)
        assert set(kv) == {"csv_file", "mode", "model_type"}, f"执行参数集合异常：{kv}"
        assert kv["mode"] == "predict"
        assert kv["model_type"] == "random_forest"
        csv_path = Path(kv["csv_file"]).resolve()
        assert csv_path.is_relative_to(_home_root()), f"附件未落在临时用户目录：{csv_path}"
        assert csv_path.is_file() and csv_path.read_text(encoding="utf-8") == csv_content
        wait_until(
            lambda: page.get_by_text("已执行", exact=True).count() >= 1,
            timeout=10,
            description="执行确认卡回写已执行徽标",
        )

        # 同会话跨工具隔离：前一轮附件与参数不得继承到全新城市工具。
        marker5 = f"E2EAM_M5_{run}"
        query5 = f"现在查一下天气，用工具执行 {marker5}"
        _send_text(page, query5, session_ids, expected_file_ids=[])
        _wait_agent_text(page, ["city"], not_contains=["csv_file", "random_forest"])
        _send_text(page, "杭州", session_ids, expected_file_ids=[])
        _wait_agent_text(page, ["请确认执行工具"])
        _send_text(page, "确认", session_ids, expected_file_ids=[])
        kv2 = _receipt_kv(page, 2)
        assert kv2 == {"city": "杭州"}, f"跨工具参数污染：{kv2}"
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am2_selection_retry_merge_and_cancel(page, api):
    run = _run_id()
    tid_c, tid_d = f"e2e-am-c-{run}", f"e2e-am-d-{run}"
    name_c, name_d = "E2E奶昔丙", "E2E奶昔丁"
    row = [("csv_file", "string", True, "-", "CSV 数据文件的路径")]
    tools = [
        {"id": tid_c, "name": name_c, "multi": True, "rows": row},
        {"id": tid_d, "name": name_d, "multi": True, "rows": row},
    ]
    marker = f"E2EAM_M2_{run}"
    query = f"候选选择测试工具 {marker}"
    session_ids: set[str] = set()
    created: list[str] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        # 首轮带文件 A 停在多候选工具选择。
        _drop_files(page, [(f"am2-one-{run}.csv", "AM2_FILE_ONE\n")])
        _send_text(page, query, session_ids, expected_file_ids=None)
        _wait_agent_text(page, ["请确认要使用的工具"])
        c_buttons = page.locator('[data-testid="chat-message-list"] button').filter(has_text=name_c)
        btn_c = c_buttons.first
        wait_until(lambda: btn_c.is_enabled(), timeout=20, description="首轮候选卡按钮恢复可点")
        assert c_buttons.count() == 1

        # 未识别的选择回复 + 新附件：pending 保持并合并附件，页面提示重新选择。
        _drop_files(page, [(f"am2-two-{run}.csv", "AM2_FILE_TWO\n")])
        _send_text(page, "@@@###", session_ids, expected_file_ids=None)
        _wait_agent_text(page, ["请回复编号或工具名称来选择要使用的工具。"])
        # 旧卡仍按 hasLaterMessage 保持禁用；后端重选补发的新卡在当前最后一条消息上可点。
        assert btn_c.is_disabled(), "后端回复重选提示后前端原候选卡按钮按 hasLaterMessage 保持禁用"
        assert c_buttons.count() == 2, f"重选应补发一张新候选卡：按钮数 {c_buttons.count()}"
        btn_c_retry = c_buttons.last
        wait_until(
            lambda: btn_c_retry.is_enabled(),
            timeout=20,
            description="重选补发的新候选卡按钮恢复可点击",
        )

        # 建议 2 回归：输入框留有草稿文件 chip 与草稿文字时点卡片，只发选择消息且草稿原样保留。
        draft_fids = _drop_files(page, [(f"am2-draft-{run}.csv", "AM2_DRAFT\n")])
        draft_note = "未发送的草稿文字"
        page.get_by_test_id(S.chat_input).fill(draft_note)
        _click_chat_action(page, btn_c_retry, session_ids, f"我选择第1个工具：{name_c}")

        # 点击新候选卡选中工具 C → 进入模式选择（复用原有后端 original_query/附件恢复逻辑）。
        _wait_agent_text(page, [f"「{name_c}」支持以下模式"])
        assert page.get_by_test_id(S.chat_input).input_value() == draft_note, (
            "点击候选卡不应覆盖或清空输入框草稿文字"
        )
        draft_chip = page.get_by_test_id(S.chat_root).locator(f'div[title="{draft_fids[0]}"]')
        assert draft_chip.count() == 1, "点击候选卡不应夹带或清空输入框草稿附件 chip"

        # 通过输入框 UI 移除草稿 chip 并清空草稿文字（不发往后端），保持后续步骤输入框干净。
        draft_chip.locator("button").click()
        page.get_by_test_id(S.chat_input).fill("")
        wait_until(
            lambda: draft_chip.count() == 0 and page.get_by_test_id(S.chat_input).input_value() == "",
            timeout=5,
            description="草稿 chip 与草稿文本已清理",
        )

        # 选模式未命中时携带新附件：走 _pending_modes 附件合并分支并保持 pending。
        _drop_files(page, [(f"am2-three-{run}.csv", "AM2_FILE_THREE\n")])
        _send_text(page, "!!!", session_ids, expected_file_ids=None)
        _wait_agent_text(page, ["请回复编号或模式名称来选择要使用的模式。"])
        # 模式重选同理：旧模式卡禁用，新补发的模式卡可点；随后用 Cancel 走取消分支。
        mode_btns = page.locator('[data-testid="chat-message-list"] button').filter(has_text="train")
        assert mode_btns.count() >= 2, f"模式重选应补发一张新模式卡：train 按钮数 {mode_btns.count()}"
        assert mode_btns.first.is_disabled(), "旧模式卡应保持禁用"
        wait_until(
            lambda: mode_btns.last.is_enabled(),
            timeout=20,
            description="重选补发的新模式卡按钮恢复可点击",
        )

        # 大小写混合取消词 Cancel 命中统一 _EXEC_CANCEL_WORDS，清除选模式 pending。
        _send_text(page, "Cancel", session_ids, expected_file_ids=[])
        _wait_agent_text(page, ["已取消本次模式选择。还需要我做什么？"])

        # 纯编号 "1" 若旧 pending 未清除会再次被当作模式选择；取消后应走全新匹配并落入自由对话默认回复。
        _send_text(page, "1", session_ids, expected_file_ids=[])
        _wait_agent_text(page, [f"E2E_REPLY_{run}"], not_contains=["请回复编号或模式名称"])

        # 重新发起多候选 → 取消词「不用了」清除选工具 pending → 纯编号 "2" 同样不复活旧候选。
        _send_text(page, query, session_ids, expected_file_ids=[])
        _wait_agent_text(page, ["请确认要使用的工具"])
        btn_c_again = page.locator('[data-testid="chat-message-list"] button').filter(has_text=name_c).last
        wait_until(lambda: btn_c_again.is_enabled(), timeout=20, description="重新发起的候选卡按钮可点击")
        _send_text(page, "不用了", session_ids, expected_file_ids=[])
        _wait_agent_text(page, ["已取消本次工具选择。还需要我做什么？"])

        _send_text(page, "2", session_ids, expected_file_ids=[])
        _wait_agent_text(page, [f"E2E_REPLY_{run}"], not_contains=["请确认要使用的工具"])
        assert "E2E_AM_RECEIPT" not in page.get_by_test_id(S.chat_messages).inner_text(), (
            "全程只选/取消，不应执行任何工具"
        )
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am3_pending_attachment_scope_and_positional_mapping(page, api):
    run = _run_id()
    tid_e = f"e2e-am-e-{run}"
    name_e = "E2E双表分析戊"
    tools = [
        {
            "id": tid_e, "name": name_e, "multi": True,
            "rows": [
                ("file_a", "string", True, "-", "文件 A 路径"),
                ("file_b", "string", True, "-", "文件 B 路径"),
                ("model_type", "string", True, "-", "回归模型类型"),
            ],
        }
    ]
    session_ids: set[str] = set()
    created: list[str] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        # 首轮只给第 1 个路径文件并带场景标记：选 predict 后只自动填 file_a，追问 file_b。
        first_content = "col\nCSV_FIRST_BODY_E2E\n"
        fids1 = _drop_files(page, [(f"am3-first-{run}.csv", first_content)])
        query = f"处理双份表格数据，用工具 E2EAM_M3_{run}"
        _send_text(page, query, session_ids, expected_file_ids=fids1)
        _wait_agent_text(page, [f"「{name_e}」支持以下模式"])

        mode_btns = page.get_by_role("button", name=re.compile(r"predict"))
        assert mode_btns.count() == 1
        _click_chat_action(page, mode_btns.first, session_ids, "predict")
        _wait_agent_text(page, ["file_b"], not_contains=["file_a"])

        # 空文本 + 第 2 个文件附件：只填缺失路径参数 file_b，随后追问非路径参数 model_type。
        second_content = "col\nCSV_SECOND_BODY_E2E\n"
        fids2 = _drop_files(page, [(f"am3-second-{run}.csv", second_content)])
        assert page.get_by_test_id(S.chat_input).input_value() == ""
        assert page.get_by_test_id(S.chat_send).is_enabled(), "仅有附件时发送按钮应可用"
        _send_text(page, "", session_ids, expected_file_ids=fids2)
        _wait_agent_text(page, ["请提供", "model_type"], not_contains=["file_b"])

        # 对抗：仅剩非路径参数 model_type 时再发纯附件（空文本）→ 不写路径/空串，给出专门提示且状态不变。
        fids3 = _drop_files(page, [(f"am3-extra-{run}.csv", "CSV_EXTRA_BODY_E2E\n")])
        _send_text(page, "", session_ids, expected_file_ids=fids3)
        _wait_agent_text(page, ["已收到附件，但当前还需要输入", "model_type"])
        assert page.get_by_text("请确认执行工具", exact=False).count() == 0, (
            "非路径参数未填时不应进入执行确认门"
        )

        # 补文本值后参数齐全 → 确认执行，核对 file_a 未被后续附件覆盖、file_b 来自第二次附件。
        _send_text(page, "ridge", session_ids, expected_file_ids=[])
        _wait_agent_text(page, ["请确认执行工具"])
        _send_text(page, "确认", session_ids, expected_file_ids=[])

        kv = _receipt_kv(page, 1)
        assert set(kv) == {"file_a", "file_b", "mode", "model_type"}, f"参数键集合异常：{kv}"
        assert all(str(v).strip() for v in kv.values()), f"不应出现空串参数值：{kv}"
        assert kv["mode"] == "predict"
        assert kv["model_type"] == "ridge"
        pa, pb = Path(kv["file_a"]).resolve(), Path(kv["file_b"]).resolve()
        assert pa.is_relative_to(_home_root()) and pb.is_relative_to(_home_root())
        assert pa.is_file() and pa.read_text(encoding="utf-8") == first_content, (
            "已填的 file_a 被后续补参附件覆盖"
        )
        assert pb.is_file() and pb.read_text(encoding="utf-8") == second_content, (
            "file_b 未对应第二个附件"
        )
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am4_sample_ids_accepted_as_plain_string(page, api):
    run = _run_id()
    tid_f = f"e2e-am-f-{run}"
    name_f = "E2E样本编号工具己"
    tools = [
        {
            "id": tid_f, "name": name_f, "multi": False,
            "rows": [
                ("sample_ids", "string", True, "-", "要生成图像的样本 ID，多个用英文逗号分隔，如 c201,c202"),
                ("source_csv", "string", True, "-", "输入数据文件路径"),
            ],
        }
    ]
    session_ids: set[str] = set()
    created: list[str] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        query = f"样本编号与表格处理工具 E2EAM_M4_{run}"
        _send_text(page, query, session_ids, expected_file_ids=[])
        _wait_agent_text(page, ["sample_ids"], not_contains=["source_csv"])

        # 核心回归：sample_ids 描述含「图像」但本质是 ID；答 c201 必须直接接收并继续追问 source_csv，
        # 绝不能走「文件/路径」分支报「需要一个文件路径」。
        _send_text(page, "c201", session_ids, expected_file_ids=[])
        _wait_agent_text(
            page,
            ["请提供", "source_csv"],
            not_contains=["需要一个文件路径", "没有找到"],
        )

        # 追问真实路径参数 source_csv 时单独发文件附件（无文字）→ 自动填入后进入执行确认门。
        src_content = "col\nCSV_SOURCE_BODY_E2E\n"
        fids = _drop_files(page, [(f"am4-source-{run}.csv", src_content)])
        _send_text(page, "", session_ids, expected_file_ids=fids)
        _wait_agent_text(page, ["请确认执行工具"])

        _send_text(page, "确认", session_ids, expected_file_ids=[])
        kv = _receipt_kv(page, 1)
        assert set(kv) == {"sample_ids", "source_csv"}, f"单模式参数键集合异常：{kv}"
        assert kv["sample_ids"] == "c201"
        src_path = Path(kv["source_csv"]).resolve()
        assert src_path.is_relative_to(_home_root())
        assert src_path.is_file() and src_path.read_text(encoding="utf-8") == src_content
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am5_new_card_busy_window_not_marked_expired(page, api):
    """复检新增回归：新下发的未作答选择卡，在 isSending 忙窗内不得被标成「已失效」。

    因果链对照：
    - 假 LLM 规则给「你是会话标题生成器」加 2s 延迟（首轮 done 后后端 await 标题总结），
      制造确定性的 isSending 窗口；期间 chat-input disabled（即 isSending=True）；
    - 卡片徽标与按钮共用 disabled 时，忙窗内徽标会变成「已失效」，SSE 结束后才恢复「2 个候选」。
    """
    run = _run_id()
    tid_j, tid_k = f"e2e-am-j-{run}", f"e2e-am-k-{run}"
    name_j, name_k = "慢窗口工具甲", "慢窗口工具乙"
    row = [("csv_file", "string", True, "-", "CSV 数据文件的路径")]
    tools = [
        {"id": tid_j, "name": name_j, "multi": False, "rows": row},
        {"id": tid_k, "name": name_k, "multi": False, "rows": row},
    ]
    session_ids: set[str] = set()
    created: list[str] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        query = f"E2EAM_UX_SLOW_{run} 请用工具处理这组数据"
        assert name_j not in query and name_k not in query
        _send_text(page, query, session_ids, expected_file_ids=[])

        btn_j = page.locator('[data-testid="chat-message-list"] button').filter(has_text=name_j).last
        card_header = page.get_by_text("请确认要使用的工具", exact=True).first.locator("xpath=..")
        btn_j.wait_for(state="visible", timeout=20_000)

        # 在 chat-input 仍 disabled（即 isSending=True）期间采样卡片徽标和按钮状态。
        busy_samples: list[tuple[str, bool]] = []

        def _capture_busy() -> bool:
            page.wait_for_timeout(30)
            if not btn_j.count() or not page.get_by_test_id(S.chat_input).is_disabled():
                return False
            busy_samples.append((card_header.inner_text(), btn_j.is_enabled()))
            return True

        wait_until(
            _capture_busy,
            timeout=10,
            interval=0.05,
            description="在 isSending 忙窗（chat-input 禁用）内采样到新候选卡",
        )
        assert busy_samples, "未在 isSending 忙窗内采到候选卡样本"

        # 对照组：SSE 完全结束、isSending 归位后，同一张卡恢复「2 个候选」且按钮可点。
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_enabled(),
            timeout=15,
            description="标题总结结束、SSE 关闭后 isSending 复位",
        )
        final_header = card_header.inner_text()
        final_enabled = btn_j.is_enabled()
        assert "2 个候选" in final_header and final_enabled, (
            f"流结束后候选卡未恢复正常：header={final_header!r}, enabled={final_enabled}"
        )

        busy_header, busy_enabled = busy_samples[0]
        assert "已失效" not in busy_header, (
            "新下发的未作答候选卡在 isSending 忙窗内被误标为「已失效」：\n"
            f"  忙窗内：header={busy_header!r}, button_enabled={busy_enabled}, chat_input_disabled=True\n"
            f"  流结束后：header={final_header!r}, button_enabled={final_enabled}\n"
            "根因：InlineCard 徽标与按钮共用含 isSending 的 disabled（busy≠expired）；且前端 services/api/chat.ts "
            "收到 done 只 break switch 不结束读取，chat-store 仅在 finally 复位 isSending，导致 isSending "
            "拖过 done 后的标题总结 LLM 调用才结束（chat_routes.py 在 done 后 await _summarize_title）。"
        )

        # 复核恢复后的卡片仍可真实点击并继续后端流程。
        _click_chat_action(page, btn_j, session_ids, f"我选择第1个工具：{name_j}")
        _wait_agent_text(page, ["csv_file"])
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am6_adversarial_draft_not_leaked_to_candidate_or_mode_card(page, api):
    """UX #2 对抗复核：草稿文字含另一候选名与编号数字、且带附件 chip 时连点两张卡。

    即使草稿泄漏进选择回复（含数字 2 / 工具 I 名称），也会篡改候选选择或模式参数；
    这里断言请求只发选择文本、不带草稿附件，草稿在两次点卡后完整保留，并在用户主动发送时原样送达。
    """
    run = _run_id()
    tid_h, tid_i = f"e2e-am-h-{run}", f"e2e-am-i-{run}"
    name_h, name_i = "E2E草稿隔离子", "E2E草稿隔离丑"
    row = [("csv_file", "string", True, "-", "CSV 数据文件的路径")]
    tools = [
        {"id": tid_h, "name": name_h, "multi": True, "rows": row},
        {"id": tid_i, "name": name_i, "multi": True, "rows": row},
    ]
    session_ids: set[str] = set()
    created: list[str] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        src_content = "col\nAM6_ORIGINAL_SOURCE_CSV\n"
        fids_src = _drop_files(page, [(f"am6-src-{run}.csv", src_content)])
        query = f"处理数据工具 E2EAM_M6_{run}"
        _send_text(page, query, session_ids, expected_file_ids=fids_src)
        _wait_agent_text(page, ["请确认要使用的工具"])

        btn_h = page.locator('[data-testid="chat-message-list"] button').filter(has_text=name_h).last
        wait_until(lambda: btn_h.is_enabled(), timeout=20, description="首轮候选卡按钮恢复可点")

        # 准备高干扰草稿：文本含候选 #2 的名称和数字 2，并附一张草稿文件 chip（不点发送）。
        draft_content = "col\nAM6_DRAFT_CHIP_MUST_STAY\n"
        draft_fids = _drop_files(page, [(f"am6-draft-{run}.csv", draft_content)])
        draft_text = f"草稿里写了{name_i}还有数字2"
        page.get_by_test_id(S.chat_input).fill(draft_text)

        # 点击候选 #1：请求不得带草稿文字或草稿附件；草稿在点击后仍原样留在输入框。
        _click_chat_action(page, btn_h, session_ids, f"我选择第1个工具：{name_h}")
        _wait_agent_text(page, [f"「{name_h}」支持以下模式"])
        assert page.get_by_test_id(S.chat_input).input_value() == draft_text
        draft_chip = page.get_by_test_id(S.chat_root).locator(f'div[title="{draft_fids[0]}"]')
        assert draft_chip.count() == 1

        # 再点模式卡 predict：同样不携带草稿，选完 csv_file 已齐 → 直接进执行确认卡（属于工具 H）。
        mode_predict = page.get_by_role("button", name=re.compile(r"predict")).last
        _click_chat_action(page, mode_predict, session_ids, "predict")
        _wait_agent_text(page, ["请确认执行工具", f"即将执行工具 {name_h}"])
        assert page.get_by_test_id(S.chat_input).input_value() == draft_text, (
            "点击模式卡后草稿文字被覆盖或清空"
        )
        assert draft_chip.count() == 1, "点击模式卡后草稿附件 chip 被消费或清空"

        # 用户随后编辑输入文字并亲自点发送：草稿 chip 仍随本次显式发送送达后端。
        _send_text(page, "取消", session_ids, expected_file_ids=draft_fids)
        _wait_agent_text(page, ["已取消本次工具执行"])
        assert "E2E_AM_RECEIPT" not in page.get_by_test_id(S.chat_messages).inner_text(), (
            "执行确认被取消，不应产生工具执行结果"
        )
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am7_busy_window_click_deferred_and_not_lost(page, api):
    """忙窗内点击新候选卡：徽标/按钮不判失效，点击立即显示已选择且不丢消息，流结束后补发一次。"""
    run = _run_id()
    tid_j, tid_k = f"e2e-am-j-{run}", f"e2e-am-k-{run}"
    name_j, name_k = "慢窗口工具甲", "慢窗口工具乙"
    row = [("csv_file", "string", True, "-", "CSV 数据文件的路径")]
    tools = [
        {"id": tid_j, "name": name_j, "multi": False, "rows": row},
        {"id": tid_k, "name": name_k, "multi": False, "rows": row},
    ]
    session_ids: set[str] = set()
    created: list[str] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        query = f"E2EAM_UX_SLOW_{run} 请用工具处理这组数据"
        _send_text(page, query, session_ids, expected_file_ids=[])

        btn_k = page.locator('[data-testid="chat-message-list"] button').filter(has_text=name_k).last
        card_header = page.get_by_text("请确认要使用的工具", exact=True).first.locator("xpath=..")
        btn_k.wait_for(state="visible", timeout=20_000)

        # 在 isSending 忙窗（chat-input disabled）内候选卡即为「2 个候选」且按钮可点。
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_disabled() and btn_k.is_enabled(),
            timeout=10,
            description="忙窗内候选卡按钮处于可点击状态",
        )
        assert "2 个候选" in card_header.inner_text()
        assert "已失效" not in card_header.inner_text()

        # 忙窗内点击候选 #2：立即反馈「已选择」，HTTP 请求等忙线解除后自动补发。
        with page.expect_response(_is_chat_send, timeout=30_000) as info:
            btn_k.click()
            wait_until(
                lambda: "已选择" in card_header.inner_text() and "已失效" not in card_header.inner_text(),
                timeout=3,
                description="忙窗点击后立即显示已选择徽标",
            )
        resp = info.value
        assert resp.status == 200, f"忙窗补发 /api/chat/send 非 200：{resp.status}"
        body = resp.request.post_data_json or {}
        _record_session(body, session_ids)
        assert body.get("content") == f"我选择第2个工具：{name_k}", (
            f"忙窗补发内容不符：{body.get('content')!r}"
        )
        assert (body.get("attachments") or []) == [], f"忙窗补发不应带草稿附件：{body.get('attachments')}"

        # 补发的选择被后端识别并进入 csv_file 追问；已点选卡片始终保持已选择而非已失效。
        _wait_agent_text(page, ["csv_file"])
        assert "已选择" in card_header.inner_text() and "已失效" not in card_header.inner_text()
        assert "E2E_AM_RECEIPT" not in page.get_by_test_id(S.chat_messages).inner_text()
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def _slow_pair_tools(run: str) -> list[dict]:
    row = [("csv_file", "string", True, "-", "CSV 数据文件的路径")]
    return [
        {"id": f"e2e-am-j-{run}", "name": "慢窗口工具甲", "multi": False, "rows": row},
        {"id": f"e2e-am-k-{run}", "name": "慢窗口工具乙", "multi": False, "rows": row},
    ]


def _track_send_bodies(page, sink: list[dict]):
    def _on_request(req) -> None:
        if req.method == "POST" and req.url.split("?", 1)[0].endswith("/api/chat/send"):
            sink.append(req.post_data_json or {})

    page.on("request", _on_request)
    return _on_request


def test_am8_busy_window_mode_card_deferred_and_restored(page, api):
    """忙窗点模式卡（am7 未覆盖）：排队补发 predict 后仍恢复首轮 original_query 与附件并执行。"""
    run = _run_id()
    tid_q, name_q = f"e2e-am-q-{run}", "慢模式队列工具子"
    tools = [
        {
            "id": tid_q, "name": name_q, "multi": True,
            "rows": [
                ("csv_file", "string", True, "-", "CSV 数据文件的路径"),
                ("model_type", "string", True, "-", "回归模型类型"),
            ],
        }
    ]
    session_ids: set[str] = set()
    created: list[str] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        csv_content = "col\nAM8_CSV_CONTENT\n"
        fids = _drop_files(page, [(f"am8-data-{run}.csv", csv_content)])
        query = f"E2EAM_MQ_{run} 我要用工具分析这份奶昔，模型用 random_forest"
        assert name_q not in query and tid_q not in query
        _send_text(page, query, session_ids, expected_file_ids=fids)

        mode_predict = page.get_by_role("button", name=re.compile(r"predict")).last
        mode_predict.wait_for(state="visible", timeout=20_000)
        # 确保点击发生在首轮标题总结的 isSending 忙窗内（模式卡按钮在忙窗内可点）。
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_disabled() and mode_predict.is_enabled(),
            timeout=10,
            description="模式卡处于忙窗且按钮可点击",
        )

        with page.expect_response(_is_chat_send, timeout=30_000) as info:
            mode_predict.click()
            # 本地先标已选择，真正请求在忙线解除后补发。
            page.get_by_text("已选择 predict", exact=True).first.wait_for(state="visible", timeout=5_000)
        resp = info.value
        assert resp.status == 200
        body = resp.request.post_data_json or {}
        _record_session(body, session_ids)
        assert body.get("content") == "predict", f"忙窗补发内容异常：{body.get('content')!r}"
        assert (body.get("attachments") or []) == [], f"补发模式选择不应带附件：{body.get('attachments')}"

        # 补发的 "predict" 仍要恢复首轮附件 csv_file 与原话 model_type=random_forest。
        _wait_agent_text(page, ["请确认执行工具"])
        _send_text(page, "确认", session_ids, expected_file_ids=[])
        kv = _receipt_kv(page, 1)
        assert kv.get("mode") == "predict" and kv.get("model_type") == "random_forest", kv
        csv_path = Path(kv["csv_file"]).resolve()
        assert csv_path.is_relative_to(_home_root())
        assert csv_path.is_file() and csv_path.read_text(encoding="utf-8") == csv_content
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am9_deferred_queue_dropped_on_new_session(page, api):
    """忙窗点卡入队后立刻「新建对话」：旧会话排队项不得发到新会话，也不得残留稍后偷发。"""
    run = _run_id()
    tools = _slow_pair_tools(run)
    name_j = tools[0]["name"]
    session_ids: set[str] = set()
    created: list[str] = []
    sent_after: list[dict] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        query = f"E2EAM_UX_SLOW_{run} 请用工具处理这组数据"
        _send_text(page, query, session_ids, expected_file_ids=[])

        btn_j = page.locator('[data-testid="chat-message-list"] button').filter(has_text=name_j).last
        btn_j.wait_for(state="visible", timeout=20_000)
        card_header = page.get_by_text("请确认要使用的工具", exact=True).first.locator("xpath=..")
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_disabled() and btn_j.is_enabled(),
            timeout=10,
            description="忙窗内候选卡按钮可点击",
        )
        _track_send_bodies(page, sent_after)

        btn_j.click()
        wait_until(lambda: "已选择" in card_header.inner_text(), timeout=5, description="点击后卡片本地已选择")
        assert page.get_by_test_id(S.chat_input).is_disabled(), (
            "点击后仍处于忙窗（请求尚未补发），否则无法测试切会话丢弃逻辑"
        )

        # 请求补发前立即点击「新建对话」（切换 sessionId 并清空消息）。
        page.get_by_test_id("chat-new-session").click()
        wait_until(lambda: page.locator('[data-role="user"]').count() == 0, timeout=10, description="新会话清空旧消息")

        # 等旧流 finally 完成（队列 flush 在同一同步段执行完），chat-input 恢复可用。
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_enabled(),
            timeout=15,
            description="旧流结束且队列冲刷逻辑执行完毕",
        )
        # 在新会话主动发一条正常消息，给任何残留队列项充分的连带触发机会。
        _send_text(page, "新会话探针消息", session_ids, expected_file_ids=[])
        _wait_agent_text(page, [f"E2E_REPLY_{run}"])
        wait_until(lambda: page.get_by_test_id(S.chat_input).is_enabled(), timeout=15, description="探针轮次完成")

        leaked = [b for b in sent_after if str(b.get("content", "")).startswith("我选择")]
        assert leaked == [], f"切到新会话后旧会话排队选择仍被发出：{leaked}"
        msg_text = page.get_by_test_id(S.chat_messages).inner_text()
        assert "新会话探针消息" in msg_text and name_j not in msg_text
        assert page.locator('[data-role="user"]').count() == 1, "新会话多出非本人输入的选择消息气泡"
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am10_stop_after_busy_enqueue_does_not_replay_send(page, api):
    """忙窗点卡排队后立刻点击「停止」：停止不得反向触发队列立即补发新一轮对话。"""
    run = _run_id()
    tools = _slow_pair_tools(run)
    name_j = tools[0]["name"]
    session_ids: set[str] = set()
    created: list[str] = []
    sent_after: list[dict] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        query = f"E2EAM_UX_SLOW_{run} 请用工具处理这组数据"
        _send_text(page, query, session_ids, expected_file_ids=[])

        btn_j = page.locator('[data-testid="chat-message-list"] button').filter(has_text=name_j).last
        btn_j.wait_for(state="visible", timeout=20_000)
        card_header = page.get_by_text("请确认要使用的工具", exact=True).first.locator("xpath=..")
        stop_btn = page.get_by_test_id(S.chat_stop)
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_disabled()
            and btn_j.is_enabled() and stop_btn.is_visible(),
            timeout=10,
            description="忙窗内候选卡与停止按钮均可见可用",
        )
        _track_send_bodies(page, sent_after)

        btn_j.click()
        wait_until(lambda: "已选择" in card_header.inner_text(), timeout=5, description="点击后卡片本地已选择")
        assert page.get_by_test_id(S.chat_input).is_disabled(), "点停止前请求应仍在队列未补发"

        with page.expect_response(
            lambda r: r.url.split("?", 1)[0].endswith("/api/chat/stop") and r.request.method == "POST",
            timeout=15_000,
        ) as stop_info:
            stop_btn.click()
        assert stop_info.value.status == 200, f"停止接口非 200：{stop_info.value.status}"

        # 等旧流中止后的 finally 与新开 SSE（若有）全部归于网络静默，不依赖固定 sleep。
        page.wait_for_load_state("networkidle", timeout=15_000)
        # 确认页面回到非发送态（chat-stop 消失或输入可用）且无后续请求继续发出。
        wait_until(
            lambda: not page.get_by_test_id(S.chat_stop).is_visible(),
            timeout=10,
            description="点击停止后 UI 保持非发送状态",
        )

        replayed = [b for b in sent_after if str(b.get("content", "")).startswith("我选择")]
        assert replayed == [], (
            "忙窗排队后点击「停止」，队列项未清空、被旧流 finally 立即冲刷，停止后自动重发了新对话："
            f"{replayed}"
        )
        assert page.locator('[data-role="user"]').count() == 1, "点击停止后对话里多出自动重发的用户消息气泡"
    finally:
        for sid in list(session_ids):
            api.post("/api/chat/stop", json_body={"session_id": sid})
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am11_stop_cancelled_card_not_stuck_selected(page, api):
    """忙窗点卡入队后被「停止」取消（未真正发送）时，卡片不得残留假「已选择」且禁用。

    停止取消队列后，卡片应恢复未作答可重新选择状态；随后真实点击卡片重新发选择，
    后端仍保留的 _pending_confirm 能正常消费并进入 csv_file 追问（端到端闭环）。
    """
    run = _run_id()
    tools = _slow_pair_tools(run)
    name_j = tools[0]["name"]
    session_ids: set[str] = set()
    created: list[str] = []
    sent_after: list[dict] = []
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        query = f"E2EAM_UX_SLOW_{run} 请用工具处理这组数据"
        _send_text(page, query, session_ids, expected_file_ids=[])

        btn_j = page.locator('[data-testid="chat-message-list"] button').filter(has_text=name_j).last
        btn_j.wait_for(state="visible", timeout=20_000)
        card_header = page.get_by_text("请确认要使用的工具", exact=True).first.locator("xpath=..")
        stop_btn = page.get_by_test_id(S.chat_stop)
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_disabled()
            and btn_j.is_enabled() and stop_btn.is_visible(),
            timeout=10,
            description="忙窗内候选卡与停止按钮均可用",
        )
        _track_send_bodies(page, sent_after)

        # 忙窗点卡：本地先标 selected，消息未发出即被停止取消。
        btn_j.click()
        wait_until(lambda: "已选择" in card_header.inner_text(), timeout=5, description="忙窗点击后卡片本地已选择")
        assert page.get_by_test_id(S.chat_input).is_disabled(), "点停止前排队请求尚未发出"

        with page.expect_response(
            lambda r: r.url.split("?", 1)[0].endswith("/api/chat/stop") and r.request.method == "POST",
            timeout=15_000,
        ) as stop_info:
            stop_btn.click()
        assert stop_info.value.status == 200

        page.wait_for_load_state("networkidle", timeout=15_000)
        wait_until(lambda: not stop_btn.is_visible(), timeout=10, description="停止后退出发送态")

        # 1) 停止后没有补发选择请求，也没有多出选择气泡。
        replayed = [b for b in sent_after if str(b.get("content", "")).startswith("我选择")]
        assert replayed == [], f"停止后仍补发了选择请求：{replayed}"
        assert page.locator('[data-role="user"]').count() == 1

        # 2) 被取消、从未送达后端的选择不得让卡片残留「已选择」且按钮禁用。
        header_after = card_header.inner_text()
        enabled_after = btn_j.is_enabled()
        assert "已选择" not in header_after and enabled_after, (
            "排队中的选择被停止取消（从未发给后端）后，卡片仍显示假「已选择」且按钮禁用，"
            "而后端 _pending_confirm 仍在等待选择：\n"
            f"  停止后卡片 header={header_after!r}, button_enabled={enabled_after}\n"
            "原因：handleSelect 在入队瞬间就 markCardSelected，而 stopMessage 只清队列/递增 stopEpoch，未回滚未发送卡片的 selected。"
        )

        # 3) 卡片恢复可点后真实点击，后端仍待选的 pending 能正常消费并追问 csv_file。
        _click_chat_action(page, btn_j, session_ids, f"我选择第1个工具：{name_j}")
        _wait_agent_text(page, ["csv_file"])
    finally:
        for sid in list(session_ids):
            api.post("/api/chat/stop", json_body={"session_id": sid})
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


# ── PR 审查回归：auto 策略确认幂等、忙窗去重、会话切换作废、确认门重试卡 ──

def _register_amx(api, specs: list[dict], into_workspace: bool) -> list[str]:
    """注册 tags=['AMX'] 的隔离临时工具（避免默认 E2EAM tag 被关键词匹配误命中）。"""
    created: list[str] = []
    for item in specs:
        tid, name = item["id"], item["name"]
        resp = api.post(
            "/api/tool/register",
            json_body={
                "specMd": _tool_spec(name, item["rows"], item["multi"]),
                "code": _TOOL_CODE,
                "toolId": tid,
                "toolName": name,
                "version": "0.1.0",
                "tags": ["AMX"],
            },
        )
        assert resp.status == 200, f"注册 {tid} 失败：HTTP {resp.status} {resp.text[:300]}"
        if into_workspace:
            ws = api.post(
                "/api/tool/workspace",
                json_body={"id": tid, "name": name, "tags": ["AMX"]},
            )
            assert ws.status == 200, f"加入工具空间失败 {tid}：{ws.text[:300]}"
        created.append(tid)
    return created


def _set_policy(page, policy: str) -> None:
    page.get_by_test_id("chat-confirm-policy").select_option(policy)
    assert page.get_by_test_id("chat-confirm-policy").input_value() == policy


def _restore_manual(page, api, session_ids, created) -> None:
    _set_policy(page, "manual")
    for sid in list(session_ids):
        api.post("/api/chat/stop", json_body={"session_id": sid})
    _cleanup(api, created, session_ids)


def test_am12_auto_workspace_exec_no_required_runs_once(page, api):
    """审查阻塞 #1：auto 策略下无必填参数 workspace-exec 只自动确认 1 次、只执行 1 次、不循环。"""
    run = _run_id()
    row = [("note", "string", False, "-", "可选备注")]
    tools = [{"id": f"e2e-am-auto0-{run}", "name": "AutoNoArgBench", "multi": False, "rows": row}]
    session_ids: set[str] = set()
    created: list[str] = []
    sent: list[dict] = []
    listener = _track_send_bodies(page, sent)
    try:
        created = _register_amx(api, tools, True)
        _open_fresh_chat(page)
        _set_policy(page, "auto")

        query = f"E2EAM_AUTO0_{run}"
        _send_text(page, query, session_ids, expected_file_ids=[])
        wait_until(
            lambda: "E2E_AM_RECEIPT" in page.get_by_test_id(S.chat_messages).inner_text(),
            timeout=30,
            description="auto 下首次工具执行结果出现",
        )
        # 固定观察窗：若存在重复确认/自循环，这里会累积大量额外 /send 与重复执行。
        page.wait_for_timeout(4000)

        extra = [b for b in sent if b.get("content") != query]
        assert len(extra) == 1, (
            f"auto 策略下无必填参数工具应恰好 1 条自动确认（共 2 次 /send），实际额外发出 {len(extra)} 条："
            f"{[b.get('content') for b in extra[:12]]}"
        )
        assert str(extra[0].get("content")) in ("确认", f"我选择第1个工具：{tools[0]['name']}")
        assert len(sent) == 2, f"auto 下 /send 总数应为 2，实际 {len(sent)}"
    finally:
        page.remove_listener("request", listener)
        _restore_manual(page, api, session_ids, created)


def test_am13_auto_workspace_exec_csv_no_ghost_params(page, api):
    """审查阻塞 #1 衍生：auto 下带必填 csv_file 工具执行 1 次后不得进入幽灵参数收集吞用户下一句。"""
    run = _run_id()
    row = [("csv_file", "string", True, "-", "CSV 数据文件的路径")]
    tools = [{"id": f"e2e-am-auto1-{run}", "name": "AutoCsvBench", "multi": False, "rows": row}]
    session_ids: set[str] = set()
    created: list[str] = []
    sent: list[dict] = []
    listener = _track_send_bodies(page, sent)
    try:
        created = _register_amx(api, tools, True)
        _open_fresh_chat(page)
        fids = _drop_files(page, [(f"am13-{run}.csv", "x,y\n1,2\n")])
        _set_policy(page, "auto")

        query = f"E2EAM_AUTO1_{run}"
        _send_text(page, query, session_ids, expected_file_ids=fids)
        wait_until(
            lambda: "E2E_AM_RECEIPT" in page.get_by_test_id(S.chat_messages).inner_text(),
            timeout=30,
            description="auto 下文件工具首次执行结果出现",
        )
        page.wait_for_timeout(3500)

        extra = [b for b in sent if b.get("content") != query]
        assert len(extra) == 1, f"auto 下必填工具不应收到重复确认，额外 {len(extra)} 条：{extra[:8]}"
        msgs_text = page.get_by_test_id(S.chat_messages).inner_text()
        assert "请提供" not in msgs_text, f"执行成功后出现幽灵参数追问：\n{msgs_text[-600:]}"

        _set_policy(page, "manual")
        probe = f"FREECHAT_{run}"
        _send_text(page, probe, session_ids, expected_file_ids=[])
        _wait_agent_text(page, [f"E2E_REPLY_{run}"], not_contains=["请提供"], timeout=30)
    finally:
        page.remove_listener("request", listener)
        _restore_manual(page, api, session_ids, created)


def test_am14_workspace_exec_manual_retry_new_card_and_buttons(page, api):
    """审查非阻塞 #4：manual 下确认门未识别回复后重发同 op_id 确认卡，带确认/取消按钮可闭环。"""
    run = _run_id()
    row = [("csv_file", "string", True, "-", "CSV 数据文件的路径")]
    tools = [{"id": f"e2e-am-wx-{run}", "name": "ManualExecBench", "multi": False, "rows": row}]
    session_ids: set[str] = set()
    created: list[str] = []
    try:
        created = _register_amx(api, tools, True)
        _open_fresh_chat(page)
        fids = _drop_files(page, [(f"am14-{run}.csv", "k\n1\n")])
        query = f"E2EAM_WX_{run}"
        _send_text(page, query, session_ids, expected_file_ids=fids)
        _wait_agent_text(page, ["请确认执行工具"])

        cancel_btns = page.get_by_role("button", name="取消", exact=True)
        confirm_btns = page.get_by_role("button", name="确认执行", exact=True)
        assert cancel_btns.count() == 1 and confirm_btns.count() == 1, "执行确认卡应有确认执行与取消按钮"
        assert cancel_btns.first.is_enabled()

        _send_text(page, "再想想", session_ids, expected_file_ids=[])
        _wait_agent_text(page, ["请在确认卡上回复「确认」执行，或「取消」放弃。"])
        assert cancel_btns.count() == 2, f"未识别重试应补发一张确认卡：取消按钮数 {cancel_btns.count()}"
        assert cancel_btns.first.is_disabled(), "旧确认卡应保持禁用"
        assert cancel_btns.last.is_enabled() and confirm_btns.last.is_enabled(), "新补发确认卡按钮应可点"

        _click_chat_action(page, cancel_btns.last, session_ids, "取消")
        _wait_agent_text(page, ["已取消本次工具执行"])
        assert "E2E_AM_RECEIPT" not in page.get_by_test_id(S.chat_messages).inner_text(), "取消后不应执行工具"
    finally:
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am15_add_workspace_tool_busy_multi_click_deduped(page, api):
    """审查功能回归 #1：忙窗内连点两个不同加入工具空间按钮，相同原需求最多补发 1 次。"""
    run = _run_id()
    row = [("note", "string", False, "-", "可选备注")]
    anchor = [{"id": f"e2e-am-anchor-{run}", "name": "AnchorBenchZero", "multi": False, "rows": row}]
    repo_tools = [
        {"id": f"e2e-am-add1-{run}", "name": "外部仓库工具甲", "multi": False, "rows": row},
        {"id": f"e2e-am-add2-{run}", "name": "外部仓库工具乙", "multi": False, "rows": row},
    ]
    session_ids: set[str] = set()
    created: list[str] = []
    sent: list[dict] = []
    listener = _track_send_bodies(page, sent)
    try:
        anchor_ids = _register_amx(api, anchor, True)
        outside_ids = _register_amx(api, repo_tools, False)
        created = anchor_ids + outside_ids
        _open_fresh_chat(page)

        query = f"E2EAM_ADDWS_{run}"
        _send_text(page, query, session_ids, expected_file_ids=[])

        b1 = page.get_by_role("button").filter(has_text=repo_tools[0]["name"]).last
        b2 = page.get_by_role("button").filter(has_text=repo_tools[1]["name"]).last
        b1.wait_for(state="visible", timeout=20_000)
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_disabled() and b1.is_enabled() and b2.is_enabled(),
            timeout=10,
            description="加入工具空间卡在忙窗内两个按钮均可点",
        )
        b1.click()
        b2.click()

        # 等旧流忙窗结束，再留足窗口让旧版可能的第 2 次补发落地。
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_enabled(),
            timeout=20,
            description="首轮忙窗结束输入框恢复",
        )
        page.wait_for_timeout(3000)

        same_req = [b for b in sent if b.get("content") == query]
        assert len(same_req) == 2, (
            f"原需求应仅首轮 1 次 + 忙窗去重后最多补发 1 次（共 2 次 /send），实际发出 {len(same_req)} 次："
            f"{len(same_req)}"
        )
    finally:
        page.remove_listener("request", listener)
        for sid in list(session_ids):
            api.post("/api/chat/stop", json_body={"session_id": sid})
        _cleanup(api, created or [t["id"] for t in (anchor + repo_tools)], session_ids)


def test_am16_switch_away_and_back_does_not_replay_deferred(page, api):
    """审查非阻塞 #1：忙窗入队后切走会话 B 再切回原会话 A，旧流结束不得复活补发旧选择。"""
    run = _run_id()
    tools = _slow_pair_tools(run)
    name_j = tools[0]["name"]
    session_ids: set[str] = set()
    created: list[str] = []
    sent_after: list[dict] = []
    listener = None
    try:
        created = _register_tools(api, tools)
        _open_fresh_chat(page)

        # 先造一个已落库的历史会话 B，供 switchSession 切过去再切回。
        body_b = _send_text(page, f"SESSB_{run}", session_ids, expected_file_ids=[])
        sid_b = body_b["sessionId"]
        _wait_agent_text(page, [f"E2E_REPLY_{run}"])
        wait_until(lambda: page.get_by_test_id(S.chat_input).is_enabled(), timeout=15)

        new_btn = page.get_by_test_id("chat-new-session")
        new_btn.click()
        wait_until(lambda: page.locator('[data-role="user"]').count() == 0, timeout=10)
        policy = page.get_by_test_id("chat-confirm-policy")
        policy.select_option("manual")

        body_a = _send_text(page, f"E2EAM_UX_SLOW_{run}", session_ids, expected_file_ids=[])
        sid_a = body_a["sessionId"]
        btn_j = page.locator('[data-testid="chat-message-list"] button').filter(has_text=name_j).last
        btn_j.wait_for(state="visible", timeout=20_000)
        wait_until(
            lambda: page.get_by_test_id(S.chat_input).is_disabled() and btn_j.is_enabled(),
            timeout=10,
            description="A 会话忙窗内候选卡可点",
        )
        btn_j.click()
        wait_until(lambda: "已选择" in page.locator('[data-role="agent"]').last.inner_text(), timeout=5)
        assert page.get_by_test_id(S.chat_input).is_disabled(), "点切换前请求仍在忙窗队列里"

        listener = _track_send_bodies(page, sent_after)
        # A -> B -> A：在旧慢标题流尚未结束时切回原会话 A。
        page.evaluate(
            """async ({ sidB, sidA }) => {
                const mod = await import('/src/stores/chat-store.ts');
                await mod.useChatStore.getState().switchSession(sidB);
                await mod.useChatStore.getState().switchSession(sidA);
            }""",
            {"sidB": sid_b, "sidA": sid_a},
        )
        # 等超过慢标题 2s 窗口，让旧流 finally 完全跑完（若有复活补发会在此时出现）。
        page.wait_for_timeout(3500)

        replayed = [b for b in sent_after if str(b.get("content", "")).startswith("我选择")]
        assert replayed == [], f"切回原会话后旧排队选择复活补发：{replayed}"
        assert page.locator('[data-role="user"]').count() == 1, "切回 A 后不应多出重发的用户消息"
    finally:
        if listener is not None:
            page.remove_listener("request", listener)
        for sid in list(session_ids):
            api.post("/api/chat/stop", json_body={"session_id": sid})
        _cleanup(api, created or [t["id"] for t in tools], session_ids)


def test_am17_auto_policy_manual_double_trigger_runs_once(page, api):
    """审查功能回归 #1 衍生：auto 流中手动重复触发确认（同 tick 调两次）与自动确认并存也只发 1 次确认。"""
    run = _run_id()
    row = [("note", "string", False, "-", "可选备注")]
    tools = [{"id": f"e2e-am-auto0-{run}", "name": "AutoManualBench", "multi": False, "rows": row}]
    session_ids: set[str] = set()
    created: list[str] = []
    sent: list[dict] = []
    listener = _track_send_bodies(page, sent)
    try:
        created = _register_amx(api, tools, True)
        _open_fresh_chat(page)
        _set_policy(page, "auto")

        query = f"E2EAM_AUTO0_{run}"
        _send_text(page, query, session_ids, expected_file_ids=[])
        # 卡片出现后立刻手动连调两次 resolveWorkspaceExecOp（与流结束 autoConfirmQueue 并存）。
        btn = page.get_by_role("button", name="确认执行", exact=True).last
        btn.wait_for(state="visible", timeout=20_000)
        page.evaluate(
            """async () => {
                const mod = await import('/src/stores/chat-store.ts');
                const st = mod.useChatStore.getState();
                const m = st.messages.find(m => m.cards?.some(c => c.data?.kind === 'workspace-exec'));
                if (!m) throw new Error('workspace-exec card not found');
                const c = m.cards.find(c => c.data?.kind === 'workspace-exec');
                void st.resolveWorkspaceExecOp(m.id, c.id, 'confirm');
                void st.resolveWorkspaceExecOp(m.id, c.id, 'confirm');
            }"""
        )

        wait_until(
            lambda: "E2E_AM_RECEIPT" in page.get_by_test_id(S.chat_messages).inner_text(),
            timeout=30,
            description="工具执行结果出现",
        )
        page.wait_for_timeout(3500)

        extra = [b for b in sent if b.get("content") != query]
        assert len(extra) == 1, f"手动重复+auto 并存应只发 1 次确认，实际 {len(extra)} 次：{extra}"
        assert extra[0].get("content") == "确认", f"确认请求应发送明确确认词「确认」，实际 {extra[0].get('content')!r}"
    finally:
        page.remove_listener("request", listener)
        _restore_manual(page, api, session_ids, created)


def test_am18_cancel_syncs_platform_card_and_stale_confirm_sends_no_request(page, api):
    """第 2 轮审查回归 #2（前端链）：platform_op_update 实时取消旧卡；旧卡在网关已取消后确认也绝不重发原话。"""
    _open_fresh_chat(page)
    sid = f"e2e-r2-{ _run_id() }".replace(" ", "")
    original = "广州明天天气怎么样"
    agents_resp = api.get("/api/agent/list")
    agents_body = agents_resp.json()
    agent_list = agents_body if isinstance(agents_body, list) else (agents_body.get("agents") or [])
    assert agent_list, "环境内应有至少一个已注册 Agent 供创建 start_agent 待确认单"
    agent_id = agent_list[0]["id"]

    # 真实网关造 start_agent 待确认单（写操作只生成 pending，不会启动进程）。
    # 两个单子用不同 sessionId，避免 confirm.create 的「同会话新 pending 顶替旧 pending」互相置 superseded。
    r1 = api.post("/api/chat/platform-call", json_body={
        "tool": "start_agent", "args": {"agent_id": agent_id}, "session_id": sid})
    assert r1.status == 200 and r1.json().get("status") == "pending", r1.text[:300]
    op1 = r1.json()["confirm"]

    sid_b = f"{sid}-b"
    rb = api.post("/api/chat/platform-call", json_body={
        "tool": "start_agent", "args": {"agent_id": agent_id}, "session_id": sid_b})
    assert rb.status == 200 and rb.json().get("status") == "pending"
    op_b = rb.json()["confirm"]

    def _card_for(op: dict) -> dict:
        return {
            "id": op["op_id"], "type": "platform-confirm",
            "title": "请确认平台操作", "summary": op.get("summary", ""),
            "data": {**op, "tool": "start_agent", "status": "pending", "request": original},
        }

    page.evaluate(
        """({ sid, cards }) => {
            return import('/src/stores/chat-store.ts').then((mod) => {
                mod.useChatStore.setState({
                    sessionId: sid,
                    isSending: false,
                    messages: [{
                        id: 'msg-exec-pending', role: 'agent', content: '需要先确认启动',
                        timestamp: new Date().toISOString(), cards,
                    }],
                });
            });
        }""",
        {"sid": sid, "cards": [_card_for(op1)]},
    )

    # 拦截本轮 /api/chat/send：像真实后端一样先在网关取消 op1，再推 platform_op_update + content + done SSE。
    sse_chunks = []
    def _fake_cancel_turn(route):
        cancel_r = api.post("/api/chat/platform-call/cancel", json_body={
            "opId": op1["op_id"], "sessionId": sid})
        assert cancel_r.status == 200 and cancel_r.json().get("status") == "ok", cancel_r.text[:200]
        body = (
            f'event: platform_op_update\r\ndata: {{"op_id": "{op1["op_id"]}", "status": "cancelled"}}\r\n\r\n'
            'event: content\r\ndata: {"text": "已取消对该 Agent 的任务派发。还需要我做什么？"}\r\n\r\n'
            'event: done\r\ndata: {"messageId": "m-r2-cancel"}\r\n\r\n'
        )
        sse_chunks.append(body)
        route.fulfill(status=200, headers={"Content-Type": "text/event-stream"}, body=body)

    page.route("**/api/chat/send", _fake_cancel_turn)
    try:
        page.get_by_test_id(S.chat_input).fill("取消")
        page.get_by_test_id(S.chat_send).click()
        _wait_agent_text(page, ["已取消对该 Agent 的任务派发"])
        assert sse_chunks, "应消费了 platform_op_update SSE 事件"

        # 当前页面旧卡立即变「已取消」徽标、隐藏确认按钮
        assert page.get_by_text("已取消", exact=True).count() >= 1
        assert page.get_by_role("button", name="确认执行", exact=True).count() == 0, (
            "已取消的旧 platform-confirm 卡不应再显示可点的「确认执行」按钮"
        )

        # Part 2：模拟极端情况下前端事件未达（旧卡仍是 pending 被程序/用户触发），网关已取消 → confirm 被拒且绝不重发原话。
        sent_bodies: list[dict] = []
        page.unroute("**/api/chat/send", _fake_cancel_turn)

        def _track_late(route):
            req = route.request
            if req.method == "POST":
                sent_bodies.append(req.post_data_json or {})
            route.fulfill(
                status=200, headers={"Content-Type": "text/event-stream"},
                body=('event: content\r\ndata: {"text":"回执已知悉"}\r\n\r\n'
                      'event: done\r\ndata: {"messageId":"x"}\r\n\r\n'))

        page.route("**/api/chat/send", _track_late)
        page.evaluate(
            """({ sid, card }) => {
                return import('/src/stores/chat-store.ts').then((mod) => {
                    mod.useChatStore.setState({
                        sessionId: sid,
                        messages: [{
                            id: 'msg-stale-card', role: 'agent', content: '旧卡',
                            timestamp: new Date().toISOString(), cards: [card],
                        }],
                    });
                });
            }""",
            {"sid": sid_b, "card": _card_for(op_b)},
        )
        # 在网关把 op_b 取消（模拟别处已取消），但本地卡仍 pending
        api.post("/api/chat/platform-call/cancel", json_body={"opId": op_b["op_id"], "sessionId": sid_b})
        page.evaluate(
            """async () => {
                const mod = await import('/src/stores/chat-store.ts');
                const st = mod.useChatStore.getState();
                await st.resolvePlatformOp('msg-stale-card', st.messages[0].cards[0].id, 'confirm');
            }"""
        )
        # 允许既有「失败回执解读」隐藏轮（kind=platform_receipt，非用户原话），但绝不能把被取消的原话/普通用户消息发出
        user_like = [b for b in sent_bodies if b.get("kind") != "platform_receipt"]
        assert user_like == [], f"已取消网关单被确认失败后竟重发了原话/用户消息：{user_like}"
        assert all(original not in str(b.get("content", "")) for b in sent_bodies)
        assert page.locator('[data-role="user"]').count() == 0, "不应多出携带被取消原话的用户气泡"
        status_after = page.evaluate(
            """() => import('/src/stores/chat-store.ts').then((mod) =>
                mod.useChatStore.getState().messages[0].cards[0].data.status)"""
        )
        assert status_after == "cancelled", f"网关已取消的 op 确认被拒后卡片应标为 cancelled，实际 {status_after}"
    finally:
        page.unroute("**/api/chat/send")


def test_am19_switch_session_500_does_not_stick_is_sending(page, api):
    """第 2 轮审查回归 #3：switchSession 拉取 500 且旧流在 fetch 期间结束时，isSending 不永久卡 true。"""
    _open_fresh_chat(page)
    out = page.evaluate(
        """async () => {
            const mod = await import('/src/stores/chat-store.ts');
            const st = mod.useChatStore;
            const origFetch = window.fetch;
            let sendCalls = 0;
            window.fetch = (input, init) => {
                const url = typeof input === 'string' ? input : (input.url || '');
                if (url.includes('/api/chat/sessions/sess-fail-500')) {
                    // fetch 在 150ms 后返回 500，旧流在更早（约 40ms 流响应到达 + 消费）结束
                    return new Promise(r => setTimeout(() => r(new Response('{}', { status: 500 })), 150));
                }
                if (url.endsWith('/api/chat/send')) {
                    sendCalls++;
                    const sse = 'event: content\\r\\ndata: {"text":"ok"}\\r\\n\\r\\nevent: done\\r\\ndata: {"messageId":"m1"}\\r\\n\\r\\n';
                    return new Promise(r => setTimeout(() => r(new Response(sse, {
                        status: 200, headers: { 'Content-Type': 'text/event-stream' },
                    })), 30));
                }
                return origFetch(input, init);
            };
            try {
                st.setState({ isSending: false, messages: [] });
                const pSend = st.getState().sendMessage({ content: '首轮旧流', attachments: [] });
                const isBusyAtStart = st.getState().isSending;
                await new Promise(r => setTimeout(r, 5));
                const pSwitch = st.getState().switchSession('sess-fail-500');
                await Promise.all([pSend, pSwitch]);
                await new Promise(r => setTimeout(r, 100));
                const busyAfterAll = st.getState().isSending;
                // 之后点卡片/直发消息必须真正发出 /api/chat/send，而不是压在队列里
                await st.getState().sendDirectMessage('恢复后的直发消息');
                await new Promise(r => setTimeout(r, 200));
                return { isBusyAtStart, busyAfterAll, sendCalls };
            } finally {
                window.fetch = origFetch;
                st.setState({ isSending: false });
            }
        }"""
    )
    assert out["isBusyAtStart"] is True
    assert out["busyAfterAll"] is False, f"switchSession 500 失败后 isSending 卡死在 true：{out}"
    assert out["sendCalls"] == 2, f"恢复后的直发被卡在队列未发出（/send 次数应为 2）：{out}"


def test_am20_card_cancel_cleans_pending_silently(page, api):
    """第 3 轮修复配套（镜像闭环前端链）：点 start_agent 确认卡「取消」→ 网关取消 + 静默隐藏清理请求，零气泡。"""
    _open_fresh_chat(page)
    run = _run_id()
    sid = f"e2e-am20-{run}"
    agents_resp = api.get("/api/agent/list")
    agents_body = agents_resp.json()
    agent_list = agents_body if isinstance(agents_body, list) else (agents_body.get("agents") or [])
    agent_id = agent_list[0]["id"]

    r = api.post("/api/chat/platform-call", json_body={
        "tool": "start_agent", "args": {"agent_id": agent_id}, "session_id": sid})
    assert r.status == 200 and r.json().get("status") == "pending", r.text[:300]
    op = r.json()["confirm"]
    card = {
        "id": op["op_id"], "type": "platform-confirm",
        "title": "请确认平台操作", "summary": op.get("summary", ""),
        "data": {**op, "tool": "start_agent", "status": "pending", "request": "广州明天天气怎么样"},
    }
    page.evaluate(
        """({ sid, card }) => import('/src/stores/chat-store.ts').then((mod) => {
            mod.useChatStore.setState({
                sessionId: sid, isSending: false,
                messages: [{
                    id: 'msg-am20', role: 'agent', content: '待启动',
                    timestamp: new Date().toISOString(), cards: [card],
                }],
            });
        })""",
        {"sid": sid, "card": card},
    )

    sent_bodies: list[dict] = []

    def _handle_send(route):
        sent_bodies.append(route.request.post_data_json or {})
        route.fulfill(status=200, headers={"Content-Type": "text/event-stream"},
                      body='event: done\r\ndata: {"messageId":"m-silent"}\r\n\r\n')

    page.route("**/api/chat/send", _handle_send)
    try:
        with page.expect_response(
            lambda resp: resp.url.split("?", 1)[0].endswith("/api/chat/platform-call/cancel")
            and resp.request.method == "POST",
            timeout=15_000,
        ) as cancel_info:
            page.get_by_role("button", name="取消", exact=True).click()
        assert cancel_info.value.status == 200
        assert cancel_info.value.json().get("status") == "ok"

        wait_until(lambda: len(sent_bodies) >= 1, timeout=5,
                   description="卡片取消后发出静默清理隐藏请求")
        page.wait_for_load_state("networkidle", timeout=10)

        assert len(sent_bodies) == 1, f"取消应只发一条静默清理请求，实际 {len(sent_bodies)} 条：{sent_bodies}"
        b = sent_bodies[0]
        assert b.get("kind") == "platform_receipt", f"清理请求应为 platform_receipt 隐藏轮：{b}"
        assert (b.get("receipt") or {}).get("tool") == "cancel_agent_pending", f"清理类型不符：{b}"
        assert (b.get("receipt") or {}).get("op_id") == op["op_id"], f"清理 op_id 不匹配：{b}"
        assert page.get_by_text("已取消", exact=True).count() >= 1
        assert page.get_by_role("button", name="确认执行", exact=True).count() == 0
        assert page.locator('[data-role="user"]').count() == 0, "静默清理不应产生用户气泡"
        assert page.locator('[data-role="agent"]').count() == 1, "静默清理不应新增助手气泡"
    finally:
        page.unroute("**/api/chat/send")
