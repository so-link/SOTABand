"""孤儿认领失败不能被进程内缓存永久吞掉。"""
import pytest

pytestmark = pytest.mark.unit


def test_failed_claim_is_retried(monkeypatch, tmp_path):
    import core.resource.registry.data_registry as dr

    calls = []
    dr._claimed_uids.clear()
    monkeypatch.setattr(dr.paths, "ensure_private_dirs", lambda space: tmp_path)

    def boom(self, user_id=None):
        calls.append(user_id)
        raise OSError("simulated registry failure")

    monkeypatch.setattr(dr.DataRegistry, "claim_local_orphans", boom)

    dr.DataRegistry()
    dr.DataRegistry()

    assert len(calls) == 2, "首次失败后必须还能重试"
    assert not dr._claimed_uids, "失败不应写入缓存"


def test_agent_hot_path_uses_static_read():
    """追问/参数校验链路不能再构造 DataRegistry（构造会 mkdir + 触发迁移）。"""
    from pathlib import Path

    agent_py = (Path(__file__).resolve().parents[1]
                / "resources" / "agents" / "implementations"
                / "interactive_agent" / "agent.py")
    src = agent_py.read_text(encoding="utf-8")
    assert "DataRegistry()" not in src
    assert "read_merged_entries()" in src
