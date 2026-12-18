"""数据集内对象增删（编辑）的路径行为与安全边界。

覆盖：
- 托管目录（上传批次 / data/datasets）里添加文件（含子目录 rel_paths）与删除文件/目录树；
- 增删后 registry 元数据（file_count/total_size/formats）与 MD「数据集目录」段同步；
- 被删文件的 user_files 登记清理、空父目录清理；
- 拒绝场景：非托管源目录、共享目录、同名冲突、目录穿越、删除最后对象、相互包含路径；
- /preview 的 editable / editable_reason 字段与跨用户 404。

全部隔离到 tmp_path：不碰真实 ``/root/SB-USER``。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import user_files, user_paths

BATCH = "dataset_1700000000000"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    """用户目录根与登记表连接池指向临时位置；摘掉注册时的后台 LLM 匹配。"""
    root = tmp_path / "SB-USER"
    (root / "0").mkdir(parents=True)
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", root)
    monkeypatch.delenv("SOTABAND_USER_ID", raising=False)
    user_files._pool.reset()

    from app.api.routes import data_routes

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(data_routes, "_match_preview_tool", _noop)
    yield
    user_files._pool.reset()


@pytest.fixture
def client():
    """只挂 file/data 两个路由，不带鉴权中间件（单用户模式即 uid=0）。"""
    from app.api.routes import data_routes, file_routes

    app = FastAPI()
    app.include_router(file_routes.router, prefix="/api/file")
    app.include_router(data_routes.router, prefix="/api/data")
    return TestClient(app)


def _upload(client, name: str, content: bytes = b"x", rel_path: str | None = None,
            subdir: str = BATCH):
    data = {"subdir": subdir}
    if rel_path is not None:
        data["rel_path"] = rel_path
    return client.post(
        "/api/file/upload",
        files={"file": (name, content, "application/octet-stream")},
        data=data,
    )


def _register(client, dataset_name: str, file_ids: list[str]):
    return client.post(
        "/api/data/register",
        json={
            "specMd": "# demo\n\n## 数据格式\n| 文件 | 格式 | 大小 | 说明 |\n| --- | --- | --- | --- |\n",
            "datasetName": dataset_name,
            "sourceFileIds": file_ids,
        },
    )


def _register_dir(client, dataset_name: str, root) -> str:
    """把用户目录下的一个目录注册为数据集（源文件保持原位）。"""
    seed = root / "seed.txt"
    seed.parent.mkdir(parents=True, exist_ok=True)
    seed.write_text("seed", encoding="utf-8")
    res = client.post(
        "/api/data/register",
        json={
            "specMd": "# own\n",
            "datasetName": dataset_name,
            "sourceFiles": [str(seed)],
        },
    )
    assert res.status_code == 200, res.text
    return res.json()["dataset_id"]


def _registry_entry(client, ds_id: str) -> dict:
    import asyncio

    from app.api.routes import data_routes

    return asyncio.run(data_routes.registry.get(ds_id))


# ── 添加对象 ──

def test_add_files_to_upload_batch_dataset(client):
    """上传批次数据集可添加文件（含子目录相对路径），元数据与 MD 同步刷新。"""
    up = _upload(client, "a.jpg", b"aaa", rel_path="mydata/a.jpg")
    ds_id = _register(client, "demo_add", [up.json()["fileId"]]).json()["dataset_id"]

    res = client.post(
        f"/api/data/{ds_id}/files",
        files=[
            ("files", ("b.txt", b"hello", "text/plain")),
            ("files", ("c.csv", b"1,2\n", "text/csv")),
        ],
        data={"rel_paths": ["sub/b.txt", "深/层/c.csv"]},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    paths = sorted(f["path"].replace("\\", "/") for f in body["files"])
    assert paths == ["mydata/a.jpg", "sub/b.txt", "深/层/c.csv"], paths
    assert body["editable"] is True
    assert body["editable_reason"] == ""

    home = user_paths.user_home()
    batch = home / "uploads" / BATCH
    assert (batch / "sub" / "b.txt").read_bytes() == b"hello"
    assert (batch / "深" / "层" / "c.csv").is_file()

    entry = _registry_entry(client, ds_id)
    assert entry["file_count"] == 3
    assert entry["total_size"] == 3 + 5 + 4
    assert set(entry["formats"]) == {"jpg", "txt", "csv"}

    from app.api.routes import data_routes
    spec = (data_routes.registry._get_def_dir() / f"{ds_id}.md").read_text(encoding="utf-8")
    assert "- **文件数**: 3" in spec
    assert "jpg" in spec and "txt" in spec and "csv" in spec

    preview = client.get(f"/api/data/{ds_id}/preview").json()
    assert preview["editable"] is True
    assert len(preview["files"]) == 3


def test_add_files_in_managed_data_dir(client):
    """data/datasets 下的平台数据目录同样可编辑，且不依赖上传批次。"""
    home = user_paths.user_home()
    ds_dir = home / "data" / "datasets" / "ds_managed_demo"
    ds_id = _register_dir(client, "demo_managed", ds_dir)

    res = client.post(
        f"/api/data/{ds_id}/files",
        files=[("files", ("added.txt", b"new", "text/plain"))],
    )
    assert res.status_code == 200, res.text
    assert (ds_dir / "added.txt").read_bytes() == b"new"
    assert res.json()["editable"] is True
    assert _registry_entry(client, ds_id)["file_count"] == 2


def test_add_rejects_unmanaged_source_dir(client):
    """用户自己的源目录只读：添加 409，/preview 标记 editable=False 并给出原因。"""
    home = user_paths.user_home()
    src_dir = home / "my_own_data"
    ds_id = _register_dir(client, "demo_source", src_dir)

    preview = client.get(f"/api/data/{ds_id}/preview").json()
    assert preview["editable"] is False
    assert "托管" in preview["editable_reason"]

    res = client.post(
        f"/api/data/{ds_id}/files",
        files=[("files", ("new.txt", b"x", "text/plain"))],
    )
    assert res.status_code == 409, res.text
    assert "托管" in res.json()["detail"]
    assert not (src_dir / "new.txt").exists()


def test_add_rejects_conflict_without_overwrite(client):
    """同名对象 409，不静默覆盖已有内容。"""
    up = _upload(client, "a.jpg", b"original", rel_path="mydata/a.jpg")
    ds_id = _register(client, "demo_conflict", [up.json()["fileId"]]).json()["dataset_id"]

    res = client.post(
        f"/api/data/{ds_id}/files",
        files=[("files", ("a.jpg", b"overwrite", "image/jpeg"))],
        data={"rel_paths": ["mydata/a.jpg"]},
    )
    assert res.status_code == 409, res.text
    assert "同名" in res.json()["detail"]
    home = user_paths.user_home()
    assert (home / "uploads" / BATCH / "mydata" / "a.jpg").read_bytes() == b"original"


@pytest.mark.parametrize("bad", ["../evil.txt", "/abs.txt", "E:/evil.txt", "a\\b.txt", "a/../b.txt"])
def test_add_rejects_traversal_rel_path(client, bad):
    """非法相对路径 400，且数据集目录外不会落盘。"""
    up = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    ds_id = _register(client, "demo_traversal", [up.json()["fileId"]]).json()["dataset_id"]

    res = client.post(
        f"/api/data/{ds_id}/files",
        files=[("files", ("evil.txt", b"bad", "text/plain"))],
        data={"rel_paths": [bad]},
    )
    assert res.status_code == 400, res.text
    home = user_paths.user_home()
    assert not (home / "evil.txt").exists()
    assert not (home / "uploads" / "evil.txt").exists()


def test_add_rejects_shared_directory(client):
    """两个数据集共用同一上传批次目录时均不可编辑（避免互相污染）。"""
    up1 = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    up2 = _upload(client, "b.jpg", rel_path="mydata/b.jpg")
    ds1 = _register(client, "demo_share_1", [up1.json()["fileId"]]).json()["dataset_id"]
    ds2 = _register(client, "demo_share_2", [up2.json()["fileId"]]).json()["dataset_id"]

    preview = client.get(f"/api/data/{ds1}/preview").json()
    assert preview["editable"] is False
    assert ds2 in preview["editable_reason"]

    res = client.post(
        f"/api/data/{ds1}/files",
        files=[("files", ("c.txt", b"x", "text/plain"))],
    )
    assert res.status_code == 409, res.text

    res = client.request(
        "DELETE", f"/api/data/{ds1}/files", json={"paths": ["mydata/a.jpg"]}
    )
    assert res.status_code == 409, res.text
    home = user_paths.user_home()
    assert (home / "uploads" / BATCH / "mydata" / "a.jpg").is_file()


# ── 删除对象 ──

def test_remove_file_updates_meta_and_cleans_user_files(client):
    """删除文件：物理消失、元数据/ MD 更新、user_files 登记清理、其余文件保留。"""
    up1 = _upload(client, "a.jpg", b"aaa", rel_path="mydata/a.jpg")
    up2 = _upload(client, "b.jpg", b"bbbb", rel_path="mydata/b.jpg")
    fid1, fid2 = up1.json()["fileId"], up2.json()["fileId"]
    ds_id = _register(client, "demo_remove", [fid1, fid2]).json()["dataset_id"]

    res = client.request(
        "DELETE", f"/api/data/{ds_id}/files", json={"paths": ["mydata/a.jpg"]}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert [f["name"] for f in body["files"]] == ["b.jpg"]

    home = user_paths.user_home()
    assert not (home / "uploads" / BATCH / "mydata" / "a.jpg").exists()
    assert (home / "uploads" / BATCH / "mydata" / "b.jpg").is_file()
    # 被删文件的登记清掉，未删文件的登记保留
    assert user_files.get(fid1) is None
    assert user_files.get(fid2) is not None

    entry = _registry_entry(client, ds_id)
    assert entry["file_count"] == 1
    assert entry["total_size"] == 4
    assert entry["formats"] == ["jpg"]

    from app.api.routes import data_routes
    spec = (data_routes.registry._get_def_dir() / f"{ds_id}.md").read_text(encoding="utf-8")
    assert "- **文件数**: 1" in spec
    assert "- **总大小**: 4 bytes" in spec


def test_remove_directory_tree_prunes_empty_parents(client):
    """删除子目录树：目录整体消失、变空父目录清理、其他对象不受影响。"""
    up1 = _upload(client, "a.jpg", b"a", rel_path="mydata/images/a.jpg")
    up2 = _upload(client, "b.jpg", b"b", rel_path="mydata/images/b.jpg")
    up3 = _upload(client, "c.txt", b"c", rel_path="other/c.txt")
    ds_id = _register(
        client, "demo_rm_dir", [u.json()["fileId"] for u in (up1, up2, up3)]
    ).json()["dataset_id"]

    res = client.request(
        "DELETE", f"/api/data/{ds_id}/files", json={"paths": ["mydata/images"]}
    )
    assert res.status_code == 200, res.text
    assert [f["name"] for f in res.json()["files"]] == ["c.txt"]

    batch = user_paths.user_home() / "uploads" / BATCH
    assert not (batch / "mydata").exists()
    assert (batch / "other" / "c.txt").is_file()
    assert _registry_entry(client, ds_id)["file_count"] == 1


def test_remove_rejects_last_object(client):
    """最后一个对象不能删（否则数据集变成不可用的空壳）。"""
    up = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    ds_id = _register(client, "demo_last", [up.json()["fileId"]]).json()["dataset_id"]

    res = client.request(
        "DELETE", f"/api/data/{ds_id}/files", json={"paths": ["mydata/a.jpg"]}
    )
    assert res.status_code == 400, res.text
    assert "最后一个对象" in res.json()["detail"]
    assert (user_paths.user_home() / "uploads" / BATCH / "mydata" / "a.jpg").is_file()


def test_remove_rejects_unmanaged_source_dir(client):
    """用户源目录删除对象 409，源文件原封不动。"""
    home = user_paths.user_home()
    src_dir = home / "my_own_data"
    ds_id = _register_dir(client, "demo_src_rm", src_dir)

    res = client.request(
        "DELETE", f"/api/data/{ds_id}/files", json={"paths": ["seed.txt"]}
    )
    assert res.status_code == 409, res.text
    assert (src_dir / "seed.txt").is_file()


def test_remove_rejects_missing_and_traversal(client):
    """不存在的对象 404；穿越写法 400；相互包含路径 400。"""
    up1 = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    up2 = _upload(client, "b.jpg", rel_path="mydata/b.jpg")
    ds_id = _register(client, "demo_bad_rm", [up1.json()["fileId"], up2.json()["fileId"]]).json()["dataset_id"]

    res = client.request("DELETE", f"/api/data/{ds_id}/files", json={"paths": ["nope.txt"]})
    assert res.status_code == 404, res.text

    for bad in ("../evil.txt", "/a.jpg", "a\\b.jpg"):
        res = client.request("DELETE", f"/api/data/{ds_id}/files", json={"paths": [bad]})
        assert res.status_code == 400, (bad, res.text)

    res = client.request(
        "DELETE", f"/api/data/{ds_id}/files", json={"paths": ["mydata", "mydata/a.jpg"]}
    )
    assert res.status_code == 400, res.text
    assert "相互包含" in res.json()["detail"]

    res = client.request("DELETE", f"/api/data/{ds_id}/files", json={"paths": []})
    assert res.status_code == 400, res.text


def test_remove_is_idempotent_only_after_success(client):
    """重复删同一文件：第二次 404（对象已不存在），不会误删其他文件。"""
    up1 = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    up2 = _upload(client, "b.jpg", rel_path="mydata/b.jpg")
    ds_id = _register(client, "demo_repeat_rm", [up1.json()["fileId"], up2.json()["fileId"]]).json()["dataset_id"]

    first = client.request(
        "DELETE", f"/api/data/{ds_id}/files", json={"paths": ["mydata/a.jpg"]}
    )
    assert first.status_code == 200, first.text
    second = client.request(
        "DELETE", f"/api/data/{ds_id}/files", json={"paths": ["mydata/a.jpg"]}
    )
    assert second.status_code == 404, second.text


# ── 归属与可编辑状态 ──

def test_cross_user_operations_return_404(client, monkeypatch):
    """跨用户访问（含增删）一律 404，与数据集不存在同响应。"""
    up = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    ds_id = _register(client, "demo_owner", [up.json()["fileId"]]).json()["dataset_id"]

    from app.api.routes import data_routes

    monkeypatch.setattr(data_routes, "get_current_user_id", lambda: "999")

    assert client.get(f"/api/data/{ds_id}/preview").status_code == 404
    res = client.post(
        f"/api/data/{ds_id}/files",
        files=[("files", ("b.txt", b"x", "text/plain"))],
    )
    assert res.status_code == 404, res.text
    res = client.request(
        "DELETE", f"/api/data/{ds_id}/files", json={"paths": ["mydata/a.jpg"]}
    )
    assert res.status_code == 404, res.text


def test_preview_editable_false_when_data_dir_missing(client):
    """数据目录被删/不存在：不可编辑并给出原因。"""
    up = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    ds_id = _register(client, "demo_missing_dir", [up.json()["fileId"]]).json()["dataset_id"]

    import asyncio

    from app.api.routes import data_routes

    home = user_paths.user_home()
    asyncio.run(
        data_routes.registry.update(ds_id, {"data_path": str(home / "uploads" / "not_exists_9")})
    )

    preview = client.get(f"/api/data/{ds_id}/preview").json()
    assert preview["editable"] is False
    assert "不存在" in preview["editable_reason"]

    res = client.post(
        f"/api/data/{ds_id}/files",
        files=[("files", ("b.txt", b"x", "text/plain"))],
    )
    assert res.status_code == 409, res.text
