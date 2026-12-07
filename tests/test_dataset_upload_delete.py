"""文件夹上传（rel_path）与数据集删除的路径行为。

覆盖两块最容易出事的地方：

1. ``/api/file/upload`` 的 ``rel_path`` —— 它来自浏览器、是外部输入，
   必须挡住各种穿越写法（这一段是新增的攻击面）；
2. 注册时的 ``data_path`` 推断 —— 上传文件夹后必须指向批次目录，
   否则数据集范围会错到 ``mydata/images`` 这一层，预览与下载都少东西。

同时验证删除会清掉平台自己建的 ``uploads/dataset_<数字>`` 批次目录，
但绝不碰用户本机目录。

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

    # 注册成功后会 asyncio.create_task(_match_preview_tool(...))，那个要调 LLM。
    # 测试环境不该联网，直接替换成空实现。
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


# ── 上传 ──

def test_upload_rejects_empty_filename():
    """filename 为空时走函数内的防御分支（HTTP 层会被 FastAPI 先拦成 422）。"""
    import asyncio

    from fastapi import HTTPException

    from app.api.routes.file_routes import upload_file

    class _Fake:
        filename = ""

    with pytest.raises(HTTPException) as ei:
        asyncio.run(upload_file(file=_Fake(), subdir=BATCH, rel_path=""))
    assert ei.value.status_code == 400


def test_upload_rejects_illegal_subdir(client):
    """subdir 只能是单层安全名：带 ".." 或斜杠一律 400。"""
    for bad in ("../evil", "a/b", ""):
        res = client.post(
            "/api/file/upload",
            files={"file": ("a.jpg", b"x", "application/octet-stream")},
            data={"subdir": bad},
        )
        # 空 subdir 会退回日期目录，属于合法；其余必须拒绝
        if bad == "":
            continue
        assert res.status_code == 400, (bad, res.text)


def test_folder_upload_keeps_directory_structure(client):
    """rel_path 非空：按相对路径落盘，目录层次保留。"""
    res = _upload(client, "a.jpg", rel_path="mydata/images/a.jpg")
    assert res.status_code == 200, res.text

    home = user_paths.user_home()
    assert (home / "uploads" / BATCH / "mydata" / "images" / "a.jpg").is_file()
    assert res.json()["relPath"] == f"uploads/{BATCH}/mydata/images/a.jpg"


def test_plain_upload_still_flattens(client):
    """不传 rel_path：行为与改造前一致（按 basename 平铺），保证向后兼容。"""
    res = _upload(client, "a.jpg")
    assert res.status_code == 200, res.text

    home = user_paths.user_home()
    assert (home / "uploads" / BATCH / "a.jpg").is_file()


@pytest.mark.parametrize(
    "bad",
    [
        "../evil.jpg",
        "a/../../evil.jpg",
        "/abs/evil.jpg",
        "E:/evil.jpg",
        "a\\b.jpg",
        "a//b.jpg",
        "./a.jpg",
    ],
)
def test_rel_path_rejects_traversal(client, bad):
    """任何越界写法都要 400，且批次目录外不能出现文件。"""
    res = _upload(client, "a.jpg", rel_path=bad)
    assert res.status_code == 400, res.text

    home = user_paths.user_home()
    assert not (home / "uploads" / "evil.jpg").exists()


# ── 注册：data_path 指向批次根 ──

def test_register_uses_batch_root(client):
    """上传文件夹后，数据集根必须是 uploads/<批次>，不能是 mydata/images。"""
    up = _upload(client, "a.jpg", rel_path="mydata/images/a.jpg")
    assert up.status_code == 200, up.text

    res = _register(client, "demo_folder", [up.json()["fileId"]])
    assert res.status_code == 200, res.text

    home = user_paths.user_home()
    assert res.json()["entry"]["data_path"] == str(home / "uploads" / BATCH)


def test_preview_lists_subdirectory_files(client):
    """注册后 /preview 能扫到子目录里的文件（目录结构对预览可见）。"""
    up = _upload(client, "a.jpg", rel_path="mydata/images/a.jpg")
    ds_id = _register(client, "demo_preview", [up.json()["fileId"]]).json()["dataset_id"]

    res = client.get(f"/api/data/{ds_id}/preview")
    assert res.status_code == 200, res.text
    paths = [f["path"] for f in res.json()["files"]]
    assert any(p.replace("\\", "/").endswith("mydata/images/a.jpg") for p in paths), paths


# ── 删除 ──

def test_delete_removes_upload_batch(client):
    """删数据集要连批次目录和 user_files 登记一起清掉。"""
    up = _upload(client, "a.jpg", rel_path="mydata/images/a.jpg")
    fid = up.json()["fileId"]
    ds_id = _register(client, "demo_delete", [fid]).json()["dataset_id"]

    res = client.delete(f"/api/data/{ds_id}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["files_removed"] is True, body

    home = user_paths.user_home()
    assert not (home / "uploads" / BATCH).exists()
    # 悬空登记也要清掉，否则 GET /api/file 会列出已不存在的文件
    assert user_files.get(fid) is None


def test_delete_keeps_user_directory(client):
    """注册用户本机目录时只注销，绝不删那个目录。"""
    home = user_paths.user_home()
    user_dir = home / "my_own_data"
    user_dir.mkdir(parents=True)
    (user_dir / "keep.txt").write_text("keep", encoding="utf-8")

    res = client.post(
        "/api/data/register",
        json={
            "specMd": "# own\n",
            "datasetName": "demo_user_dir",
            "sourceFiles": [str(user_dir / "keep.txt")],
        },
    )
    assert res.status_code == 200, res.text
    ds_id = res.json()["dataset_id"]

    res = client.delete(f"/api/data/{ds_id}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["files_removed"] is False
    assert (user_dir / "keep.txt").is_file()


# ── 批次目录判定：批次根与批次内子目录都算平台托管 ──

def test_upload_batch_of_recognizes_batch_and_children(tmp_path):
    from app.api.routes.data_routes import _upload_batch_of

    root = tmp_path / "uploads"
    batch = root / "dataset_1700000000000"
    sub = batch / "模型" / "images"
    sub.mkdir(parents=True)
    date_dir = root / "2026-12-01"
    date_dir.mkdir()
    fake = root / "dataset_abc"          # 名字不匹配 dataset_<数字>
    fake.mkdir()

    assert _upload_batch_of(batch, root) == batch
    assert _upload_batch_of(batch / "模型", root) == batch
    assert _upload_batch_of(sub, root) == batch
    assert _upload_batch_of(date_dir, root) is None
    assert _upload_batch_of(fake, root) is None
    assert _upload_batch_of(root, root) is None


# ── 两条通道混用 ──

def test_register_rejects_mixed_source_channels(client):
    """sourceFiles 与 sourceFileIds 同时非空：data_path 只能覆盖一批，必须拒绝。"""
    up = _upload(client, "a.jpg")
    home = user_paths.user_home()
    res = client.post(
        "/api/data/register",
        json={
            "specMd": "# mix\n",
            "datasetName": "demo_mix",
            "sourceFiles": [str(home / "uploads" / BATCH / "a.jpg")],
            "sourceFileIds": [up.json()["fileId"]],
        },
    )
    assert res.status_code == 400, res.text


def test_register_rejects_cross_batch(client):
    """文件来自两个上传批次：data_path 无法同时覆盖，必须 400 而不是静默丢一批。"""
    up1 = _upload(client, "a.jpg", subdir="dataset_1700000000001")
    up2 = _upload(client, "b.jpg", subdir="dataset_1700000000002")

    res = client.post(
        "/api/data/register",
        json={
            "specMd": "# cross\n",
            "datasetName": "demo_cross",
            "sourceFileIds": [up1.json()["fileId"], up2.json()["fileId"]],
        },
    )
    assert res.status_code == 400, res.text
    assert "多个上传批次" in res.text


def test_register_rejects_batch_plus_outside_file(client):
    """同批次文件 + 批次目录之外的文件：根只能覆盖一半，必须 400。

    只拦「多个批次」还不够——一个批次 + 一个非批次目录的文件时，
    ``upload_batches`` 长度为 1，根会被收敛到批次目录，但被选中的文件还有
    一个在外面，``file_count`` 与实际范围对不上。
    """
    up_batch = _upload(client, "a.jpg")
    up_other = _upload(client, "b.jpg", subdir="mydata")

    res = client.post(
        "/api/data/register",
        json={
            "specMd": "# mixed root\n",
            "datasetName": "demo_batch_plus_other",
            "sourceFileIds": [up_batch.json()["fileId"], up_other.json()["fileId"]],
        },
    )
    assert res.status_code == 400, res.text
    assert "数据集根" in res.text


def test_register_falls_back_when_subdir_is_not_batch(client):
    """subdir 不以 dataset_<数字> 命名时，data_path 退回文件所在目录。"""
    up = _upload(client, "a.jpg", subdir="mydata")
    res = _register(client, "demo_plain_subdir", [up.json()["fileId"]])
    assert res.status_code == 200, res.text

    home = user_paths.user_home()
    assert res.json()["entry"]["data_path"] == str(home / "uploads" / "mydata")


def test_register_rejects_all_unresolvable_ids(client):
    """全部 file_id 都解析失败：400，不能注册出一条空数据集。"""
    res = client.post(
        "/api/data/register",
        json={
            "specMd": "# bad\n",
            "datasetName": "demo_badids",
            "sourceFileIds": ["f_000000000000"],
        },
    )
    assert res.status_code == 400, res.text


# ── data_path 记成批次内子目录时也要能删（旧条目兼容）──

def test_delete_works_when_data_path_is_subdir(client):
    import asyncio

    from app.api.routes import data_routes

    up = _upload(client, "a.jpg", rel_path="mydata/images/a.jpg")
    fid = up.json()["fileId"]
    ds_id = _register(client, "demo_subdir", [fid]).json()["dataset_id"]

    home = user_paths.user_home()
    sub = home / "uploads" / BATCH / "mydata"
    assert sub.is_dir()
    asyncio.run(data_routes.registry.update(ds_id, {"data_path": str(sub)}))

    res = client.delete(f"/api/data/{ds_id}")
    assert res.status_code == 200, res.text
    assert res.json()["files_removed"] is True
    # 只删 data_path 本身，批次目录保留（里面可能还有别的子目录）
    assert not sub.exists()
    assert (home / "uploads" / BATCH).is_dir()


# ── 分支覆盖：删除的各条异常路径 ──

def _set_data_path(ds_id: str, value: str) -> None:
    import asyncio

    from app.api.routes import data_routes

    asyncio.run(data_routes.registry.update(ds_id, {"data_path": value}))


def test_delete_when_data_path_missing(client):
    """数据目录已被手动删掉：不抛错，files_removed=False。"""
    up = _upload(client, "a.jpg")
    ds_id = _register(client, "demo_missing", [up.json()["fileId"]]).json()["dataset_id"]

    home = user_paths.user_home()
    _set_data_path(ds_id, str(home / "uploads" / "not_exist_123"))

    res = client.delete(f"/api/data/{ds_id}")
    assert res.status_code == 200, res.text
    assert res.json()["files_removed"] is False


def test_delete_refuses_root_dirs(client):
    """data_path 指向 uploads 根：必须 400，且不能把根目录删掉。"""
    up = _upload(client, "a.jpg")
    ds_id = _register(client, "demo_root", [up.json()["fileId"]]).json()["dataset_id"]

    home = user_paths.user_home()
    _set_data_path(ds_id, str(home / "uploads"))

    res = client.delete(f"/api/data/{ds_id}")
    assert res.status_code == 400, res.text
    assert (home / "uploads").is_dir()


def test_delete_keeps_dir_when_shared(client):
    """两条条目指向同一批次目录：删一条不删目录，另一条仍可用。"""
    up1 = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    up2 = _upload(client, "b.jpg", rel_path="mydata/b.jpg")
    ds1 = _register(client, "demo_share_1", [up1.json()["fileId"]]).json()["dataset_id"]
    ds2 = _register(client, "demo_share_2", [up2.json()["fileId"]]).json()["dataset_id"]

    res = client.delete(f"/api/data/{ds1}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["files_removed"] is False
    assert ds2 in body["files_kept_reason"]

    home = user_paths.user_home()
    assert (home / "uploads" / BATCH / "mydata" / "b.jpg").is_file()
    # 另一条仍能读到文件
    assert client.get(f"/api/data/{ds2}/files").status_code == 200


def test_delete_reports_rmtree_failure(client, monkeypatch):
    """磁盘删除失败：如实返回 files_removed=False 与原因，不假装成功。"""
    import shutil

    up = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    ds_id = _register(client, "demo_busy", [up.json()["fileId"]]).json()["dataset_id"]

    def boom(*args, **kwargs):
        raise OSError("文件被占用")

    monkeypatch.setattr(shutil, "rmtree", boom)

    res = client.delete(f"/api/data/{ds_id}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["files_removed"] is False
    assert "文件被占用" in body["files_kept_reason"]


def test_delete_ignores_unrelated_file_records(client):
    """user_files 里有不属于该目录的记录时，不能被误删。"""
    up = _upload(client, "a.jpg", rel_path="mydata/a.jpg")
    ds_id = _register(client, "demo_unrelated", [up.json()["fileId"]]).json()["dataset_id"]

    home = user_paths.user_home()
    other = home / "uploads" / "2026-12-01" / "other.txt"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("x", encoding="utf-8")
    other_rec = user_files.register(other)

    res = client.delete(f"/api/data/{ds_id}")
    assert res.status_code == 200, res.text
    assert res.json()["files_removed"] is True

    # 无关文件与它的登记都要留着
    assert other.is_file()
    assert user_files.get(other_rec["file_id"]) is not None


def test_entry_points_into_edge_cases(tmp_path, monkeypatch):
    """引用计数辅助函数：空路径、解析失败、命中与未命中四条分支。"""
    from app.api.routes import data_routes

    target = tmp_path / "ds"
    target.mkdir()

    # 空 data_path：直接 False（不能把空串解析成数据根后当成命中）
    assert data_routes._entry_points_into({}, target) is False
    assert data_routes._entry_points_into({"data_path": ""}, target) is False

    # 解析抛异常：吞掉并返回 False
    monkeypatch.setattr(
        data_routes.registry, "resolve_data_path",
        lambda _raw: (_ for _ in ()).throw(OSError("模拟解析失败")),
    )
    assert data_routes._entry_points_into({"data_path": "whatever"}, target) is False

    monkeypatch.undo()

    assert data_routes._entry_points_into({"data_path": str(target)}, target) is True
    assert data_routes._entry_points_into({"data_path": str(target / "sub")}, target) is True
    assert data_routes._entry_points_into({"data_path": str(tmp_path / "other")}, target) is False


def test_delete_when_spec_md_missing(client):
    """规范文档已被手动删掉：删除仍要成功。"""
    up = _upload(client, "a.jpg")
    ds_id = _register(client, "demo_nospec", [up.json()["fileId"]]).json()["dataset_id"]

    from app.api.routes import data_routes

    spec = data_routes.registry._get_def_dir() / f"{ds_id}.md"
    if spec.exists():
        spec.unlink()

    res = client.delete(f"/api/data/{ds_id}")
    assert res.status_code == 200, res.text
    assert res.json()["files_removed"] is True


def test_invalid_rel_path_does_not_create_batch(client):
    """非法 rel_path 被 400 拒绝时不该留下空批次目录。"""
    from core import user_paths

    batch = "dataset_1700000000002"
    res = client.post(
        "/api/file/upload",
        data={"subdir": batch, "rel_path": "../evil.jpg"},
        files={"file": ("a.jpg", b"fake-jpeg", "image/jpeg")},
    )
    assert res.status_code == 400
    assert not (user_paths.USER_HOME_ROOT / "0" / "uploads" / batch).exists()
