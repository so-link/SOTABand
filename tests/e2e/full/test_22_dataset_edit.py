"""数据集对象增删（编辑）：接口契约与页面穿透。

覆盖工作区新增的：
- ``POST /api/data/{dataset_id}/files``：上传文件/文件夹到平台托管的数据集目录；
- ``DELETE /api/data/{dataset_id}/files``：物理删除数据集内文件/目录树；
- 浏览器中「添加对象 / 只读提示 / 重复上传错误 / 删除二次确认」的真实消费。

临时数据集通过「上传批次 dataset_<数字> + register」创建，只落在本次
临时 SOTABAND_HOME 的用户目录；``finally`` 删除数据集与上传文件。
"""

from __future__ import annotations

import time
from uuid import uuid4

import pytest

from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e


def _create_editable_dataset(api, tag: str) -> tuple[str, str]:
    """创建平台托管目录（uploads/dataset_<数字>）下的临时数据集。"""
    suffix = f"{tag}_{uuid4().hex[:8]}"
    dataset_id = f"e2e_edit_{suffix}"
    subdir = f"dataset_{time.time_ns()}"
    uploaded = api.post(
        "/api/file/upload",
        data={"subdir": subdir},
        files={"file": ("seed.txt", b"seed content\n", "text/plain")},
    )
    assert uploaded.status == 200, uploaded.text
    payload = uploaded.json() or {}
    file_id = str(payload.get("fileId") or "")
    assert file_id, payload

    spec = """# E2E 编辑数据集

## 数据格式
| 文件 | 格式 | 大小 | 说明 |
| --- | --- | --- | --- |
| seed.txt | txt | 13 B | 种子文件 |
"""
    registered = api.post(
        "/api/data/register",
        json_body={
            "specMd": spec,
            "datasetId": dataset_id,
            "datasetName": f"E2E 编辑数据集 {suffix}",
            "sourceFiles": [],
            "sourceFileIds": [file_id],
            "fileCount": 1,
            "totalSize": len(b"seed content\n"),
            "formats": ["txt"],
            "tags": ["E2E"],
        },
    )
    assert registered.status == 200, registered.text
    return dataset_id, file_id


def _cleanup(api, dataset_id: str, file_id: str) -> None:
    if dataset_id:
        api.delete(f"/api/data/{dataset_id}")
    if file_id:
        api.delete(f"/api/file/{file_id}")


def _open_dataset(page, dataset_id: str):
    """切到对话再点数据集，确保会触发一次新的 preview 请求。"""
    chat_tab = page.locator(S.view_tab("chat"))
    if chat_tab.count() > 0:
        chat_tab.first.click()
    page.get_by_test_id(S.left_tab_resources).click()
    row = page.get_by_test_id(S.resource_row("data", dataset_id))
    row.wait_for(state="visible", timeout=15_000)
    with page.expect_response(
        lambda r: r.url.endswith(f"/api/data/{dataset_id}/preview")
        and r.request.method == "GET",
        timeout=20_000,
    ) as info:
        row.click()
    page.get_by_test_id(S.data_preview_root).wait_for(state="visible", timeout=15_000)
    return info.value


