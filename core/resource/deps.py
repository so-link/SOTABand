"""工具依赖环境管理 — uv 管理的 per-tool venv

每个工具在自己的实现目录下拥有独立 ``.venv``（uv 创建；uv 的全局内容
寻址缓存让多个 venv 之间以硬链接共享同一份包文件，磁盘几乎零增量），
依赖声明固化在同目录 ``requirements.txt``（``uv pip freeze`` 精确 pin，
迁移机器或误删后秒级重建）。

uv 是必需依赖：``serve.py`` 启动时自动安装（缺失则 pip install uv），
运行期任何环境操作都经 ``uv_bin()`` 解析，找不到即明确报错。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# 直连 PyPI 不通的部署环境默认走清华镜像；外部已设置则不覆盖
DEFAULT_UV_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"

# import 名 → pip 包名的全局唯一映射
# （此前 tool_routes 与 check_tool_env 各有一份且 cv2 互相打架，统一取 headless）
PIP_NAME_MAP = {
    "cv2": "opencv-python-headless",
    "PIL": "Pillow",
    "sklearn": "scikit-learn",
    "skimage": "scikit-image",
    "bing_image_downloader": "bing-image-downloader",
    "volcenginesdkarkruntime": "volcengine-python-sdk[ark]",
    "yaml": "PyYAML",
    "dotenv": "python-dotenv",
    "fitz": "PyMuPDF",
    "dateutil": "python-dateutil",
    "serial": "pyserial",
    "OpenSSL": "pyopenssl",
    "jwt": "PyJWT",
    "win32com": "pywin32",
    "pkg_resources": "setuptools",
    "bs4": "beautifulsoup4",
}


def pip_name(import_name: str) -> str:
    """import 名转 pip 包名（无映射时原样返回）"""
    return PIP_NAME_MAP.get(import_name, import_name)


UV_INSTALL_HINT = (
    "未找到 uv。uv 是工具依赖管理的必需组件，请先安装：\n"
    "  pip install uv\n"
    "  # 或: curl -LsSf https://astral.sh/uv/install.sh | sh"
)


def uv_bin() -> str:
    """返回 uv 可执行文件路径；未安装时抛 RuntimeError（附安装指引）。

    依次检查 ``SOTABAND_UV``、PATH、发布包布局 ``<项目根父目录>/runtime/uv``、
    当前解释器目录和 ``~/.local/bin``。
    """
    override = os.environ.get("SOTABAND_UV", "").strip()
    if override:
        if Path(override).exists():
            return override
        raise RuntimeError(f"SOTABAND_UV 指定的路径不存在: {override}")
    found = shutil.which("uv")
    if found:
        return found
    for directory in (_runtime_root(), Path(sys.executable).parent, Path.home() / ".local" / "bin"):
        for name in ("uv", "uv.exe"):
            cand = directory / name
            if cand.is_file():
                return str(cand)
    raise RuntimeError(UV_INSTALL_HINT)


def _runtime_root() -> Path:
    """发布包运行时目录（<项目根父目录>/runtime）；开发仓库中通常不存在。"""
    from core.user_paths import PROJECT_ROOT

    return PROJECT_ROOT.parent / "runtime"


def wheelhouse_dirs() -> list[Path]:
    """本地 wheelhouse 目录列表（只返回实际存在的目录）。

    优先读 ``SOTABAND_WHEELHOUSE``（支持 os.pathsep 分隔多个目录）；
    未配置时按发布包布局探测 ``<项目根父目录>/runtime/wheelhouse/base``
    及已安装的 packs/*。开发仓库中该目录不存在 → 返回空（行为不变）。
    """
    raw = os.environ.get("SOTABAND_WHEELHOUSE", "").strip()
    dirs: list[Path] = []
    if raw:
        dirs = [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()]
    else:
        wh = _runtime_root() / "wheelhouse"
        base = wh / "base"
        if base.is_dir():
            dirs.append(base)
        packs = wh / "packs"
        if packs.is_dir():
            dirs.extend(sorted(p for p in packs.iterdir() if p.is_dir()))
    return [d for d in dirs if d.is_dir()]


def local_only() -> bool:
    """当前进程是否禁止联网装包（只能走本地 wheelhouse / 预装环境）。"""
    from config.settings import settings

    return not settings.runtime.allow_online_pip


def uv_source_args(force_offline: bool | None = None) -> list[str]:
    """uv 安装源参数：联网时索引 + 本地 --find-links 兜底；离线时仅本地。

    force_offline=True 用于「联网安装失败后回退本地 wheelhouse」重试（不改全局设置）。
    """
    dirs = wheelhouse_dirs()
    offline = local_only() if force_offline is None else force_offline
    args: list[str] = []
    if offline:
        if not dirs:
            return []
        args.append("--no-index")
    for d in dirs:
        args.extend(["--find-links", str(d)])
    return args


def offline_missing_hint() -> str:
    """离线安装失败时追加的可操作提示（未启用本地源时返回空串）。"""
    if not local_only():
        return ""
    return "当前为离线模式，仅使用本地 wheelhouse；若依赖不在其中，请先补充 wheelhouse 后重试"


def _check_install_allowed():
    from config.settings import settings

    if settings.runtime.mode == "onboard":
        raise PermissionError("当前运行模式禁止在线安装依赖")
    if not settings.runtime.allow_online_pip and not wheelhouse_dirs():
        raise PermissionError("当前运行模式禁止在线安装依赖")


def ensure_uv(python_exe: str, mirror: str = "") -> str:
    """确保 uv 可用；缺失时用给定解释器 pip 安装后再解析。serve.py 启动调用。"""
    try:
        return uv_bin()
    except RuntimeError:
        pass
    # serve.py 的解释器可能与运行工具检查脚本的目标解释器不同。
    target = Path(python_exe).parent / ("uv.exe" if os.name == "nt" else "uv")
    if target.is_file():
        return str(target)
    _check_install_allowed()
    argv = [python_exe, "-m", "pip", "install", "uv"]
    if mirror:
        argv += ["-i", mirror]
    argv += uv_source_args()
    r = subprocess.run(argv, check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=600, env=uv_env())
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        raise RuntimeError(
            "自动安装 uv 失败：" + (tail[-1] if tail else "未知错误")
            + "\n请手动安装后重试: pip install uv")
    return str(target) if target.is_file() else uv_bin()


CACHE_KEYS = ("UV_CACHE_DIR", "PIP_CACHE_DIR")


def resolve_cache_env(env, env_file: Path) -> dict[str, str]:
    """只解析缓存路径。保留 Windows 反斜杠和引号内的 #，宿主配置优先。"""
    values = {key: env[key] for key in CACHE_KEYS if env.get(key)}
    try:
        lines = env_file.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        lines = ()
    for line in lines:
        key, _, raw = line.partition("=")
        key = key.strip()
        if key not in CACHE_KEYS or key in values:
            continue
        raw = raw.strip()
        if raw.startswith(("'", '"')):
            value, end, tail = raw[1:].partition(raw[0])
            if not end or (tail.strip() and not tail.strip().startswith("#")):
                continue
        else:
            value = re.sub(r"\s+#.*$", "", raw).strip()
        if value:
            values[key] = value
    if "UV_CACHE_DIR" in values:
        values.setdefault("PIP_CACHE_DIR", str(Path(values["UV_CACHE_DIR"]) / "pip"))
    return values


def uv_env() -> dict:
    """uv 子进程环境：未配置索引时默认走清华镜像；支持 .env 指定缓存目录。

    TRADEOFF: 允许 .env 的 UV_CACHE_DIR 覆盖默认用户缓存目录 | 降低: 板卡根分区
    仅剩 2.9G 时 uv 全局缓存撑爆根分区 | 增加: .env 多一个部署配置项，需保证
    指向的目录可写 | 触发重构条件: 平台改为统一指定部署数据根时
    """
    env = os.environ.copy()
    if not env.get("UV_DEFAULT_INDEX") and not env.get("UV_INDEX_URL"):
        env["UV_DEFAULT_INDEX"] = DEFAULT_UV_INDEX
    if env.get("SOTABAND_MODE", "").strip().lower() != "onboard":
        env.update(resolve_cache_env(env, Path(__file__).resolve().parents[2] / ".env"))
    return env


def venv_python_path(tool_dir: Path) -> Path:
    """工具 .venv 解释器路径（存在哪个返回哪个，用于探测）"""
    unix = tool_dir / ".venv" / "bin" / "python"
    if unix.exists():
        return unix
    win = tool_dir / ".venv" / "Scripts" / "python.exe"
    if win.exists():
        return win
    return unix


def venv_exists(tool_dir: Path) -> bool:
    return venv_python_path(tool_dir).exists()


def requirements_file(tool_dir: Path) -> Path:
    return tool_dir / "requirements.txt"


def read_requirements(tool_dir: Path) -> list[str]:
    """读取 requirements.txt 中的包声明（忽略注释/空行）"""
    f = requirements_file(tool_dir)
    if not f.exists():
        return []
    lines = []
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def resolve_tool_dir(tool_id: str) -> Path:
    """按执行器一致的顺序（内置 → 私有）定位工具实现目录。

    均不存在时返回私有根默认路径（与 ToolExecutor._resolve_impl_dir 兜底一致）。
    """
    from core.resource import paths

    for space in paths.space_dirs("tools"):
        d = space / "implementations" / tool_id
        if (d / "tool.py").exists():
            return d
    # 兜底：工具尚未注册（如自动调试阶段），落到私有根——可写，且正是注册后的落点。
    # 旧实现落到内置根，会在仓库内生成 .venv/requirements.txt，污染随仓库分发的只读资产。
    return paths.private_space_dir("tools") / "implementations" / tool_id


def create_tool_venv(tool_dir: Path, specs: list[str] | None = None,
                     requirements: bool = False, timeout: int = 1800,
                     force_offline: bool | None = None) -> str:
    """用 uv 为工具创建独立 .venv 并安装依赖。

    先建在 ``.venv.tmp`` 再原子 rename 发布，避免执行器在半成品环境上执行。
    requirements=True 时从 requirements.txt 安装（重建场景），否则安装 specs。
    返回 venv python 路径；失败抛 RuntimeError（附 uv 输出尾部）。
    """
    _check_install_allowed()
    uv = uv_bin()

    tmp = tool_dir / ".venv.tmp"
    final = tool_dir / ".venv"
    shutil.rmtree(tmp, ignore_errors=True)
    tool_dir.mkdir(parents=True, exist_ok=True)

    def _run(argv: list[str]):
        _check_install_allowed()
        return subprocess.run(
            [uv] + argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            check=False, env=uv_env(), timeout=timeout,
        )

    r = _run(["venv", str(tmp)])
    if r.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"uv venv 失败: {(r.stderr or r.stdout)[-500:]}")

    tmp_py = str(tmp / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    offline = local_only() if force_offline is None else force_offline
    source_args = uv_source_args(force_offline)
    if requirements:
        req = requirements_file(tool_dir)
        if req.exists():
            # unsafe-best-match：requirements.txt 可内嵌 --extra-index-url
            # （如 torch +cpu 索引），uv 默认 first-index 策略会把 certifi 等
            # 公共包只在第一个命中的索引里找版本而解析失败；纯本地源时去掉索引策略
            argv = ["pip", "install", "-r", str(req), "--python", tmp_py]
            if not offline:
                argv += ["--index-strategy", "unsafe-best-match"]
            r = _run(argv + source_args)
            if r.returncode != 0:
                shutil.rmtree(tmp, ignore_errors=True)
                hint = offline_missing_hint()
                raise RuntimeError(
                    f"uv pip install -r 失败: {(r.stdout or r.stderr)[-500:]}"
                    + (f"\n{hint}" if hint else "")
                )
    elif specs:
        r = _run(["pip", "install", *specs, "--python", tmp_py, *source_args])
        if r.returncode != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            hint = offline_missing_hint()
            raise RuntimeError(
                f"uv pip install 失败: {(r.stdout or r.stderr)[-500:]}"
                + (f"\n{hint}" if hint else "")
            )

    if final.exists():
        shutil.rmtree(final, ignore_errors=True)
    os.replace(tmp, final)
    return str(venv_python_path(tool_dir))


def uv_pip_install_argv(uv: str, venv_python: str, spec: str,
                         force_offline: bool | None = None) -> list[str]:
    """构造流式安装单个依赖的 uv 命令（调用方自行 Popen 采集输出）

    联网模式带 pytorch +cpu 索引与 unsafe-best-match：裸 spec（如 torch==2.14.1+cpu，
    迁移导入/流式安装传来的冻结 spec）在清华主索引上不存在，需要该索引供给；
    裸名 torch 经 best-match 也会自动选中 local version 更高的 +cpu 构建。
    配置了本地 wheelhouse 时追加 --find-links（离线模式加 --no-index 且不再访问索引）。
    """
    _check_install_allowed()
    offline = local_only() if force_offline is None else force_offline
    argv = [uv, "pip", "install", spec, "--python", venv_python]
    if not offline:
        argv += ["--extra-index-url", "https://download.pytorch.org/whl/cpu",
                 "--index-strategy", "unsafe-best-match"]
    return argv + uv_source_args(force_offline)


def freeze_requirements(tool_dir: Path) -> None:
    """把工具 .venv 的已安装包精确 pin 写入 requirements.txt

    原文件中内嵌的索引选项行（--extra-index-url 等，torch +cpu 重建依赖它）
    原样保留并置顶，否则重新冻结后下次重建会解析不到本地私有索引的包。
    """
    venv_py = venv_python_path(tool_dir)
    if not venv_py.exists():
        return
    uv = uv_bin()
    try:
        r = subprocess.run(
            [uv, "pip", "freeze", "--python", str(venv_py)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, env=uv_env(), timeout=60,
        )
        if r.returncode == 0 and r.stdout.strip():
            req = requirements_file(tool_dir)
            options = ""
            if req.exists():
                opts = [ln + "\n" for ln in req.read_text(encoding="utf-8").splitlines()
                        if ln.strip().startswith("--")]
                if opts:
                    options = "".join(opts) + "\n"
            req.write_text(options + r.stdout, encoding="utf-8")
    except (OSError, subprocess.SubprocessError):
        logging.getLogger(__name__).debug("freeze failed", exc_info=True)
