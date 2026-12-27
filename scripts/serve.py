#!/usr/bin/env python3
"""
SOTABand 一键安装 / 启动脚本（Windows / macOS / Linux）

用法:
    python scripts/serve.py setup             # 仅安装环境（venv + Python 依赖 + 工具依赖 + 前端依赖
                                              #   + 出厂资源播种 + YOLO 环境）
    python scripts/serve.py dev               # 开发模式：安装(缺什么装什么) + 热更新前后端
    python scripts/serve.py start             # 部署模式：安装 + 构建前端 + 预览模式前后端（无热更新，暴露面小）
    python scripts/serve.py stop              # 停止由本脚本启动且仍在运行的服务

可选参数:
    --skip-tools        跳过工具依赖检查（scripts/check_tool_env.py，首次较慢，含 torch 等大包）
    --skip-yolo         跳过 YOLO 训练环境（yolo-train / yolo-infer 将不可用）
    --yolo-gpu          YOLO 环境装 GPU 版 torch（默认 CPU 版）
    --rebuild-frontend  强制重新构建前端（仅 start）
    --mirror <url>      pip/uv 统一镜像源 URL（如 https://pypi.tuna.tsinghua.edu.cn/simple）

端口与监听地址在仓库根目录 .env 中配置:
    SOTABAND_API_HOST / SOTABAND_API_PORT   后端（默认 127.0.0.1:8201）
    SOTABAND_WEB_PORT                       前端（开发/预览共用，默认 8200）

机器人网关（04 动作适配）同样在仓库根目录 .env 中配置，工具每次调用自行读取，
本脚本只做启动前完整性检查，不向子进程/前端传递令牌:
    ROBOT_GATEWAY_URL / ROBOT_TOKEN         网关地址与令牌（两项都填才生效）
"""

import argparse
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / "venv"
RUN_DIR = ROOT / ".run"
IS_WIN = os.name == "nt"
# 机器人网关配置只由工具直接读 .env；宿主环境里可能残留的同名变量一律不传给子进程。
_ROBOT_ENV_KEYS = ("ROBOT_GATEWAY_URL", "ROBOT_TOKEN")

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


# ── .env 与环境 ──────────────────────────────────────────────

def _strip_inline_comment(value: str) -> str:
    """剥离 .env 行内注释（与 config/settings.py 同一规则：引号值不剥、非引号只剥「空白+#」）。"""
    raw = value.strip()
    if raw.startswith(('"', "'")):
        return raw
    return re.sub(r"\s+#.*$", "", raw).strip()


def load_dotenv() -> dict:
    out = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            t = line.strip()
            if not t or t.startswith("#") or "=" not in t:
                continue
            k, _, v = t.partition("=")
            out[k.strip()] = _strip_inline_comment(v).strip('"').strip("'")
    return out


def _check_robot_env(env_cfg: dict) -> None:
    """启动前检查 .env 里的机器人网关配置；只提示/中止，不向子进程传递任何值。

    工具在调用时自行读取项目根 .env（resources/tools/_robot/config.py），
    这里只避免“配了一半/地址写错”到真机调用时才发现。
    """
    gateway_url = (env_cfg.get("ROBOT_GATEWAY_URL") or "").strip()
    token = (env_cfg.get("ROBOT_TOKEN") or "").strip()
    if bool(gateway_url) != bool(token):
        fail("机器人网关配置不完整：请在 .env 中同时设置 ROBOT_GATEWAY_URL 与 ROBOT_TOKEN")
    if gateway_url and not gateway_url.startswith(("http://", "https://")):
        fail(f"机器人网关地址必须是 http(s)://host[:port]：.env 中的 ROBOT_GATEWAY_URL={gateway_url}")
    if not gateway_url:
        info("⚠ 未在 .env 配置机器人网关（ROBOT_GATEWAY_URL / ROBOT_TOKEN）：机器人工具调用将报未配置错误（不影响其它功能）")


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if IS_WIN else "bin/python")


def npm_exe() -> str:
    exe = shutil.which("npm.cmd" if IS_WIN else "npm") or shutil.which("npm")
    if not exe:
        fail("未找到 npm。请先安装 Node.js >= 18：https://nodejs.org/")
    return exe


def port_free(host: str, port: int) -> bool:
    probe = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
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


# ── 安装 ─────────────────────────────────────────────────────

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
    return _modules_installed(py, _CORE_PY_MODULES)


def file_parse_deps_installed(py: Path) -> bool:
    """探测引用文件内容提取依赖（openpyxl / pypdf）是否已装"""
    return _modules_installed(py, _FILE_PARSE_PY_MODULES)