def test_dataset_files_edit_api_contract(api, fixtures):
    dataset_id, file_id = _create_editable_dataset(api, "api")
    try:
        preview = api.get(f"/api/data/{dataset_id}/preview")
        assert preview.status == 200, preview.text
        body = preview.json()
        assert body["editable"] is True, body.get("editable_reason")
        assert body["editable_reason"] == ""
        assert [item["path"] for item in body["files"]] == ["seed.txt"]

        added = api.post(
            f"/api/data/{dataset_id}/files",
            data={"rel_paths": ["", "notes/nested.md"]},
            files=[
                ("files", ("added.csv", b"name,value\nAlpha,1\n", "text/csv")),
                ("files", ("nested.md", b"# nested\n", "text/markdown")),
            ],
        )
        assert added.status == 200, added.text
        added_payload = added.json()
        paths = sorted(item["path"].replace("\\", "/") for item in added_payload["files"])
        assert paths == ["added.csv", "notes/nested.md", "seed.txt"], paths
        assert added_payload["dataset"]["file_count"] == 3
        assert set(added_payload["dataset"]["formats"]) >= {"csv", "md", "txt"}
        assert "## 数据集目录" in added_payload["spec_md"]
        assert "**文件数**: 3" in added_payload["spec_md"]

        duplicate = api.post(
            f"/api/data/{dataset_id}/files",
            files={"files": ("added.csv", b"dup", "text/csv")},
        )
        assert duplicate.status == 409, duplicate.text
        assert "同名对象" in str(duplicate.json().get("detail"))

        traversal_add = api.post(
            f"/api/data/{dataset_id}/files",
            data={"rel_paths": ["../escape.txt"]},
            files={"files": ("escape.txt", b"x", "text/plain")},
        )
        assert traversal_add.status == 400, traversal_add.text

        traversal_delete = api.delete(
            f"/api/data/{dataset_id}/files",
            json_body={"paths": ["../escape.txt"]},
        )
        assert traversal_delete.status == 400, traversal_delete.text

        removed_one = api.delete(
            f"/api/data/{dataset_id}/files",
            json_body={"paths": ["added.csv"]},
        )
        assert removed_one.status == 200, removed_one.text
        assert sorted(
            item["path"].replace("\\", "/") for item in removed_one.json()["files"]
        ) == [
            "notes/nested.md",
            "seed.txt",
        ]

        removed_dir = api.delete(
            f"/api/data/{dataset_id}/files",
            json_body={"paths": ["notes"]},
        )
        assert removed_dir.status == 200, removed_dir.text
        dir_payload = removed_dir.json()
        assert [item["path"].replace("\\", "/") for item in dir_payload["files"]] == [
            "seed.txt"
        ]
        assert dir_payload["dataset"]["file_count"] == 1
        assert dir_payload["dataset"]["formats"] == ["txt"]

        last_one = api.delete(
            f"/api/data/{dataset_id}/files",
            json_body={"paths": ["seed.txt"]},
        )
        assert last_one.status == 400, last_one.text
        assert "最后一个对象" in str(last_one.json().get("detail"))

        # 非平台托管目录（e2e-dataset 指向 uploads/e2e-fixture）只读
        assert any(d["id"] == "e2e-dataset" for d in fixtures.get("datasets") or [])
        readonly_preview = api.get("/api/data/e2e-dataset/preview")
        assert readonly_preview.status == 200, readonly_preview.text
        readonly_payload = readonly_preview.json()
        assert readonly_payload["editable"] is False
        assert "不在平台托管范围" in str(readonly_payload["editable_reason"])

        readonly_add = api.post(
            "/api/data/e2e-dataset/files",
            files={"files": ("nope.txt", b"x", "text/plain")},
        )
        assert readonly_add.status == 409, readonly_add.text
        readonly_delete = api.delete(
            "/api/data/e2e-dataset/files",
            json_body={"paths": ["README.md"]},
        )
        assert readonly_delete.status == 409, readonly_delete.text
    finally:
        _cleanup(api, dataset_id, file_id)


