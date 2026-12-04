"""YOLO 数据集共享实现：解析、扫描、工作副本。

这四个工具原本各有一份同名函数，收进 `resources/tools/_yolo/datasets.py` 后
靠这份测试锁定行为，尤其是三个开关——它们的存在意义就是保持各工具的既有
语义，不能被统一掉：

- ``require_images``：推理工具要求副本非空才复用（兜住历史空副本），
  清洗工具相反——图被全部剔除时 images/ 为空恰恰是正常状态；
- ``strict_register``：注册失败时清洗/划分/标注要报错，推理沿用原行为吞掉；
- ``only_if_names``：推理在源数据集没有类别表时不写 data.yaml，其余三个总是写。
"""

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时用户根 + 假注册表。返回 (模块, home, 状态)。"""
    from resources.tools._yolo import datasets as ds

    home = tmp_path / "home"
    (home / "data" / "datasets").mkdir(parents=True)
    monkeypatch.setenv("SOTABAND_USER_HOME", str(home))

    state = {"entries": [], "registered": [], "fail_register": False}

    def fake_api(api_name, **kw):
        if api_name == "api-data-get":
            key = kw.get("name")
            for e in state["entries"]:
                if e["id"] == key or e.get("name") == key:
                    return {"dataset": e}
            return {"dataset": None}
        if api_name == "api-data-list":
            return {"datasets": list(state["entries"])}
        if api_name == "api-data-register":
            if state["fail_register"]:
                raise RuntimeError("平台拒绝")
            entry = {"id": kw["id"], "name": kw.get("name"), "data_path": kw.get("data_path")}
            state["entries"].append(entry)
            state["registered"].append(kw["id"])
            return {"dataset_id": kw["id"]}
        return {}

    monkeypatch.setattr(ds, "call_api", fake_api)
    return ds, home, state


def _make_dataset(root, count=2, names=True, layout="plain"):
    """造一个数据集：plain 平铺 / images 目录 / splits 已划分。"""
    root.mkdir(parents=True, exist_ok=True)
    if layout == "plain":
        img_dir, lbl_dir = root, root
    elif layout == "images":
        img_dir = root / "images"
        lbl_dir = root / "labels"
    else:
        img_dir = root / "train" / "images"
        lbl_dir = root / "train" / "labels"
    img_dir.mkdir(parents=True, exist_ok=True)
    lbl_dir.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (img_dir / f"img{i}.jpg").write_bytes(b"x" * (10 + i))
        (lbl_dir / f"img{i}.txt").write_text("0 0.5 0.5 0.1 0.1\n", encoding="utf-8")
    if names:
        (root / "data.yaml").write_text(
            "path: .\nnc: 2\nnames:\n  0: alpha\n  1: beta\n", encoding="utf-8")
    return root


# ── 数据集解析 ──
def test_resolve_by_name(env):
    ds, home, state = env
    src = _make_dataset(home / "src_name")
    state["entries"].append({"id": "ds1", "name": "我的集", "data_path": str(src)})
    entry, path = ds.resolve_dataset("我的集")
    assert entry["id"] == "ds1" and path == src


def test_resolve_by_id(env):
    ds, home, state = env
    src = _make_dataset(home / "src_id")
    state["entries"].append({"id": "ds1", "name": "任意", "data_path": str(src)})
    entry, _ = ds.resolve_dataset("ds1")
    assert entry["id"] == "ds1"


def test_resolve_by_absolute_path(env):
    """已注册目录的绝对路径要能反查回条目。"""
    ds, home, state = env
    src = _make_dataset(home / "src_abs")
    state["entries"].append({"id": "ds1", "name": "任意", "data_path": str(src)})
    entry, path = ds.resolve_dataset(str(src))
    assert entry["id"] == "ds1" and path == src


def test_resolve_absolute_path_not_registered(env):
    ds, home, _ = env
    src = _make_dataset(home / "src_orphan")
    with pytest.raises(ds.CfgError, match="未注册"):
        ds.resolve_dataset(str(src))


def test_resolve_empty_raises(env):
    ds, _, _ = env
    with pytest.raises(ds.CfgError, match="缺少参数"):
        ds.resolve_dataset("")


def test_resolve_missing_dataset(env):
    ds, _, _ = env
    with pytest.raises(ds.CfgError):
        ds.resolve_dataset("不存在的名字")


# ── 目录形态扫描 ──
@pytest.mark.parametrize("layout", ["plain", "images", "splits"])
def test_iter_images_three_layouts(env, tmp_path, layout):
    ds, _, _ = env
    root = _make_dataset(tmp_path / f"lay_{layout}", count=3, layout=layout)
    imgs = ds.iter_images(root)
    assert len(imgs) == 3
    assert all(p.suffix == ".jpg" for p in imgs)


def test_scan_pairs_pairs_labels(env, tmp_path):
    ds, _, _ = env
    root = _make_dataset(tmp_path / "pairs", count=2, layout="images")
    pairs = ds.scan_pairs(root)
    assert len(pairs) == 2
    assert all(img.is_file() and lbl is not None and lbl.is_file() for img, lbl in pairs)


def test_scan_pairs_missing_label_is_none(env, tmp_path):
    ds, _, _ = env
    root = _make_dataset(tmp_path / "nolabel", count=2, layout="images")
    (root / "labels" / "img0.txt").unlink()
    pairs = ds.scan_pairs(root)
    missing = [p for p in pairs if p[1] is None]
    assert len(missing) == 1


def test_iter_images_skips_underscore_dirs(env, tmp_path):
    ds, _, _ = env
    root = _make_dataset(tmp_path / "skip", count=2, layout="images")
    hidden = root / "_previews"
    hidden.mkdir()
    (hidden / "p.jpg").write_bytes(b"x")
    assert len(ds.iter_images(root)) == 2


# ── 类别表 ──
def test_read_names_dict(env, tmp_path):
    ds, _, _ = env
    root = _make_dataset(tmp_path / "n_dict")
    assert ds.read_names(root) == {0: "alpha", 1: "beta"}


def test_read_names_list(env, tmp_path):
    ds, _, _ = env
    root = tmp_path / "n_list"
    root.mkdir()
    (root / "data.yaml").write_text("nc: 2\nnames: [cat, dog]\n", encoding="utf-8")
    assert ds.read_names(root) == {0: "cat", 1: "dog"}


def test_read_names_missing_returns_empty(env, tmp_path):
    ds, _, _ = env
    root = _make_dataset(tmp_path / "n_none", names=False)
    assert ds.read_names(root) == {}


# ── 单文件搬运 ──
def test_place_returns_exists(env, tmp_path):
    ds, _, _ = env
    src = tmp_path / "a.jpg"
    src.write_bytes(b"1")
    dst = tmp_path / "d" / "a.jpg"
    dst.parent.mkdir()
    dst.write_bytes(b"0")
    assert ds.place(src, dst) == "exists"


def test_place_creates_file(env, tmp_path):
    ds, _, _ = env
    src = tmp_path / "b.jpg"
    src.write_bytes(b"123")
    dst = tmp_path / "d2" / "b.jpg"
    mode = ds.place(src, dst)
    assert mode in ("link", "copy")
    assert dst.read_bytes() == b"123"


# ── 工作副本 ──
def test_ensure_work_copy_first_time(env, tmp_path):
    ds, home, state = env
    src = _make_dataset(tmp_path / "wc_src", count=3, layout="images")
    entry = {"id": "src1", "name": "源", "data_path": str(src)}

    work_entry, work = ds.ensure_work_copy(entry, src)

    assert work_entry["id"] == "src1--work"
    assert len(list((work / "images").glob("*.jpg"))) == 3
    assert len(list((work / "labels").glob("*.txt"))) == 3
    assert (work / "data.yaml").is_file()
    assert (work / "meta" / "work.json").is_file()
    assert "src1--work" in state["registered"]


def test_ensure_work_copy_idempotent(env, tmp_path):
    ds, _, _ = env
    src = _make_dataset(tmp_path / "wc_idem", count=2, layout="images")
    entry = {"id": "src2", "name": "源", "data_path": str(src)}

    _, work = ds.ensure_work_copy(entry, src)
    marker = work / "meta" / "work.json"
    before = marker.stat().st_mtime_ns
    _, work2 = ds.ensure_work_copy(entry, src)

    assert work2 == work
    assert marker.stat().st_mtime_ns == before      # 没重写 marker


def test_ensure_work_copy_empty_rebuilt_when_required(env, tmp_path):
    """推理工具：images/ 空的副本要重新填充。"""
    ds, _, _ = env
    src = _make_dataset(tmp_path / "wc_empty", count=2, layout="images")
    entry = {"id": "src3", "name": "源", "data_path": str(src)}

    _, work = ds.ensure_work_copy(entry, src)
    for p in (work / "images").glob("*.jpg"):
        p.unlink()

    ds.ensure_work_copy(entry, src, require_images=True)
    assert len(list((work / "images").glob("*.jpg"))) == 2


def test_ensure_work_copy_empty_kept_for_cleaner(env, tmp_path):
    """清洗工具：图被全部剔除时 images/ 为空是正常状态，不能重新拷回。"""
    ds, _, _ = env
    src = _make_dataset(tmp_path / "wc_clean", count=2, layout="images")
    entry = {"id": "src4", "name": "源", "data_path": str(src)}

    _, work = ds.ensure_work_copy(entry, src)
    for p in (work / "images").glob("*.jpg"):
        p.unlink()

    ds.ensure_work_copy(entry, src)
    assert list((work / "images").glob("*.jpg")) == []


def test_register_failure_strict_raises(env, tmp_path):
    ds, _, state = env
    state["fail_register"] = True
    src = _make_dataset(tmp_path / "wc_fail", count=1, layout="images")
    entry = {"id": "src5", "name": "源", "data_path": str(src)}

    with pytest.raises(ds.CfgError, match="注册失败"):
        ds.ensure_work_copy(entry, src)


def test_register_failure_non_strict_returns(env, tmp_path):
    ds, _, state = env
    state["fail_register"] = True
    src = _make_dataset(tmp_path / "wc_fail2", count=1, layout="images")
    entry = {"id": "src6", "name": "源", "data_path": str(src)}

    work_entry, work = ds.ensure_work_copy(entry, src, strict_register=False)
    assert work_entry["id"] == "src6--work"
    assert work.is_dir()


def test_only_if_names_skips_yaml(env, tmp_path):
    ds, _, _ = env
    src = _make_dataset(tmp_path / "wc_noname", count=1, layout="images", names=False)
    entry = {"id": "src7", "name": "源", "data_path": str(src)}

    _, work = ds.ensure_work_copy(entry, src, only_if_names=True)
    assert not (work / "data.yaml").exists()


def test_yaml_always_written_for_cleaner(env, tmp_path):
    ds, _, _ = env
    src = _make_dataset(tmp_path / "wc_yaml", count=1, layout="images", names=False)
    entry = {"id": "src8", "name": "源", "data_path": str(src)}

    _, work = ds.ensure_work_copy(entry, src)
    assert (work / "data.yaml").is_file()


def test_work_copy_of_work_copy_returns_input(env, tmp_path):
    """已经传的是工作副本时直接返回，不再套一层 --work。"""
    ds, _, _ = env
    src = _make_dataset(tmp_path / "wc_self", count=1, layout="images")
    entry = {"id": "src9--work", "name": "副本", "data_path": str(src)}

    got, path = ds.ensure_work_copy(entry, src)
    assert got is entry and path == src
