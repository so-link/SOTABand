"""在线工具库分页回归。模拟 Hub 的发布与下架时间，不改动共享站点的数据。"""

from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import api_call

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize(("remaining", "query"), [(24, "工具"), (0, ""), (0, "工具"), (25, "工具")])
def test_return_from_release_to_changed_catalog(page_factory, request, remaining, query):
    # 单用户工作台可直接浏览，多用户部署则沿用测试套件的登录账号。
    token = "" if api_call("/api/auth/me").get("authenticated") else request.getfixturevalue("token")
    page = page_factory(token)
    total = 25
    requests = []
    old_release = str(UUID(int=100))
    attachment = b"online-market-download-fixture"

    def tool(number):
        release = {
            "fileName": "fixture.zip", "notes": "", "dependencies": "", "minAppVersion": None,
            "size": len(attachment), "sha256": "",
        }
        return {
            "id": str(UUID(int=number)), "title": f"工具 {number}", "summary": "分页测试",
            "description": "查看旧版本", "author": {"name": "QA"}, "tags": [], "license": "MIT",
            "releases": [
                {**release, "id": str(UUID(int=101)), "version": "2.0"},
                {**release, "id": old_release, "version": "1.0"},
            ],
        }

    def market_reply(route):
        url = urlsplit(route.request.url)
        if url.path.endswith("/tools"):
            params = parse_qs(url.query)
            number = int(params["page"][0])
            requests.append((number, params.get("q", [""])[0]))
            first = (number - 1) * 24 + 1
            items = [tool(i) for i in range(first, min(total, number * 24) + 1)]
            route.fulfill(json={"site": "https://hub.example", "total": total, "page": number,
                                "pages": (total + 23) // 24, "items": items})
        elif url.path == f"/api/market/releases/{old_release}/download":
            route.fulfill(json={"url": "https://hub.example/fixture.zip"})
        elif url.path == "/api/market/tools/" + tool(25)["id"]:
            route.fulfill(json=tool(25))
        else:
            route.fulfill(status=404)

    page.route("**/api/market/**", market_reply)
    page.route("https://hub.example/fixture.zip", lambda route: route.fulfill(
        headers={"Content-Disposition": 'attachment; filename="fixture.zip"'}, body=attachment))
    page.get_by_test_id("left-tab-resources").click()
    page.get_by_title("查看全部可用工具", exact=True).click()
    page.get_by_role("button", name="在线工具库", exact=True).click()
    upload = page.get_by_role("link", name="到共享站上传")
    expect(upload).to_have_attribute("href", "https://hub.example/publish")
    expect(upload).to_have_attribute("target", "_blank")
    search = page.get_by_label("搜索在线工具")
    if query:
        search.fill(query)
        search.press("Enter")
    page.get_by_role("button", name="下一页").click()
    page.get_by_role("button", name="工具 25", exact=False).click()
    expect(page.get_by_role("heading", name="工具 25")).to_be_visible()
    if remaining == 24:
        with page.expect_download() as event:
            # 点击第二项历史版本；若错误地领取最新版链接，Hub 替身会返回 404。
            page.get_by_role("button", name="下载此版本").nth(1).click()
        assert event.value.suggested_filename == "fixture.zip"
        assert event.value.path().read_bytes() == attachment

    # 用户在详情中停留时目录发生变化；仅在原页越界时补发一次末页请求。
    total = remaining
    requests.clear()
    page.get_by_role("button", name="返回工具列表").click()
    expect(page.get_by_text(f"共 {remaining} 个工具", exact=True)).to_be_visible()
    expect(search).to_have_value(query)
    if remaining:
        expect(page.get_by_role("button", name=f"工具 {remaining}", exact=False)).to_be_visible()
    else:
        empty = "没有找到匹配的工具" if query else "共享站点还没有已发布的工具"
        expect(page.get_by_text(empty)).to_be_visible()
    assert requests == ([(2, query)] if remaining == 25 else [(2, query), (1, query)])