def test_dataset_edit_ui_flow(page, api):
    dataset_id, file_id = _create_editable_dataset(api, "ui")
    try:
        _open_dataset(page, dataset_id)
        page.get_by_test_id(S.data_preview_add_files).wait_for(state="visible", timeout=15_000)
        page.get_by_test_id(S.data_preview_add_folder).wait_for(state="visible", timeout=15_000)
        # 目录 input 是条件渲染的：挂载后必须真正带上 webkitdirectory，
        # 否则「添加文件夹」弹出的仍是普通选文件对话框（曾因挂载时 ref 为空丢失属性）
        folder_input = page.get_by_test_id(S.data_preview_add_folder_input)
        assert folder_input.evaluate("el => el.webkitdirectory === true")
        assert page.get_by_test_id(S.data_preview_readonly).count() == 0

        seed_row = page.locator(
            f'[data-testid="{S.data_preview_file_row}"][data-file-path="seed.txt"]'
        )
        seed_row.wait_for(state="visible", timeout=15_000)

        # 添加对象：点击按钮 → 文件选择器绑定到「选文件」input → POST /files
        # 返回的数据必须被页面消费（新文件行 + 文件数）
        with page.expect_file_chooser() as chooser_info:
            page.get_by_test_id(S.data_preview_add_files).click()
        chooser = chooser_info.value
        assert chooser.element.get_attribute("data-testid") == S.data_preview_add_files_input
        assert chooser.element.get_attribute("webkitdirectory") is None
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/data/{dataset_id}/files")
            and r.request.method == "POST",
            timeout=30_000,
        ) as post_info:
            chooser.set_files(
                {
                    "name": "e2e-added.csv",
                    "mimeType": "text/csv",
                    "buffer": b"name,value\nAlpha,1\n",
                }
            )
        post_response = post_info.value
        assert post_response.status == 200, post_response.text()
        post_payload = post_response.json()
        assert "e2e-added.csv" in [
            item["path"].replace("\\", "/") for item in post_payload["files"]
        ]
        assert post_payload["dataset"]["file_count"] == 2

        added_row = page.locator(
            f'[data-testid="{S.data_preview_file_row}"][data-file-path="e2e-added.csv"]'
        )
        added_row.wait_for(state="visible", timeout=20_000)
        files_text = page.get_by_test_id(S.data_preview_files).inner_text()
        assert "e2e-added.csv" in files_text
        wait_until(
            lambda: "2 个文件" in page.get_by_test_id(S.data_preview_root).inner_text(),
            timeout=15,
            description="添加后中栏文件数应刷新为 2",
        )

        # 重复上传：后端 409 → 页面顶部错误条展示原因（允许本端点的预期 409）
        page.e2e_guards.allow_api(f"/api/data/{dataset_id}/files")
        page.e2e_guards.allow_console("409")
        with page.expect_file_chooser() as chooser_info:
            page.get_by_test_id(S.data_preview_add_files).click()
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/data/{dataset_id}/files")
            and r.request.method == "POST",
            timeout=20_000,
        ) as dup_info:
            chooser_info.value.set_files(
                {
                    "name": "e2e-added.csv",
                    "mimeType": "text/csv",
                    "buffer": b"duplicate",
                }
            )
        assert dup_info.value.status == 409
        error_bar = page.get_by_test_id(S.data_preview_edit_error)
        error_bar.wait_for(state="visible", timeout=10_000)
        assert "已存在同名对象" in error_bar.inner_text()

        # 删除对象：先取消（不发请求），再确认（DELETE → preview 刷新 → 行消失）
        delete_button = page.get_by_test_id(S.data_delete_file("e2e-added.csv"))
        added_row.hover()
        delete_button.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible", timeout=10_000)
        assert "删除文件「e2e-added.csv」？" in dialog.inner_text()
        dialog.get_by_role("button", name="取消", exact=True).click()
        wait_until(
            lambda: page.get_by_role("dialog").count() == 0,
            timeout=10,
            description="取消后确认框应关闭",
        )
        assert added_row.count() >= 1

        added_row.hover()
        delete_button.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible", timeout=10_000)
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/data/{dataset_id}/files")
            and r.request.method == "DELETE",
            timeout=20_000,
        ) as remove_info:
            dialog.get_by_role("button", name="删除", exact=True).click()
        remove_response = remove_info.value
        assert remove_response.status == 200, remove_response.text()
        remove_payload = remove_response.json()
        assert "e2e-added.csv" not in [item["path"] for item in remove_payload["files"]]
        wait_until(
            lambda: added_row.count() == 0
            and "1 个文件" in page.get_by_test_id(S.data_preview_root).inner_text(),
            timeout=15,
            description="删除后刷新预览：新增文件行消失、计数回到 1",
        )
        assert "e2e-added.csv" not in page.get_by_test_id(S.data_preview_files).inner_text()
    finally:
        _cleanup(api, dataset_id, file_id)


