"""serve.py 首启 .env / 路径与幂等辅助的单测（不拉起进程）。"""

from scripts import serve


def test_ensure_dotenv_generates_once_and_never_overwrites(monkeypatch, tmp_path):
    for k in ("SOTABAND_API_HOST", "SOTABAND_API_PORT", "SOTABAND_WEB_PORT"):
        monkeypatch.delenv(k, raising=False)
    app = tmp_path / "SOTABand"
    app.mkdir()
    (app / ".env.example").write_text("LLM_PROVIDER=deepseek\n", encoding="utf-8")
    monkeypatch.setattr(serve, "ROOT", app)
    cfg = serve.ensure_dotenv()
    assert (app / ".env").is_file()
    assert cfg["LLM_PROVIDER"] == "deepseek"

    # 用户手写配置：再次调用不覆盖、内容生效
    (app / ".env").write_text("LLM_PROVIDER=mimo\nLLM_API_KEY=tp-xxx\nSOTABAND_API_PORT=9001\n",
                              encoding="utf-8")
    cfg2 = serve.ensure_dotenv()
    assert cfg2["LLM_PROVIDER"] == "mimo"
    assert cfg2["LLM_API_KEY"] == "tp-xxx"
    assert serve.env_config(cfg2) == ("127.0.0.1", 9001, 8200)


def test_env_config_process_env_overrides_dotenv(monkeypatch, tmp_path):
    app = tmp_path / "SOTABand"
    app.mkdir()
    (app / ".env").write_text("SOTABAND_API_HOST=0.0.0.0\nSOTABAND_API_PORT=9001\n", encoding="utf-8")
    monkeypatch.setattr(serve, "ROOT", app)
    monkeypatch.setenv("SOTABAND_API_PORT", "9100")
    monkeypatch.delenv("SOTABAND_API_HOST", raising=False)
    monkeypatch.delenv("SOTABAND_WEB_PORT", raising=False)
    cfg = serve.load_dotenv()
    assert serve.env_config(cfg) == ("0.0.0.0", 9100, 8200)
    # --offline 等价于进程环境覆盖 .env
    (app / ".env").write_text("SOTABAND_ALLOW_ONLINE_PIP=1\n", encoding="utf-8")
    monkeypatch.setenv("SOTABAND_ALLOW_ONLINE_PIP", "0")
    assert serve._cfg_get(serve.load_dotenv(), "SOTABAND_ALLOW_ONLINE_PIP") == "0"


def test_ensure_dotenv_packaged_template_name(monkeypatch, tmp_path):
    app = tmp_path / "SOTABand"
    app.mkdir()
    (app / "env.example").write_text("LLM_PROVIDER=deepseek\n", encoding="utf-8")  # 发布包内模板名
    monkeypatch.setattr(serve, "ROOT", app)
    cfg = serve.ensure_dotenv()
    assert (app / ".env").is_file()
    assert cfg["LLM_PROVIDER"] == "deepseek"


def test_run_dir_dev_vs_packaged(monkeypatch, tmp_path):
    monkeypatch.delenv("SOTABAND_RUN_DIR", raising=False)
    monkeypatch.delenv("SOTABAND_HOME", raising=False)
    app = tmp_path / "pkg" / "SOTABand"
    app.mkdir(parents=True)
    monkeypatch.setattr(serve, "ROOT", app)
    assert serve.run_dir() == app / ".run"  # 开发布局

    (tmp_path / "pkg" / "runtime").mkdir()
    assert serve.run_dir() == tmp_path / "pkg" / "SB-USER" / ".run"  # 发布包布局

    monkeypatch.setenv("SOTABAND_RUN_DIR", str(tmp_path / "custom-run"))
    assert serve.run_dir() == tmp_path / "custom-run"


def test_health_url_probe_host():
    assert serve._health_url("0.0.0.0", 8201) == "http://127.0.0.1:8201/api/health"
    assert serve._health_url("127.0.0.1", 9000) == "http://127.0.0.1:9000/api/health"


def test_launcher_template_is_posix_safe_and_does_not_export_config():
    tpl = serve.__dict__.get("LAUNCHER")
    if tpl is None:
        from scripts import pack_release

        tpl = pack_release.LAUNCHER
    assert "set -eu" in tpl
    assert "export SOTABAND_HOME" not in tpl and "export SOTABAND_ALLOW_ONLINE_PIP" not in tpl
    assert "dirname" not in tpl
    assert "scripts/serve.py" in tpl


def test_allow_online_pip_env_alias(monkeypatch):
    from config.settings import _allow_online_pip

    monkeypatch.delenv("SOTABAND_ALLOW_ONLINE_PIP", raising=False)
    monkeypatch.delenv("ALLOW_ONLINE_PIP", raising=False)
    assert _allow_online_pip() is True
    monkeypatch.setenv("ALLOW_ONLINE_PIP", "0")
    assert _allow_online_pip() is False
    monkeypatch.setenv("SOTABAND_ALLOW_ONLINE_PIP", "1")
    assert _allow_online_pip() is True
