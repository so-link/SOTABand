"""prepare_cli.py 的参数装配必须与 tool._submit_prepare 组装的 command 一致。

两处各自维护一份 flag 清单：tool.py 组装 command，prepare_cli.py 声明 argparse。
漂移时只有任务真跑起来才炸（argparse 报 unknown argument），所以这里锁住双向
覆盖：command 用到的每个 flag CLI 都声明，CLI 标了 required 的参数 command 都传。

required 集合必须从 CLI 源码解析，不能手写常量——否则把 ``--progress`` 改成
``required=True`` 时测试不会红，等于没锁。
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

pytest.importorskip("PIL", reason="划分前校验依赖 Pillow")

ROOT = Path(__file__).resolve().parents[1]
IMPL = ROOT / "resources" / "tools" / "implementations" / "dataset-prepare"
TOOL_PY = IMPL / "tool.py"
CLI_PY = IMPL / "prepare_cli.py"


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("dp_cli_under_test", TOOL_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def cli_flags():
    src = CLI_PY.read_text(encoding="utf-8")
    return set(re.findall(r'add_argument\(\s*"(--[A-Za-z0-9-]+)"', src))


@pytest.fixture(scope="module")
def cli_required():
    """CLI 里真正标了 required=True 的 flag，从源码解析。"""
    src = CLI_PY.read_text(encoding="utf-8")
    return set(re.findall(
        r'add_argument\(\s*"(--[A-Za-z0-9-]+)"[^)]*required=True', src))


def _jpeg(path: Path) -> None:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (16, 16), (10, 20, 30)).save(path, format="JPEG")


def _command(tool, monkeypatch, tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    _jpeg(src / "a.jpg")
    (src / "a.txt").write_text("0 0.5 0.5 0.2 0.2\n", encoding="utf-8")

    monkeypatch.setattr(tool, "_resolve_dataset",
                        lambda value: ({"id": "ds", "name": "ds"}, src))
    monkeypatch.setattr(tool, "_call_api", lambda *a, **k: {})
    monkeypatch.setattr(tool, "_tool_python", lambda: "python")

    def fake_out_dir(*parts):
        d = out.joinpath(*parts)
        d.mkdir(parents=True, exist_ok=True)
        return d

    monkeypatch.setattr(tool, "_out_dir", fake_out_dir)

    res = tool.execute(dataset="ds", ratios="0.7/0.2/0.1", seed="7",
                       names="0:cat")
    assert res["status"] == "success", res.get("message")
    return res["data"]["task_request"]["command"]


def test_cli_declares_every_flag_used_by_command(tool, cli_flags, monkeypatch, tmp_path):
    command = _command(tool, monkeypatch, tmp_path)
    used = {arg for arg in command if arg.startswith("--")}

    missing = used - cli_flags
    assert not missing, f"command 用到但 prepare_cli.py 未声明: {sorted(missing)}"


def test_command_passes_every_required_cli_arg(tool, cli_required, monkeypatch, tmp_path):
    """CLI 标了 required 的参数，command 必须传，否则 argparse 直接退出。"""
    assert cli_required, "没解析出任何 required 参数，正则或 CLI 写法变了"
    command = _command(tool, monkeypatch, tmp_path)
    used = {arg for arg in command if arg.startswith("--")}

    missing = cli_required - used
    assert not missing, f"CLI 必填但 command 未传: {sorted(missing)}"


def test_run_id_reaches_the_cli(tool, monkeypatch, tmp_path):
    """run_id 必须经 command 传到 CLI，否则进度帧无 run_id、任务卡会读上一轮的帧。"""
    command = _command(tool, monkeypatch, tmp_path)
    assert "--run-id" in command
    run_id = command[command.index("--run-id") + 1]
    assert run_id.startswith("prepare-")


def test_cli_loads_tool_in_clean_interpreter(tmp_path):
    """CLI 必须在只给 SOTABAND_ROOT 的独立解释器里能加载 tool.py。

    prepare_cli.py 用 importlib 动态加载 tool.py，tool.py 顶层 import
    ``resources.tools._yolo.datasets``、函数内 import ``_vision.dataset_preflight``；
    而 check_tool_env 跳过 tool.py、只看到 CLI 自己的标准库 import，这条链路在
    环境检查里完全不可见。cwd 是用户目录、解释器可能没装项目，只有 worker 注入的
    SOTABAND_ROOT 能让模板头把项目根插进 sys.path。

    用一个必然失败的数据集名跑真实子进程：argparse 通过 → _load_tool() 执行到
    → 共享库 import 成功才会走到「未找到数据集」这条业务失败。import 挂了就直接
    ModuleNotFoundError，断言能区分两者。
    """
    # PYTHONPATH 若指向项目根，共享库会绕过 SOTABAND_ROOT 直接被 import，
    # 测试就成了假通过：必须连同 TOOL_DIR 一起剔除。
    env = {k: v for k, v in os.environ.items()
           if k not in ("TOOL_DIR", "PYTHONPATH")}
    env["SOTABAND_ROOT"] = str(ROOT)
    env["SOTABAND_HOME"] = str(tmp_path)
    env["SOTABAND_USER_ID"] = "0"
    env["SOTABAND_USER_HOME"] = str(tmp_path / "0")

    result_path = tmp_path / "out" / "result.json"
    proc = subprocess.run(
        [sys.executable, str(CLI_PY),
         "--dataset", "__no_such_dataset__",
         "--ratios", "0.7/0.2/0.1",
         "--result", str(result_path)],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, check=False,
        encoding="utf-8", errors="replace", timeout=120,
    )

    assert result_path.is_file(), (
        f"CLI 没写出 result.json，说明 _load_tool() 之前就挂了\n"
        f"stderr:\n{(proc.stderr or '')[-2000:]}")
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    message = str(payload.get("message") or "")
    assert payload.get("status") == "failed"
    assert "ModuleNotFoundError" not in message and "ImportError" not in message, (
        f"共享库 import 失败：{message}")
    assert "未找到数据集" in message or "数据集" in message, message
