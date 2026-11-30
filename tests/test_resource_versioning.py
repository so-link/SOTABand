"""V4 资源版本快照：写前快照、幂等、读取、pin 与保留策略。"""

from __future__ import annotations

import json

import pytest

from core.resource.versioning import VersionStore


@pytest.fixture()
def impl(tmp_path):
    d = tmp_path / "implementations" / "demo"
    d.mkdir(parents=True)
    return d


def _write(impl, text: str):
    (impl / "tool.py").write_text(text, encoding="utf-8")


def test_snapshot_creates_first_version(impl):
    _write(impl, "v1")
    store = VersionStore(impl)

    meta = store.snapshot("save-code", "1000")

    assert meta and meta["seq"] == 1
    assert meta["source"] == "save-code"
    assert meta["author"] == "1000"
    assert meta["size"] == 2
    assert (impl / "versions" / "v000001" / "tool.py").read_text(encoding="utf-8") == "v1"
    saved = json.loads((impl / "versions" / "v000001" / "meta.json").read_text(encoding="utf-8"))
    assert saved["sha256"] == meta["sha256"]


def test_snapshot_is_idempotent(impl):
    _write(impl, "v1")
    store = VersionStore(impl)
    assert store.snapshot("save-code", "1000") is not None
    assert store.snapshot("save-code", "1000") is None
    assert [v["seq"] for v in store.list_versions()] == [1]


def test_snapshot_after_change_appends(impl):
    _write(impl, "v1")
    store = VersionStore(impl)
    store.snapshot("save-code", "1000")

    _write(impl, "v2")
    meta = store.snapshot("save-code", "1000")

    assert meta["seq"] == 2
    assert store.read(1) == "v1"
    assert store.read(2) == "v2"


def test_snapshot_without_code_returns_none(impl):
    assert VersionStore(impl).snapshot("save-code", "1000") is None


def test_read_missing_raises(impl):
    store = VersionStore(impl)
    with pytest.raises(FileNotFoundError):
        store.read(99)


def test_prune_keeps_latest_and_pinned(impl):
    store = VersionStore(impl, keep=2)

    _write(impl, "v1")
    store.snapshot("save-code", "1000")
    assert store.pin(1, True)

    _write(impl, "v2")
    store.snapshot("save-code", "1000")
    _write(impl, "v3")
    store.snapshot("save-code", "1000")
    _write(impl, "v4")
    store.snapshot("save-code", "1000")

    seqs = [v["seq"] for v in store.list_versions()]
    # v1 pinned 必须保留；v2 超出保留窗口被淘汰；v3/v4 是最近两版
    assert seqs == [1, 3, 4]
    assert not (impl / "versions" / "v000002").exists()


def test_pin_toggle(impl):
    _write(impl, "v1")
    store = VersionStore(impl)
    store.snapshot("save-code", "1000")

    assert store.pin(1, True) is True
    assert store.list_versions()[0]["pinned"] is True
    assert store.pin(1, False) is True
    assert store.list_versions()[0]["pinned"] is False
    assert store.pin(99, True) is False