def step_python_deps(py: Path, skip_tools: bool, mirror: str = ""):
    # uv 是唯一的包管理面：缺失时先 venv 内 pip 引导，之后全部安装经 uv
    if not _install_allowed():
        if not deps_installed(py):
            fail("禁止在线安装，项目依赖未就绪，请预装依赖")
        if not file_parse_deps_installed(py):
            info("⚠ 缺少 openpyxl/pypdf：引用文件（Excel/PDF）内容提取暂不可用，其余功能不受影响")
        info("禁止在线安装，沿用预装环境，跳过工具依赖同步")
        return
    from core.resource.deps import _check_install_allowed, ensure_uv, uv_env
    uv = ensure_uv(str(py), mirror=mirror or "")
    ok(f"uv 就绪: {uv}")
    if deps_installed(py) and file_parse_deps_installed(py):
        ok("Python 依赖已安装（跳过安装）")
    else:
        info("安装 Python 依赖（uv pip install -e '.[dev]'）...")
        _check_install_allowed()
        run([uv, "pip", "install", "-e", ".[dev]", "--python", str(py)], cwd=ROOT, env=uv_env())
        ok("Python 依赖安装完成")
    if skip_tools:
        info("已跳过工具环境检查（--skip-tools）")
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


def step_frontend_build(rebuild: bool):
    step_frontend_install()
    frontend = ROOT / "frontend"
    dist = frontend / "dist"
    if rebuild or not dist.exists():
        info("构建前端（npm run build）...")
        run([npm_exe(), "run", "build"], cwd=frontend)
        ok("前端构建完成")
    else:
        ok("前端已构建（如需重建加 --rebuild-frontend）")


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
        info("已跳过 YOLO 环境（--skip-yolo）：训练/推理工具不可用")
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


# ── 启动 ─────────────────────────────────────────────────────

def spawn(cmd, cwd, log_path: Path, env) -> subprocess.Popen:
    kwargs = {}
    if IS_WIN:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    with open(log_path, "w", encoding="utf-8") as log:
        return subprocess.Popen([str(c) for c in cmd], cwd=cwd, stdout=log, stderr=subprocess.STDOUT, env=env, **kwargs)


def kill_tree(pid: int):
    """终止整个进程树（spawn 时子进程是独立组长，按进程组杀，避免 npm→vite 孙进程残留）"""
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


def stop_managed():
    pidfile = RUN_DIR / "pids.txt"
    if not pidfile.exists():
        info("没有由 serve.py 记录的运行中服务")
        return
    for line in pidfile.read_text().splitlines():
        line = line.strip()
        if not line.isdigit():
            continue
        kill_tree(int(line))
        ok(f"已停止进程组 pid {line}")
    pidfile.unlink(missing_ok=True)


def serve(mode: str, skip_tools: bool, rebuild_frontend: bool, mirror: str | None,
          yolo_gpu: bool = False, skip_yolo: bool = False, yolo_source: str = "mirror"):
    env_cfg = load_dotenv()
    if not (ROOT / ".env").exists():
        if (ROOT / ".env.example").exists():
            info("⚠ 未找到 .env，已从 .env.example 复制，请编辑填入 LLM Provider 的 API Key 后重跑")
            shutil.copy(ROOT / ".env.example", ROOT / ".env")
            sys.exit(1)
        fail("未找到 .env 和 .env.example，无法确定 LLM 配置")
    _check_robot_env(env_cfg)
    # 板卡部署时根分区可能很小（实测剩 2.9G），允许 .env 把 uv/pip 缓存改到 /userdata；
    # 宿主已显式设置时以宿主为准，不覆盖。
    cache_dir = (env_cfg.get("UV_CACHE_DIR") or "").strip()
    if cache_dir and not os.environ.get("UV_CACHE_DIR"):
        os.environ["UV_CACHE_DIR"] = cache_dir
        os.environ.setdefault("PIP_CACHE_DIR", cache_dir.rstrip("/\\") + "/pip")

    host = env_cfg.get("SOTABAND_API_HOST", "127.0.0.1")
    api_port = int(env_cfg.get("SOTABAND_API_PORT", "8201"))
    web_port = int(env_cfg.get("SOTABAND_WEB_PORT", "8200"))

    py = step_venv()
    step_pip_config(py, mirror)
    # 先播种再装工具依赖：check_tool_env 扫的是运行期资源根（SB-USER/100），
    # 首次部署时根里还没有工具，先装等于空跑一场。
    step_seed(py)
    step_python_deps(py, skip_tools, mirror)
    step_yolo(yolo_gpu, mirror or "", skip_yolo, yolo_source)
    if mode == "start":
        step_frontend_build(rebuild_frontend)
    else:
        step_frontend_install()

    if not port_free(host, api_port):
        fail(f"后端端口 {host}:{api_port} 已被占用。请修改 .env 的 SOTABAND_API_PORT，或先用 `python scripts/serve.py stop` / 手动结束占用进程")
    if not port_free("127.0.0.1", web_port):
        fail(f"前端端口 {web_port} 已被占用。请修改 .env 的 SOTABAND_WEB_PORT，或结束占用进程")

    RUN_DIR.mkdir(exist_ok=True)
    stop_managed()

    inherited = {k: v for k, v in os.environ.items() if k not in _ROBOT_ENV_KEYS}
    child_env = {
        **inherited,
        "SOTABAND_API_HOST": host,
        "SOTABAND_API_PORT": str(api_port),
        "SOTABAND_WEB_PORT": str(web_port),
    }
    # 前端进程同样拿不到机器人配置（.env 在项目根，工具每次调用自行读取）。
    frontend_env = dict(child_env)

    # --no-proxy-headers：保持 request.client 为真实直连方（本机 Vite 代理），
    # 否则 uvicorn 会把 X-Forwarded-For 里的外部 IP 当成客户端，导致
    # 「未登录仅允许本机」的判断失效；浏览器侧原始 Host 另由 X-Forwarded-Host 传递。
    backend = spawn([py, "-m", "uvicorn", "app.main:app", "--host", host,
                     "--port", api_port, "--no-proxy-headers"],
                    ROOT, RUN_DIR / "backend.log", child_env)
    if not wait_http(f"http://127.0.0.1:{api_port}/api/health", timeout=30):
        backend.terminate()
        log = (RUN_DIR / "backend.log").read_text(encoding="utf-8", errors="replace")
        fail(f"后端启动失败，日志尾部:\n{log[-1500:]}")
    ok(f"后端已启动: http://{host}:{api_port}  (日志: .run/backend.log)")

    web_cmd = ([npm_exe(), "run", "dev"] if mode == "dev" else [npm_exe(), "run", "preview"])
    frontend_proc = spawn(web_cmd, ROOT / "frontend", RUN_DIR / "frontend.log", frontend_env)
    if not wait_http(f"http://127.0.0.1:{web_port}/", timeout=30):
        backend.terminate()
        frontend_proc.terminate()
        log = (RUN_DIR / "frontend.log").read_text(encoding="utf-8", errors="replace")
        fail(f"前端启动失败，日志尾部:\n{log[-1500:]}")
    ok(f"前端已启动: http://127.0.0.1:{web_port}  (日志: .run/frontend.log, 模式: {mode})")

    (RUN_DIR / "pids.txt").write_text(f"{backend.pid}\n{frontend_proc.pid}\n")
    print()
    ok("SOTABand 运行中。打开浏览器访问上面的前端地址；Ctrl+C 停止全部服务。")

    def shutdown(*_):
        info("正在停止服务 ...")
        for p in (backend, frontend_proc):
            kill_tree(p.pid)
        (RUN_DIR / "pids.txt").unlink(missing_ok=True)
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    if not IS_WIN:
        signal.signal(signal.SIGTERM, shutdown)

    procs = {"后端": backend, "前端": frontend_proc}
    while True:
        for name, p in procs.items():
            if p.poll() is not None:
                logname = RUN_DIR / ("backend.log" if name == "后端" else "frontend.log")
                tail = Path(logname).read_text(encoding="utf-8", errors="replace")[-1500:]
                info(f"{name}进程退出 (exit {p.returncode})，日志尾部:\n{tail}")
                shutdown()
        time.sleep(1)