def test_dataset_folder_ui_flow_and_last_object_guard(page, api, tmp_path):
    dataset_id, file_id = _create_editable_dataset(api, "folder")
    folder_name = f"e2e-folder-{uuid4().hex[:6]}"
    folder_dir = tmp_path / folder_name
    (folder_dir / "sub").mkdir(parents=True)
    (folder_dir / "root.txt").write_text("root\n", encoding="utf-8")
    (folder_dir / "sub" / "nested.md").write_text("# nested\n", encoding="utf-8")
    try:
        _open_dataset(page, dataset_id)
        folder_input = page.get_by_test_id(S.data_preview_add_folder_input)
        folder_input.wait_for(state="attached", timeout=15_000)
        # 目录 input 必须带 webkitdirectory（否则对话框退化成普通文件选择）
        assert folder_input.get_attribute("webkitdirectory") is not None
        assert folder_input.get_attribute("multiple") is not None
        assert folder_input.evaluate("el => el.webkitdirectory") is True
        files_input = page.get_by_test_id(S.data_preview_add_files_input)
        assert files_input.get_attribute("webkitdirectory") is None

        # 点击「添加文件夹」：系统选择器必须绑定到目录 input，再选真实目录上传
        with page.expect_file_chooser() as chooser_info:
            page.get_by_test_id(S.data_preview_add_folder).click()
        chooser = chooser_info.value
        assert (
            chooser.element.get_attribute("data-testid")
            == S.data_preview_add_folder_input
        )
        assert chooser.element.evaluate("el => el.webkitdirectory") is True
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/data/{dataset_id}/files")
            and r.request.method == "POST",
            timeout=30_000,
        ) as post_info:
            chooser.set_files(str(folder_dir))
        post_response = post_info.value
        assert post_response.status == 200, post_response.text()
        post_payload = post_response.json()
        paths = sorted(item["path"].replace("\\", "/") for item in post_payload["files"])
        expected_paths = sorted(
            [f"{folder_name}/root.txt", f"{folder_name}/sub/nested.md", "seed.txt"]
        )
        assert paths == expected_paths, paths
        assert post_payload["dataset"]["file_count"] == 3

        # 目录结构必须被页面消费：目录名 + 嵌套文件行都渲染，计数刷新到 3
        for rel in (f"{folder_name}/root.txt", f"{folder_name}/sub/nested.md"):
            row = page.locator(
                f'[data-testid="{S.data_preview_file_row}"][data-file-path="{rel}"]'
            )
            row.wait_for(state="visible", timeout=20_000)
        files_text = page.get_by_test_id(S.data_preview_files).inner_text()
        assert folder_name in files_text and "nested.md" in files_text
        wait_until(
            lambda: "3 个文件" in page.get_by_test_id(S.data_preview_root).inner_text(),
            timeout=15,
            description="添加文件夹后中栏文件数应刷新为 3",
        )

        # 删除目录：确认框 + DELETE 200 → 整棵目录树从页面消失、计数回到 1
        delete_dir = page.get_by_test_id(S.data_delete_dir(folder_name))
        delete_dir.scroll_into_view_if_needed()
        delete_dir.hover()
        delete_dir.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible", timeout=10_000)
        assert f"删除目录「{folder_name}」？" in dialog.inner_text()
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/data/{dataset_id}/files")
            and r.request.method == "DELETE",
            timeout=20_000,
        ) as remove_info:
            dialog.get_by_role("button", name="删除", exact=True).click()
        remove_response = remove_info.value
        assert remove_response.status == 200, remove_response.text()
        remove_paths = [
            item["path"].replace("\\", "/") for item in remove_response.json()["files"]
        ]
        assert remove_paths == ["seed.txt"], remove_paths
        wait_until(
            lambda: page.locator(
                f'[data-testid="{S.data_preview_file_row}"][data-file-path^="{folder_name}/"]'
            ).count() == 0
            and "1 个文件" in page.get_by_test_id(S.data_preview_root).inner_text(),
            timeout=15,
            description="删除目录后刷新预览：目录内文件行消失、计数回到 1",
        )
        assert folder_name not in page.get_by_test_id(S.data_preview_files).inner_text()

        # 对抗场景：删除最后一个对象的后端 400 必须冒泡为页面错误提示，文件保留
        page.e2e_guards.allow_api(f"/api/data/{dataset_id}/files")
        page.e2e_guards.allow_console("409")
        page.e2e_guards.allow_console("400")
        seed_row = page.locator(
            f'[data-testid="{S.data_preview_file_row}"][data-file-path="seed.txt"]'
        )
        seed_row.hover()
        page.get_by_test_id(S.data_delete_file("seed.txt")).click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible", timeout=10_000)
        assert "删除文件「seed.txt」？" in dialog.inner_text()
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/data/{dataset_id}/files")
            and r.request.method == "DELETE",
            timeout=20_000,
        ) as last_info:
            dialog.get_by_role("button", name="删除", exact=True).click()
        assert last_info.value.status == 400, last_info.value.text()
        wait_until(
            lambda: page.get_by_role("dialog").count() > 0
            and "删除失败" in page.get_by_role("dialog").inner_text(),
            timeout=10,
            description="删除最后对象应弹出「删除失败」提示框",
        )
        alert_text = page.get_by_role("dialog").inner_text()
        assert "最后一个对象" in alert_text, alert_text
        page.get_by_role("dialog").get_by_role("button", name="知道了", exact=True).click()
        wait_until(
            lambda: page.get_by_role("dialog").count() == 0,
            timeout=10,
            description="关闭错误提示框",
        )
        assert seed_row.count() >= 1
        assert "1 个文件" in page.get_by_test_id(S.data_preview_root).inner_text()
    finally:
        _cleanup(api, dataset_id, file_id)


def test_dataset_readonly_ui(page, api, fixtures):
    assert any(d["id"] == "e2e-dataset" for d in fixtures.get("datasets") or [])
    _open_dataset(page, "e2e-dataset")

    readonly = page.get_by_test_id(S.data_preview_readonly)
    readonly.wait_for(state="visible", timeout=15_000)
    assert readonly.inner_text().strip() == "只读"
    assert "不支持增删对象" in (readonly.get_attribute("title") or "")
    assert page.get_by_test_id(S.data_preview_add_files).count() == 0
    assert page.get_by_test_id(S.data_preview_add_folder).count() == 0
    assert page.locator(f'[data-testid="{S.data_preview_file_row}"]').count() >= 1
