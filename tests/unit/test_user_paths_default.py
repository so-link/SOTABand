"""SB-USER 默认目录平级化与兼容回退单测（不触真实数据目录）。"""

from pathlib import Path

from core import user_paths


def test_env_override_wins(monkeypatch, tmp_path):
    target = tmp_path / "custom-home"
    monkeypatch.setenv("SOTABAND_HOME", str(target))
    monkeypatch.setattr(user_paths, "PROJECT_ROOT", tmp_path / "SOTABand")
    monkeypatch.setattr(user_paths, "_LEGACY_USER_HOME_ROOT", tmp_path / "legacy")
    assert user_paths._resolve_user_home_root() == target


def test_default_is_sibling_of_project_root(monkeypatch, tmp_path):
    monkeypatch.delenv("SOTABAND_HOME", raising=False)
    project = tmp_path / "sotaband-1.0" / "SOTABand"
    monkeypatch.setattr(user_paths, "PROJECT_ROOT", project)
    monkeypatch.setattr(user_paths, "_LEGACY_USER_HOME_ROOT", tmp_path / "nonexistent-legacy")
    assert user_paths._resolve_user_home_root() == project.parent / "SB-USER"


def test_legacy_root_fallback_when_old_data_exists(monkeypatch, tmp_path, caplog):
    monkeypatch.delenv("SOTABAND_HOME", raising=False)
    project = tmp_path / "srv" / "SOTABand"
    legacy = tmp_path / "old-home"
    legacy.mkdir()
    monkeypatch.setattr(user_paths, "PROJECT_ROOT", project)
    monkeypatch.setattr(user_paths, "_LEGACY_USER_HOME_ROOT", legacy)
    assert user_paths._resolve_user_home_root() == legacy
    assert "旧默认用户目录" in caplog.text


def test_new_default_wins_when_both_exist(monkeypatch, tmp_path):
    monkeypatch.delenv("SOTABAND_HOME", raising=False)
    project = tmp_path / "srv" / "SOTABand"
    (project.parent / "SB-USER").mkdir(parents=True)
    legacy = tmp_path / "old-home"
    legacy.mkdir()
    monkeypatch.setattr(user_paths, "PROJECT_ROOT", project)
    monkeypatch.setattr(user_paths, "_LEGACY_USER_HOME_ROOT", legacy)
    assert user_paths._resolve_user_home_root() == project.parent / "SB-USER"
