#!/usr/bin/env python3
"""
SOTABand 一键安装 / 启动 / 生命周期管理脚本（Windows / macOS / Linux）

用法:
    python scripts/serve.py setup        # 仅安装环境（venv + Python 依赖 + 前端构建；
                                         #   默认最小运行态：不全量播种、不全量装工具依赖）
    python scripts/serve.py dev          # 开发模式：安装(缺什么装什么) + 前后端热更新（前台）
    python scripts/serve.py start        # 部署模式：后台常驻（幂等；断开 SSH 仍运行），
                                         #   后端托管 frontend/dist，单入口 = SOTABAND_API_PORT
    python scripts/serve.py foreground   # 部署模式前台运行（供 Docker / systemd 使用）
    python scripts/serve.py stop         # 停止由本脚本启动的服务（幂等）
    python scripts/serve.py status       # 查看运行状态（0=运行中，3=未运行，1=异常）
    python scripts/serve.py restart      # 重启后台服务

可选参数:
    --seed-all          显式全量播种出厂资源（工具/Agent/数据集/模型 → SB-USER/100）
    --install-all-tools 显式给全部工具预装依赖（旧行为；耗时且占空间）
    --skip-tools        兼容旧参数：跳过全量工具依赖检查（现为默认）
    --with-yolo         准备 YOLO 训练专用环境 envs/yolo（默认跳过，需 Python 3.11）
    --yolo-gpu          YOLO 环境装 GPU 版 torch（需同时 --with-yolo）
    --rebuild-frontend  强制重新构建前端（start / foreground）
    --offline           本次运行强制禁止联网安装（SOTABAND_ALLOW_ONLINE_PIP=0，仅用本地 wheelhouse）
    --mirror <url>      pip/uv 统一镜像源 URL（如 https://pypi.tuna.tsinghua.edu.cn/simple）

端口与监听地址在仓库根目录 .env 中配置:
    SOTABAND_API_HOST / SOTABAND_API_PORT   后端（默认 127.0.0.1:8201）
    SOTABAND_WEB_PORT                       前端开发服务器（仅 dev 模式，默认 8200）
"""

import argparse
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV = ROOT / "venv"
RUN_DIR = ROOT / ".run"  # 兼容旧引用；实际运行目录请走 run_dir()
IS_WIN = os.name == "nt"

# Windows 控制台默认 GBK，编不了 ⚠ 这类字符；输出被重定向到文件时同样如此。
# print 抛 UnicodeEncodeError 会直接打断安装流程（曾把「工具依赖检查失败」的
# 提示变成崩溃）。与 app/main.py 同一处理：切 UTF-8，编不出的字符降级替换。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass


def info(msg: str):
    print(f"\033[36m[serve]\033[0m {msg}", flush=True)


def ok(msg: str):
    print(f"\033[32m[ ok ]\033[0m {msg}", flush=True)


def fail(msg: str) -> None:
    print(f"\033[31m[fail]\033[0m {msg}", flush=True)
    sys.exit(1)


def run(cmd, cwd=None, check=True, quiet=False, env=None) -> int:
    if not quiet:
        info("$ " + " ".join(str(c) for c in cmd))
    proc = subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, check=False)
    if check and proc.returncode != 0:
        fail(f"命令失败 (exit {proc.returncode}): {' '.join(str(c) for c in cmd)}")
    return proc.returncode


# ── .env、路径与环境 ──────────────────────────────────────────

def load_dotenv() -> dict:
    out = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            t = line.strip()
            if not t or t.startswith("#") or "=" not in t:
                continue
            k, _, v = t.partition("=")
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def ensure_dotenv() -> dict:
    """首启零配置：.env 缺失时从 .env.example 生成默认配置并继续启动。

    已存在的 .env 绝不覆盖；优先级仍为 进程环境变量 > .env > 默认值。
    """
    env_file = ROOT / ".env"
    if not env_file.exists():
        # 开发仓库用 .env.example；发布包内随包模板名为 env.example
        example = next((p for p in (ROOT / ".env.example", ROOT / "env.example") if p.is_file()), None)
        if example is not None:
            shutil.copy(example, env_file)
            info(f"⚠ 未找到 .env，已从 {example.name} 生成默认配置（单用户模式）。"
                 "请在 .env 中填入 LLM Provider 与 API Key 后使用对话/生成功能")
        else:
            info("⚠ 未找到 .env 配置模板，使用默认配置启动（未配置 LLM Key）")
    return load_dotenv()


