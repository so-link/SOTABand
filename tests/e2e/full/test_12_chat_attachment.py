"""聊天附件：拖拽上传 → 附件引用 → 发送 → 假 LLM 回复。"""

from __future__ import annotations

import os

import pytest

from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e


def test_drop_attachment_upload_and_send(page, api):
    try:
        _run_drop_attachment_upload_and_send(page)
    finally:
        # 本用例生成的历史附件缺少前端 key 兜底（远端已知问题），
        # 清掉本次会话，避免后续用例加载历史时被 React key 警告污染。
        sessions = api.get("/api/chat/sessions", params={"limit": 1})
        if sessions.status == 200:
            body = sessions.json() or {}
            latest = (body.get("sessions") or [{}])[0]
            session_id = latest.get("session_id") or latest.get("id")
            if session_id:
                api.get(f"/api/chat/sessions/{session_id}")
                api.delete(f"/api/chat/sessions/{session_id}")


def _run_drop_attachment_upload_and_send(page):
    page.locator('[data-view="chat"]').click()
    page.get_by_test_id(S.chat_input).wait_for(state="visible", timeout=20_000)
    new_session = page.get_by_test_id("chat-new-session")
    if new_session.count() > 0:
        new_session.click()

    with page.expect_response(
        lambda response: response.url.endswith("/api/file/upload")
        and response.request.method == "POST",
        timeout=30_000,
    ) as response_info:
        page.evaluate(
            """() => {
                const dt = new DataTransfer();
                dt.items.add(new File(
                    ['# E2E 聊天附件\\n\\n唯一标记：E2E_CHAT_ATTACHMENT'],
                    'e2e-chat.md',
                    { type: 'text/markdown' },
                ));
                const view = document.querySelector('[data-testid="chat-view"]');
                if (!view) throw new Error('chat-view missing');
                view.dispatchEvent(new DragEvent('drop', {
                    bubbles: true,
                    cancelable: true,
                    dataTransfer: dt,
                }));
            }"""
        )
    assert response_info.value.status == 200

    page.get_by_text("e2e-chat.md").first.wait_for(state="visible", timeout=20_000)
    page.get_by_test_id(S.chat_input).fill("请阅读附件并回复")
    page.get_by_test_id(S.chat_send).click()

    expected = f"E2E_REPLY_{os.environ.get('E2E_RUN_ID', 'local')}"
    wait_until(
        lambda: expected in page.get_by_test_id(S.chat_messages).inner_text(),
        timeout=40,
        description="附件消息应得到假 LLM 回复",
    )
    messages = page.get_by_test_id(S.chat_messages).inner_text()
    assert "请阅读附件并回复" in messages
    assert "e2e-chat.md" in messages
