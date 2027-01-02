"""Adapter 配置读取：只认项目根 .env.robot.local 里的网关地址与令牌（不区分模拟/真实环境）。

规则：
- 唯一配置源是项目根 `.env.robot.local` 的 ROBOT_GATEWAY_URL / ROBOT_TOKEN；
  不读进程环境变量（令牌不随环境传播），显式参数仅供直接调用/测试覆盖。
- 缺失网关地址或令牌直接报错；网关令牌按值使用，不按文件路径读取或校验。
- RobotConfig 的 repr 不包含令牌，避免打进日志/异常信息。
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import config  # noqa: E402


def _load_serve_script():
    spec = importlib.util.spec_from_file_location(
        "sotaband_serve_script", ROOT / "scripts" / "serve.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_env(tmp_path: Path, text: str) -> Path:
    p = tmp_path / ".env.robot.local"
    p.write_text(text, encoding="utf-8")
    return p


def test_missing_gateway_url_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("ROBOT_GATEWAY_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("ROBOT_TOKEN", "from-env")
    with pytest.raises(config.ConfigError) as exc:
        config.load(env_file=tmp_path / "missing.env")
    assert "网关地址" in str(exc.value)


def test_missing_token_raises(tmp_path):
    env_file = _write_env(tmp_path, "ROBOT_GATEWAY_URL=http://127.0.0.1:8088\n")
    with pytest.raises(config.ConfigError) as exc:
        config.load(env_file=env_file)
    assert "令牌" in str(exc.value)


def test_env_file_values_used(tmp_path, monkeypatch):
    # 进程环境里放一份干扰值，确认不会被采用：配置只认 .env
    monkeypatch.setenv("ROBOT_GATEWAY_URL", "http://10.0.0.9:9999")
    monkeypatch.setenv("ROBOT_TOKEN", "env-token")
    env_file = _write_env(
        tmp_path,
        "# 注释行\n"
        "LLM_API_KEY=irrelevant\n"
        "ROBOT_GATEWAY_URL = http://10.0.0.1:8088/   # 行内注释\n"
        'ROBOT_TOKEN="file token"\n',
    )
    cfg = config.load(env_file=env_file)
    assert cfg.gateway_url == "http://10.0.0.1:8088"
    assert cfg.token == "file token"


def test_single_quoted_token_and_hash_inside_quotes(tmp_path):
    env_file = _write_env(
        tmp_path,
        "ROBOT_GATEWAY_URL='http://127.0.0.1:8088'\n"
        "ROBOT_TOKEN='p@ss#word'\n",
    )
    cfg = config.load(env_file=env_file)
    assert cfg.gateway_url == "http://127.0.0.1:8088"
    assert cfg.token == "p@ss#word"


def test_accepts_any_gateway_url(tmp_path):
    """任意网关地址+令牌都按同一套逻辑使用（本地假网关只需填地址+端口与令牌值）。"""
    cfg = config.load(gateway_url="http://127.0.0.1:18088", token="local-token",
                      env_file=tmp_path / "missing.env")
    assert cfg.gateway_url == "http://127.0.0.1:18088"
    assert cfg.token == "local-token"


def test_token_value_is_not_a_file_path(tmp_path):
    missing = tmp_path / "missing.env"
    cfg = config.load(gateway_url="http://127.0.0.1:8088", token="root", env_file=missing)
    assert cfg.token == "root"
    # 即使值长得像不存在的文件路径，也照样当令牌用，不做文件校验
    cfg2 = config.load(gateway_url="http://127.0.0.1:8088",
                       token="/no/such/token.file", env_file=missing)
    assert cfg2.token == "/no/such/token.file"


def test_priority_param_over_env_file(tmp_path):
    env_file = _write_env(
        tmp_path,
        "ROBOT_GATEWAY_URL=http://10.0.0.1:8088\nROBOT_TOKEN=file-token\n",
    )
    cfg = config.load(gateway_url="http://10.0.0.2:8088", env_file=env_file)
    assert cfg.gateway_url == "http://10.0.0.2:8088"
    assert cfg.token == "file-token"

    cfg2 = config.load(gateway_url="http://10.0.0.2:8088", token="param-token",
                       env_file=env_file)
    assert cfg2.token == "param-token"


def test_rejects_non_http_url(tmp_path):
    env_file = _write_env(tmp_path, "")
    with pytest.raises(config.ConfigError) as exc:
        config.load(gateway_url="127.0.0.1:8088", token="t", env_file=env_file)
    assert "http" in str(exc.value)


@pytest.mark.parametrize("bad_url", [
    "http://127.0.0.1:8088/extra",
    "http://user:pass@127.0.0.1:8088",
    "http://127.0.0.1:8088?a=1",
    "http://127.0.0.1:8088#frag",
])
def test_rejects_url_with_path_userinfo_query_or_fragment(tmp_path, bad_url):
    env_file = _write_env(tmp_path, "")
    with pytest.raises(config.ConfigError) as exc:
        config.load(gateway_url=bad_url, token="t", env_file=env_file)
    assert "origin" in str(exc.value)


@pytest.mark.parametrize("bad_url", [
    "http://127.0.0.1:abc",
    "http://127.0.0.1:99999",
])
def test_rejects_invalid_port(tmp_path, bad_url):
    env_file = _write_env(tmp_path, "")
    with pytest.raises(config.ConfigError) as exc:
        config.load(gateway_url=bad_url, token="t", env_file=env_file)
    assert "端口" in str(exc.value)


def test_env_template_file_exists_and_has_no_secret():
    tmpl = ROOT / "resources" / "tools" / "_robot" / ".env.robot.local.example"
    assert tmpl.is_file()
    parsed = config.read_env_file(tmpl)
    assert "ROBOT_GATEWAY_URL" in parsed
    assert parsed.get("ROBOT_TOKEN") == ""


def test_hmtd_ws_default_on_and_not_configurable_via_env_file(tmp_path):
    base = "ROBOT_GATEWAY_URL=http://127.0.0.1:8088\nROBOT_TOKEN=t\n"
    # 只读遥测 WebSocket 叠加是内部默认行为，不作为 .env 配置项（写了也不生效）
    env_file = _write_env(tmp_path, base + "ROBOT_HMTD_WS=0\n")
    assert config.load(env_file=env_file).hmtd_ws is True
    # 仅直接调用/测试可显式关闭
    assert config.load(env_file=env_file, hmtd_ws=False).hmtd_ws is False


def test_repr_does_not_leak_token(tmp_path):
    env_file = _write_env(
        tmp_path, "ROBOT_GATEWAY_URL=http://127.0.0.1:8088\nROBOT_TOKEN=super-secret-token\n"
    )
    cfg = config.load(env_file=env_file)
    text = repr(cfg)
    assert "super-secret-token" not in text
    assert cfg.gateway_url in text


def test_default_env_file_uses_sotaband_root(tmp_path, monkeypatch):
    monkeypatch.setenv("SOTABAND_ROOT", str(tmp_path))
    assert config.default_env_file() == tmp_path / ".env.robot.local"


def test_default_env_file_falls_back_to_shared_lib_root(monkeypatch):
    monkeypatch.delenv("SOTABAND_ROOT", raising=False)
    assert config.default_env_file() == ROOT / ".env.robot.local"


def test_settings_does_not_export_robot_keys(tmp_path):
    """settings 加载 .env 时不读取 .env.robot.local（令牌不经环境传播）。"""
    (tmp_path / ".env").write_text("LLM_API_KEY=business\n", encoding="utf-8")
    (tmp_path / ".env.robot.local").write_text(
        "ROBOT_GATEWAY_URL=http://127.0.0.1:8088\n"
        "ROBOT_TOKEN=super-secret-token\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items()
           if k not in ("ROBOT_GATEWAY_URL", "ROBOT_TOKEN", "LLM_API_KEY")}
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "import config.settings as cfg\n"
        "cfg._ROOT = Path(sys.argv[1])\n"
        "cfg._load_dotenv()\n"
        "assert os.getenv('LLM_API_KEY') == 'business'\n"
        "assert not os.getenv('ROBOT_GATEWAY_URL')\n"
        "assert not os.getenv('ROBOT_TOKEN')\n"
    )
    subprocess.run([sys.executable, "-c", code, str(tmp_path)],
                   cwd=str(ROOT), env=env, check=True, timeout=20)


def test_serve_does_not_check_or_block_on_robot_env(tmp_path, monkeypatch):
    """serve.py 保持平台通用性，不包含机器人专属环境校验也不阻塞平台启动。"""
    serve = _load_serve_script()
    monkeypatch.setattr(serve, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("SOTABAND_API_PORT=8201\n", encoding="utf-8")
    (tmp_path / ".env.robot.local").write_text(
        "ROBOT_GATEWAY_URL=http://127.0.0.1:8088\n"
        "ROBOT_TOKEN=super-secret-token\n",
        encoding="utf-8",
    )
    cfg = serve.load_dotenv()
    assert cfg["SOTABAND_API_PORT"] == "8201"
    assert "ROBOT_GATEWAY_URL" not in cfg
    assert not hasattr(serve, "_check_robot_env")
    src = (ROOT / "scripts" / "serve.py").read_text(encoding="utf-8")
    assert '"--token"' not in src and '"--gateway"' not in src
    assert "_ROBOT_ENV_KEYS" not in src