def _cfg_get(cfg: dict, key: str, default: str = "") -> str:
    """配置取值：进程环境变量 > .env > 默认值。"""
    env = os.environ.get(key)
    if env is not None and env.strip() != "":
        return env.strip()
    val = cfg.get(key)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    return default


def env_config(env_cfg: dict | None = None) -> tuple[str, int, int]:
    cfg = load_dotenv() if env_cfg is None else env_cfg
    host = _cfg_get(cfg, "SOTABAND_API_HOST", "127.0.0.1")
    api_port = int(_cfg_get(cfg, "SOTABAND_API_PORT", "8201"))
    web_port = int(_cfg_get(cfg, "SOTABAND_WEB_PORT", "8200"))
    return host, api_port, web_port


def run_dir() -> Path:
    """运行状态目录（pid / 日志 / 锁）。

    优先 SOTABAND_RUN_DIR；发布包布局（<项目根父目录>/runtime 存在）默认落
    <SB-USER>/.run（升级覆盖代码目录不丢状态）；开发仓库沿用 <项目根>/.run。
    """
    override = os.environ.get("SOTABAND_RUN_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if (ROOT.parent / "runtime").is_dir():
        home = _cfg_get(load_dotenv(), "SOTABAND_HOME")
        base = Path(home).expanduser() if home else ROOT.parent / "SB-USER"
        return base / ".run"
    return ROOT / ".run"


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if IS_WIN else "bin/python")


def npm_exe() -> str:
    exe = shutil.which("npm.cmd" if IS_WIN else "npm") or shutil.which("npm")
    if not exe:
        fail("未找到 npm。请先安装 Node.js >= 18：https://nodejs.org/")
    return exe


def _probe_host(host: str) -> str:
    return "127.0.0.1" if host in ("0.0.0.0", "::", "") else host


def port_free(host: str, port: int) -> bool:
    probe = _probe_host(host)
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((probe, port)) != 0


def wait_http(url: str, timeout: float = 30.0) -> bool:
    import urllib.request

    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(0.5)
    return False


def _health_url(host: str, api_port: int) -> str:
    return f"http://{_probe_host(host)}:{api_port}/api/health"


# ── 安装步骤 ─────────────────────────────────────────────────

def _install_allowed() -> bool:
    # 引导阶段可能还没安装项目，策略模块仅使用标准库。
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from core.resource.deps import _check_install_allowed

    try:
        _check_install_allowed()
    except PermissionError:
        return False
    return True


def step_venv() -> Path:
    py = venv_python()
    if py.exists():
        ok(f"虚拟环境已存在: {VENV}")
        return py
    if not _install_allowed():
        fail("禁止在线安装，请预先准备项目 venv")
    if sys.version_info < (3, 11):  # noqa: UP036 - 安装前可能运行在旧版 Python 上
        fail(f"需要 Python >= 3.11，当前 {sys.version.split()[0]}。macOS: brew install python@3.12")
    info("创建虚拟环境 venv/ ...")
    if (ROOT.parent / "runtime").is_dir():
        # 发布包不携带 pip/ensurepip，依赖统一由包内 uv 安装
        run([sys.executable, "-m", "venv", "--without-pip", VENV])
    else:
        run([sys.executable, "-m", "venv", VENV])
    ok("虚拟环境已创建")
    return venv_python()


def step_pip_config(py: Path, mirror: str | None):
    if not _install_allowed():
        return
    # 镜像源兜底：uv 侧索引由 main() 注入 UV_DEFAULT_INDEX 统一传导，
    # 这里保证用户手动使用 venv 内 pip 时同样走镜像
    # venv 内 pip 配置路径: Windows 为 venv\pip.ini，Unix 为 venv/pip.conf
    target = VENV / ("pip.ini" if IS_WIN else "pip.conf")
    if target.exists():
        ok(f"pip 配置已存在: {target}")
        return
    if mirror:
        target.write_text(f"[global]\nindex-url = {mirror}\n", encoding="utf-8")
        ok(f"已写入 pip 镜像源: {mirror}（{target}）")
    else:
        from core.resource.deps import local_only

        if local_only():
            ok("离线模式：跳过 PyPI 直连探测")
            return
        # 探测 PyPI 直连性，不通则给出可操作的提示
        try:
            import urllib.request

            urllib.request.urlopen("https://pypi.org/simple/", timeout=5)
            ok("PyPI 直连正常")
        except OSError:
            info("⚠ 无法访问 pypi.org，若安装失败请重跑并加: --mirror https://pypi.tuna.tsinghua.edu.cn/simple")