def main():
    ap = argparse.ArgumentParser(description="SOTABand 一键安装 / 启动")
    ap.add_argument("command", choices=["setup", "dev", "start", "stop"])
    ap.add_argument("--skip-tools", action="store_true", help="跳过工具依赖检查")
    ap.add_argument("--rebuild-frontend", action="store_true", help="强制重新构建前端（start）")
    ap.add_argument("--mirror", help="pip/uv 统一镜像源 URL（写入 venv pip.conf，并经 UV_DEFAULT_INDEX 传导到 uv）")
    ap.add_argument("--yolo-gpu", action="store_true",
                    help="YOLO 环境装 GPU 版 torch（默认 CPU 版）")
    ap.add_argument("--yolo-source", choices=["mirror", "official"], default="mirror",
                    help="YOLO GPU 轮子下载源：mirror=阿里云镜像（默认，约 16 MB/s）；"
                         "official=download.pytorch.org（海外网络或镜像缺版本时用）")
    ap.add_argument("--skip-yolo", action="store_true",
                    help="跳过 YOLO 环境（训练/推理工具将不可用）")
    a = ap.parse_args()
    if a.command != "stop" and os.getenv("SOTABAND_MODE", "").strip().lower() == "onboard":
        fail("serve.py 仅用于 workbench，请使用 python -m app.onboard")

    if a.mirror:
        # core.resource.deps.uv_env() 外部已设置 UV_DEFAULT_INDEX 时不再注入默认镜像，
        # 因此 --mirror 在此设置进程级环境变量，覆盖本进程及其子进程的 uv 索引
        os.environ["UV_DEFAULT_INDEX"] = a.mirror

    if a.command == "stop":
        stop_managed()
    elif a.command == "setup":
        py = step_venv()
        step_pip_config(py, a.mirror)
        step_seed(py)
        step_python_deps(py, a.skip_tools, a.mirror)
        step_yolo(a.yolo_gpu, a.mirror or "", a.skip_yolo, a.yolo_source)
        step_frontend_build(False)
        ok("环境安装完成。下一步: python scripts/serve.py dev（开发）或 start（部署）")
    else:
        serve(a.command, a.skip_tools, a.rebuild_frontend, a.mirror,
              yolo_gpu=a.yolo_gpu, skip_yolo=a.skip_yolo,
              yolo_source=a.yolo_source)


if __name__ == "__main__":
    main()