_CORE_PY_MODULES = ("fastapi", "uvicorn", "openai", "filelock", "httpx")
# 需求描述引用文件提取用（Excel / PDF）；缺失时功能降级为文字说明，不阻塞启动
_FILE_PARSE_PY_MODULES = ("openpyxl", "pypdf")


def _modules_installed(py: Path, modules: tuple[str, ...]) -> bool:
    """用目标解释器探测模块是否已装（存在性探测，不真实 import）"""
    code = (
        "import importlib.util, sys; "
        f"sys.exit(0 if all(importlib.util.find_spec(m) for m in {modules!r}) else 1)"
    )
    try:
        return subprocess.run(
            [str(py), "-c", code], capture_output=True, timeout=30, check=False
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def deps_installed(py: Path) -> bool:
    """用目标解释器探测后端核心依赖是否已装（存在性探测，不真实 import）"""
    modules = _CORE_PY_MODULES + (("tzdata",) if IS_WIN else ())
    return _modules_installed(py, modules)


def file_parse_deps_installed(py: Path) -> bool:
    """探测引用文件内容提取依赖（openpyxl / pypdf）是否已装"""
    return _modules_installed(py, _FILE_PARSE_PY_MODULES)


def _deps_fingerprint() -> str:
    """平台依赖指纹：发布包取 manifest.deps_fingerprint；开发仓库取 pyproject 哈希。"""
    manifest = ROOT.parent / "manifest.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            fp = str(data.get("deps_fingerprint") or "").strip()
            if fp:
                return fp
        except (OSError, ValueError):
            pass
    pyproject = ROOT / "pyproject.toml"
    if pyproject.is_file():
        try:
            return hashlib.sha256(pyproject.read_bytes()).hexdigest()[:16]
        except OSError:
            return ""
    return ""


def _deps_marker() -> Path:
    return VENV / ".sotaband-deps.json"


def _read_deps_marker() -> str | None:
    p = _deps_marker()
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return str(data.get("fingerprint") or "")
    except (OSError, ValueError):
        return ""


def _write_deps_marker(fingerprint: str) -> None:
    try:
        _deps_marker().write_text(
            json.dumps({"fingerprint": fingerprint}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def step_python_deps(py: Path, skip_tools: bool, mirror: str = "",
                     install_all_tools: bool = False):
    # uv 是唯一的包管理面：缺失时先 venv 内 pip 引导，之后全部安装经 uv
    if not _install_allowed():
        if not deps_installed(py):
            hint = "（Windows 需包含 tzdata）" if IS_WIN else ""
            fail(f"禁止在线安装，项目依赖未就绪，请预装依赖{hint}")
        if not file_parse_deps_installed(py):
            info("⚠ 缺少 openpyxl/pypdf：引用文件（Excel/PDF）内容提取暂不可用，其余功能不受影响")
        info("禁止在线安装，沿用预装环境，跳过工具依赖同步")
        return
    from core.resource import deps as _deps
    from core.resource.deps import _check_install_allowed, ensure_uv, uv_env

    uv = ensure_uv(str(py), mirror=mirror or "")
    ok(f"uv 就绪: {uv}")
    fingerprint = _deps_fingerprint()
    recorded = _read_deps_marker()
    manifest_exists = (ROOT.parent / "manifest.json").is_file()
    needs_install = (
        not deps_installed(py)
        or not file_parse_deps_installed(py)
        or bool(fingerprint and recorded != fingerprint and (recorded is not None or manifest_exists))
    )
    if not needs_install:
        ok("Python 依赖已安装（跳过安装）")
        if fingerprint and recorded is None:
            _write_deps_marker(fingerprint)
    else:
        # 发布包只装运行时依赖；开发仓库保留 dev 依赖（pytest/ruff 等）
        pkg_spec = "." if (ROOT.parent / "runtime").is_dir() else ".[dev]"
        info(f"安装 Python 依赖（uv pip install -e '{pkg_spec}'）...")
        _check_install_allowed()
        code = run([uv, "pip", "install", "-e", pkg_spec, "--python", str(py),
                    *_deps.uv_source_args()], cwd=ROOT, env=uv_env(), check=False)
        if isinstance(code, int) and code != 0 and _deps.wheelhouse_dirs() and not _deps.local_only():
            info("联网安装失败，改用本地 wheelhouse 离线安装重试 ...")
            code = run([uv, "pip", "install", "-e", pkg_spec, "--python", str(py),
                        *_deps.uv_source_args(force_offline=True)],
                       cwd=ROOT, env=uv_env(), check=False)
        if isinstance(code, int) and code != 0:
            fail(f"Python 依赖安装失败 (exit {code})")
        ok("Python 依赖安装完成")
        _write_deps_marker(fingerprint)
    if skip_tools or not install_all_tools:
        info("最小运行态：跳过全量工具依赖检查（在工具空间添加工具时按需安装；"
             "如需全量预装加 --install-all-tools）")
        return
    info("检查工具运行环境（uv 初始化各工具独立 .venv，首次较久）...")
    code = run([py, "scripts/check_tool_env.py", "--auto"], cwd=ROOT, check=False)
    if code != 0:
        info("⚠ 部分工具依赖安装失败，可稍后手动重试: python scripts/check_tool_env.py --auto")
    else:
        ok("工具运行环境就绪")


def step_frontend_install():
    frontend = ROOT / "frontend"
    if (frontend / "node_modules").exists():
        ok("前端依赖已安装（跳过 npm install）")
    else:
        info("安装前端依赖（npm install）...")
        run([npm_exe(), "install"], cwd=frontend)
        ok("前端依赖安装完成")


def _frontend_dist_ready() -> bool:
    return (ROOT / "frontend" / "dist" / "index.html").is_file()


def step_frontend_build(rebuild: bool):
    """构建前端产物；dist 已存在且未要求重建时不调用 npm（无需 Node 运行时/依赖）。"""
    frontend = ROOT / "frontend"
    if not rebuild and _frontend_dist_ready():
        ok("前端已构建（如需重建加 --rebuild-frontend）")
        return
    step_frontend_install()
    info("构建前端（npm run build）...")
    run([npm_exe(), "run", "build"], cwd=frontend)
    ok("前端构建完成")


def step_seed(py: Path):
    """播种出厂资源：resources/ → SB-USER/100/（工具 / Agent / 数据集）。

    运行期资源解析只认 [私有根, 系统根]，resources/ 不参与读取。少了这一步
    平台照样能启动，但工具仓库和数据集全是空的，界面上看不出原因。
    脚本本身幂等，已导入的条目会跳过。
    """
    info("播种出厂资源（工具 / Agent / 数据集 → 系统用户目录）...")
    code = run([py, "scripts/seed_system_resources.py"], cwd=ROOT,
               check=False, quiet=True)
    if code != 0:
        info("⚠ 资源播种未完成，可手动重试: python scripts/seed_system_resources.py")
    else:
        ok("出厂资源就绪")


def step_yolo(gpu: bool, mirror: str, skip: bool, gpu_source: str = "mirror"):
    """创建 YOLO 训练专用环境 envs/yolo（默认 CPU 版 torch）。

    GPU 版含 CUDA 运行时，装完约 5 GB；CPU 版不装这些库，小一个量级。
    只服务 yolo-train / yolo-infer，--skip-yolo 跳过时其余功能不受影响。
    该环境要求 Python 3.11，版本不符时脚本 fail-fast，这里降级为提示，
    不让整个安装流程中断。
    """
    if not _install_allowed():
        info("禁止在线安装，跳过 YOLO 环境准备")
        return
    if skip:
        info("已跳过 YOLO 环境（默认最小安装；需要 YOLO 工具请加 --with-yolo）")
        return
    # 环境已存在就一律不动：这里按默认参数重装会把已有的 GPU 版静默换成
    # CPU 版（曾实际发生）。切换变体是显式操作，不经一键安装。
    yolo_py = ROOT / "envs" / "yolo" / ("Scripts/python.exe" if IS_WIN else "bin/python")
    if yolo_py.exists():
        info("YOLO 环境已存在，跳过安装（切换 CPU/GPU 版请手动 --recreate 重建）")
        step_yolo_weights()
        return
    hint = "含 CUDA 运行时，约 5 GB" if gpu else "不含 CUDA 库，1 GB 以内"
    info(f"准备 YOLO 训练环境（{'GPU/cu128' if gpu else 'CPU'} 版 torch，{hint}）...")
    cmd = [sys.executable, "scripts/setup_yolo_env.py"]
    if gpu:
        cmd.append("--gpu")
        if gpu_source != "mirror":
            # 默认走镜像（实测 16 MB/s），只有显式要求时才切官方源
            cmd += ["--gpu-source", gpu_source]
    if mirror:
        cmd += ["--mirror", mirror]
    code = run(cmd, cwd=ROOT, check=False)
    if code != 0:
        info("⚠ YOLO 环境未就绪（不影响其他功能；该环境要求 Python 3.11）。手动重试: "
             + " ".join(str(c) for c in cmd))
    else:
        ok(f"YOLO 环境就绪（{'GPU' if gpu else 'CPU'}）")
        step_yolo_weights()


def step_yolo_weights():
    """补齐 YOLO 预训练权重（*.pt 不进 git，新机器必须单独拉）。

    失败不阻塞安装：训练工具运行时会再尝试一次，并给出可操作的补救方式。
    权重就位后同步一份到 envs/yolo/assets —— ultralytics 的 AMP check 按
    cwd 找 yolo11n.pt，那一步不联网。
    """
    weight = ROOT / "resources" / "models" / "pretrained" / "yolo11n.pt"
    py = ROOT / "envs" / "yolo" / ("Scripts/python.exe" if IS_WIN else "bin/python")
    if weight.exists():
        ok(f"预训练权重已存在: {weight.name}")
    elif not py.exists():
        info("⚠ 跳过权重下载：YOLO 环境不可用")
        return
    else:
        info("下载预训练权重 yolo11n.pt ...")
        if run([py, "scripts/fetch_yolo11_weights.py"], cwd=ROOT, check=False) != 0:
            info("⚠ 权重下载失败（不影响其他功能）。训练工具运行时会再次尝试；"
                 f"也可手动重试: {py} scripts/fetch_yolo11_weights.py")
            return
        ok("预训练权重就绪")

    assets = ROOT / "envs" / "yolo" / "assets"
    try:
        assets.mkdir(parents=True, exist_ok=True)
        dst = assets / weight.name
        if not dst.exists() or dst.stat().st_size != weight.stat().st_size:
            shutil.copy2(weight, dst)
    except Exception as exc:  # noqa: BLE001 - 预置失败不影响主流程
        info(f"⚠ 权重预置到 assets 失败: {exc}")


# ── 进程 / 状态管理 ─────────────────────────────────────────

def spawn(cmd, cwd, log_path: Path, env) -> subprocess.Popen:
    kwargs = {}
    if IS_WIN:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as log:
        return subprocess.Popen([str(c) for c in cmd], cwd=cwd, stdout=log, stderr=subprocess.STDOUT, env=env, **kwargs)


def kill_tree(pid: int):
    """终止整个进程树（spawn 时子进程是独立组长，按进程组杀，避免残留）"""
    if IS_WIN:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False)
        return
    # 注意：不能用 getpgid(pid) 取组——组长（如 npm 包装进程）先退出时 getpgid 会失败，
    # 但只要进程组还有成员，killpg(pid) 依然有效（spawn 时 start_new_session 保证 pgid == pid）
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    for _ in range(50):
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _pidfile() -> Path:
    return run_dir() / "pids.txt"


def _read_pids() -> list[int]:
    f = _pidfile()
    if not f.exists():
        return []
    out = []
    try:
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.isdigit():
                out.append(int(line))
    except OSError:
        return []
    return out


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WIN:
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            code = ctypes.c_ulong()
            good = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return bool(good) and code.value == 259  # STILL_ACTIVE
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _alive_pids() -> list[int]:
    return [p for p in _read_pids() if _pid_alive(p)]


def _running_healthy(host: str, api_port: int, timeout: float = 2.0) -> list[int] | None:
    pids = _alive_pids()
    if pids and wait_http(_health_url(host, api_port), timeout=timeout):
        return pids
    return None


@contextmanager
def _start_lock():
    """跨进程串行化 bootstrap / 启动（POSIX flock；Windows 尽力而为）。"""
    rd = run_dir()
    rd.mkdir(parents=True, exist_ok=True)
    lock_path = rd / "start.lock"
    with open(lock_path, "a+", encoding="utf-8") as fh:
        locked = False
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            locked = True
        except (ImportError, OSError):
            if IS_WIN:
                try:
                    import msvcrt

                    fh.seek(0)
                    fh.write(" ")
                    fh.flush()
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                except Exception:  # noqa: BLE001, S110 - 尽力而为
                    pass
        try:
            yield
        finally:
            if locked:
                try:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass


def stop_managed():
    pidfile = _pidfile()
    pids = _read_pids()
    if not pidfile.exists() or not pids:
        info("没有由 serve.py 记录的运行中服务")
        pidfile.unlink(missing_ok=True)
        return
    for pid in pids:
        kill_tree(pid)
        ok(f"已停止进程组 pid {pid}")
    pidfile.unlink(missing_ok=True)


def cmd_status() -> int:
    host, api_port, _ = env_config()
    pids = _alive_pids()
    if not pids:
        info("SOTABand 未运行")
        return 3
    url = _health_url(host, api_port)
    if wait_http(url, timeout=2):
        ok(f"SOTABand 运行中: http://{host}:{api_port}（pid {', '.join(map(str, pids))}）")
        return 0
    info(f"进程存在（pid {', '.join(map(str, pids))}）但健康检查未通过: {url}")
    return 1


def _child_env(host: str, api_port: int, web_port: int) -> dict:
    from core.user_paths import USER_HOME_ROOT

    return {
        **os.environ,
        "SOTABAND_API_HOST": host,
        "SOTABAND_API_PORT": str(api_port),
        "SOTABAND_WEB_PORT": str(web_port),
        # 全链路显式注入解析后的用户目录根，避免子进程重新推导产生分叉
        "SOTABAND_HOME": str(USER_HOME_ROOT),
    }


def _backend_cmd(py: Path, host: str, api_port: int) -> list:
    # --no-proxy-headers：保持 request.client 为真实直连方（本机反向代理/隧道），
    # 否则 uvicorn 会把 X-Forwarded-For 里的外部 IP 当成客户端，导致
    # 「未登录仅允许本机」的判断失效；浏览器侧原始 Host 另由 X-Forwarded-Host 传递。
    return [py, "-m", "uvicorn", "app.main:app", "--host", host,
            "--port", api_port, "--no-proxy-headers"]


# ── 启动流程 ─────────────────────────────────────────────────

def _prepare(mode: str, skip_tools: bool, rebuild_frontend: bool, mirror: str | None,
             yolo_gpu: bool, skip_yolo: bool, yolo_source: str,
             seed_all: bool, install_all_tools: bool):
    env_cfg = ensure_dotenv()
    host, api_port, web_port = env_config(env_cfg)

    py = step_venv()
    step_pip_config(py, mirror)
    # 先播种（仅显式 --seed-all）再装工具依赖；默认最小运行态两者都跳过，
    # 工具在「添加到工具空间」时按需材料化并安装依赖。
    if seed_all:
        step_seed(py)
    else:
        info("最小运行态：跳过全量出厂资源播种（工具仓库按需材料化；如需全量加 --seed-all）")
    step_python_deps(py, skip_tools, mirror or "", install_all_tools=install_all_tools)
    step_yolo(yolo_gpu, mirror or "", skip_yolo, yolo_source)
    if mode == "start":
        step_frontend_build(rebuild_frontend)
    else:
        step_frontend_install()
    return py, host, api_port, web_port, env_cfg


def _serve_foreground(mode: str, skip_tools: bool, rebuild_frontend: bool, mirror: str | None,
                      yolo_gpu: bool = False, skip_yolo: bool = False,
                      yolo_source: str = "mirror", seed_all: bool = False,
                      install_all_tools: bool = False):
    """前台运行并接管 Ctrl+C：dev（Vite 热更新 + 后端）或 start（仅后端托管 dist）。"""
    with _start_lock():
        env_cfg = ensure_dotenv()
        host, api_port, web_port = env_config(env_cfg)
        running = _running_healthy(host, api_port, timeout=2)
        if running:
            ok(f"SOTABand 已在运行: http://{host}:{api_port}（pid {', '.join(map(str, running))}）")
            return
        if _alive_pids():
            info("检测到失效运行记录，先清理 ...")
            stop_managed()

        py, host, api_port, web_port, env_cfg = _prepare(
            mode, skip_tools, rebuild_frontend, mirror,
            yolo_gpu, skip_yolo, yolo_source, seed_all, install_all_tools,
        )

        if not port_free(host, api_port):
            fail(f"后端端口 {host}:{api_port} 已被占用。请修改 .env 的 SOTABAND_API_PORT，"
                 f"或先用 `python scripts/serve.py stop` / 手动结束占用进程")
        if mode == "dev" and not port_free("127.0.0.1", web_port):
            fail(f"前端端口 {web_port} 已被占用。请修改 .env 的 SOTABAND_WEB_PORT，或结束占用进程")

        rd = run_dir()
        rd.mkdir(parents=True, exist_ok=True)
        child_env = _child_env(host, api_port, web_port)

        backend = spawn(_backend_cmd(py, host, api_port), ROOT, rd / "backend.log", child_env)
        if not wait_http(_health_url(host, api_port), timeout=30):
            kill_tree(backend.pid)
            log = (rd / "backend.log").read_text(encoding="utf-8", errors="replace")
            fail(f"后端启动失败，日志尾部:\n{log[-1500:]}")
        ok(f"后端已启动: http://{host}:{api_port}  (日志: {rd / 'backend.log'})")

        frontend_proc = None
        if mode == "dev":
            web_cmd = [npm_exe(), "run", "dev"]
            frontend_proc = spawn(web_cmd, ROOT / "frontend", rd / "frontend.log", child_env)
            if not wait_http(f"http://127.0.0.1:{web_port}/", timeout=30):
                kill_tree(backend.pid)
                kill_tree(frontend_proc.pid)
                log = (rd / "frontend.log").read_text(encoding="utf-8", errors="replace")
                fail(f"前端启动失败，日志尾部:\n{log[-1500:]}")
            ok(f"前端已启动: http://127.0.0.1:{web_port}  (日志: {rd / 'frontend.log'}, 模式: dev)")
            _pidfile().write_text(f"{backend.pid}\n{frontend_proc.pid}\n")
            print()
            ok("SOTABand 运行中。打开浏览器访问上面的前端地址；Ctrl+C 停止全部服务。")
        else:
            _pidfile().write_text(f"{backend.pid}\n")
            print()
            ok(f"前端由后端托管，打开浏览器访问: http://{host}:{api_port}；Ctrl+C 停止服务。")

    procs = {"后端": backend}
    if frontend_proc is not None:
        procs["前端"] = frontend_proc

    def shutdown(*_):
        info("正在停止服务 ...")
        for p in procs.values():
            kill_tree(p.pid)
        _pidfile().unlink(missing_ok=True)
        sys.exit(0)

    def _handle_break(signum, frame):  # pragma: no cover - 交互信号
        shutdown()

    signal.signal(signal.SIGINT, _handle_break)
    if not IS_WIN:
        signal.signal(signal.SIGTERM, _handle_break)

    while True:
        for name, p in procs.items():
            if p.poll() is not None:
                logname = "backend.log" if name == "后端" else "frontend.log"
                log_file = run_dir() / logname
                tail = log_file.read_text(encoding="utf-8", errors="replace")[-1500:] if log_file.exists() else ""
                info(f"{name}进程退出 (exit {p.returncode})，日志尾部:\n{tail}")
                shutdown()
        time.sleep(1)


def serve(mode: str, skip_tools: bool, rebuild_frontend: bool, mirror: str | None,
          yolo_gpu: bool = False, skip_yolo: bool = False, yolo_source: str = "mirror",
          seed_all: bool = False, install_all_tools: bool = False):
    """兼容旧入口：dev/start 前台运行（现 start 默认请用后台 start，见 main）。"""
    _serve_foreground(mode, skip_tools, rebuild_frontend, mirror,
                      yolo_gpu, skip_yolo, yolo_source, seed_all, install_all_tools)


def _start_detached(skip_tools: bool, rebuild_frontend: bool, mirror: str | None,
                    yolo_gpu: bool, skip_yolo: bool, yolo_source: str,
                    seed_all: bool, install_all_tools: bool) -> int:
    """后台常驻启动（幂等）：start_new_session 脱离终端，SSH 断开不退出。"""
    with _start_lock():
        env_cfg = ensure_dotenv()
        host, api_port, _ = env_config(env_cfg)
        running = _running_healthy(host, api_port, timeout=2)
        if running:
            ok(f"SOTABand 已在运行: http://{host}:{api_port}（pid {', '.join(map(str, running))}）")
            return 0
        if _alive_pids():
            info("检测到失效运行记录，先清理后再启动 ...")
            stop_managed()
        else:
            _pidfile().unlink(missing_ok=True)

        py, host, api_port, web_port, env_cfg = _prepare(
            "start", skip_tools, rebuild_frontend, mirror,
            yolo_gpu, skip_yolo, yolo_source, seed_all, install_all_tools,
        )
        if not port_free(host, api_port):
            fail(f"后端端口 {host}:{api_port} 已被占用。请修改 .env 的 SOTABAND_API_PORT，"
                 f"或先停止占用进程")
        rd = run_dir()
        rd.mkdir(parents=True, exist_ok=True)
        child_env = _child_env(host, api_port, web_port)
        backend = spawn(_backend_cmd(py, host, api_port), ROOT, rd / "backend.log", child_env)
        if not wait_http(_health_url(host, api_port), timeout=30):
            kill_tree(backend.pid)
            log_path = rd / "backend.log"
            log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
            fail(f"后端启动失败，日志尾部:\n{log[-1500:]}")
        _pidfile().write_text(f"{backend.pid}\n")
        ok(f"SOTABand 已在后台启动: http://{host}:{api_port}  (pid {backend.pid})")
        ok(f"日志: {rd / 'backend.log'}；停止: python scripts/serve.py stop；状态: python scripts/serve.py status")
        return 0


def main():
    ap = argparse.ArgumentParser(description="SOTABand 一键安装 / 启动 / 生命周期管理")
    ap.add_argument("command", choices=["setup", "dev", "start", "foreground", "stop", "status", "restart"])
    ap.add_argument("--skip-tools", action="store_true", help="跳过全量工具依赖检查（现为默认，兼容保留）")
    ap.add_argument("--install-all-tools", action="store_true",
                    help="显式给全部工具预装依赖（旧行为，较慢）")
    ap.add_argument("--seed-all", action="store_true",
                    help="显式全量播种出厂资源（工具/Agent/数据集/模型）")
    ap.add_argument("--with-yolo", action="store_true",
                    help="准备 YOLO 训练专用环境（默认跳过，需 Python 3.11）")
    ap.add_argument("--skip-yolo", action="store_true", help="兼容旧参数：跳过 YOLO 环境（现为默认）")
    ap.add_argument("--rebuild-frontend", action="store_true", help="强制重新构建前端（start/foreground）")
    ap.add_argument("--offline", action="store_true",
                    help="本次运行禁止联网安装（SOTABAND_ALLOW_ONLINE_PIP=0，仅用本地 wheelhouse）")
    ap.add_argument("--mirror", help="pip/uv 统一镜像源 URL（写入 venv pip.conf，并经 UV_DEFAULT_INDEX 传导到 uv）")
    ap.add_argument("--yolo-gpu", action="store_true",
                    help="YOLO 环境装 GPU 版 torch（配合 --with-yolo）")
    ap.add_argument("--yolo-source", choices=["mirror", "official"], default="mirror",
                    help="YOLO GPU 轮子下载源：mirror=阿里云镜像（默认，约 16 MB/s）；"
                         "official=download.pytorch.org（海外网络或镜像缺版本时用）")
    a = ap.parse_args()
    if a.command not in ("stop", "status") and os.getenv("SOTABAND_MODE", "").strip().lower() == "onboard":
        fail("serve.py 仅用于 workbench，请使用 python -m app.onboard")

    if a.command != "stop":
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from core.resource.deps import resolve_cache_env

        os.environ.update(resolve_cache_env(os.environ, ROOT / ".env"))

    if a.offline:
        # 显式命令行开关：进程环境变量优先级高于 .env，故本次运行覆盖生效
        os.environ["SOTABAND_ALLOW_ONLINE_PIP"] = "0"
        os.environ["ALLOW_ONLINE_PIP"] = "0"
    if a.mirror:
        # core.resource.deps.uv_env() 外部已设置 UV_DEFAULT_INDEX 时不再注入默认镜像，
        # 因此 --mirror 在此设置进程级环境变量，覆盖本进程及其子进程的 uv 索引
        os.environ["UV_DEFAULT_INDEX"] = a.mirror

    skip_yolo = a.skip_yolo or not a.with_yolo

    if a.command == "stop":
        stop_managed()
    elif a.command == "status":
        sys.exit(cmd_status())
    elif a.command == "restart":
        stop_managed()
        sys.exit(_start_detached(a.skip_tools, a.rebuild_frontend, a.mirror,
                                 a.yolo_gpu, skip_yolo, a.yolo_source,
                                 a.seed_all, a.install_all_tools))
    elif a.command == "start":
        sys.exit(_start_detached(a.skip_tools, a.rebuild_frontend, a.mirror,
                                 a.yolo_gpu, skip_yolo, a.yolo_source,
                                 a.seed_all, a.install_all_tools))
    elif a.command == "foreground":
        _serve_foreground("start", a.skip_tools, a.rebuild_frontend, a.mirror,
                          yolo_gpu=a.yolo_gpu, skip_yolo=skip_yolo, yolo_source=a.yolo_source,
                          seed_all=a.seed_all, install_all_tools=a.install_all_tools)
    elif a.command == "dev":
        _serve_foreground("dev", a.skip_tools, a.rebuild_frontend, a.mirror,
                          yolo_gpu=a.yolo_gpu, skip_yolo=skip_yolo, yolo_source=a.yolo_source,
                          seed_all=a.seed_all, install_all_tools=a.install_all_tools)
    else:  # setup
        py = step_venv()
        step_pip_config(py, a.mirror)
        if a.seed_all:
            step_seed(py)
        else:
            info("最小运行态：跳过全量出厂资源播种（工具仓库按需材料化；如需全量加 --seed-all）")
        step_python_deps(py, a.skip_tools, a.mirror, install_all_tools=a.install_all_tools)
        step_yolo(a.yolo_gpu, a.mirror or "", skip_yolo, a.yolo_source)
        step_frontend_build(False)
        ok("环境安装完成。下一步: python scripts/serve.py dev（开发）或 start（后台部署）")


if __name__ == "__main__":
    main()
