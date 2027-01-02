#!/usr/bin/env python3
"""SOTABand 可复用离线发布包构建脚本（首发 target: linux-x86_64）

产物（默认输出到 ``dist/releases/``；默认归档格式 ``.tar.gz``：Linux 自带 tar 即可解压且
保留权限位；``--format zip|both`` 可额外产出 zip）::

    sotaband-<version>-linux-x86_64.tar.gz
    sotaband-<version>-linux-x86_64/
      start.sh            # 唯一入口：bootstrap + 后台常驻/前台/停止/状态/重启
      manifest.json       # 版本、运行时版本、依赖指纹、wheel 覆盖表
      README.txt
      runtime/
        python/           # 独立 CPython（python-build-standalone，固定版本+sha256）
        uv                # uv 二进制（固定版本 PyPI wheel 解出）
        wheelhouse/
          base/           # 平台核心依赖 + 自动归类的轻量工具依赖
          packs/<name>/   # 可选重依赖卷（仅 --packs 指定时生成）
      SOTABand/           # 裁剪后的源码 + 预构建 frontend/dist（用户 .env 放这里）
    sotaband-<version>-linux-x86_64.zip

可复用性：
- 源码每次从当前工作区重新复制（排除 .git/venv/tests/docs 等），改了代码重跑即可；
- 依赖源自动发现：平台 ``pyproject.toml`` + 所有 ``resources/tools/implementations/*/requirements.txt``；
  下载完整闭包后按 ``scripts/pack_policy.py`` 分类，**未命中重型规则的包自动进 base/**
  —— 新增小依赖不需要改打包脚本；新增重型库只需在 pack_policy 补规则；
- 下载缓存位于 ``--cache-dir``（默认 ``dist/.cache/pack``），重复打包秒级复用已下载 wheel；
- 每次全量重建展开目录并重新打 zip，幂等。

用法::

    python scripts/pack_release.py --target linux-x86_64
    python scripts/pack_release.py --target linux-x86_64 --packs torch,cv
    python scripts/pack_release.py --packs all
    python scripts/pack_release.py --format both          # 同时打 tar.gz 与 zip
    python scripts/pack_release.py --skip-frontend-build --no-zip   # 只输出展开目录
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import pack_policy

# ── 目标平台配置（固定版本 + sha256；升级运行时只需改这里） ──────────────
TARGETS: dict[str, dict] = {
    "linux-x86_64": {
        "slug": "linux-x86_64",
        # 目标基线 glibc >= 2.28（multiple --platform 让 pip 兼容新旧 manylinux 标签）
        "pip_platforms": [
            "manylinux_2_28_x86_64",
            "manylinux_2_27_x86_64",
            "manylinux_2_17_x86_64",
            "manylinux2014_x86_64",
        ],
        "python_version": "3.12",
        "uv_platform": "x86_64-unknown-linux-gnu",
        "implementation": "cp",
        "abi": "cp312",
        "sys_platform": "linux",
        "platform_system": "Linux",
        "os_name": "posix",
        "platform_machine": "x86_64",
        "python": {
            "version": "3.12.16",
            "build": "20261215",
            "filename": "cpython-3.12.16+20261215-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz",
            "url": "https://github.com/astral-sh/python-build-standalone/releases/download/"
                   "20261215/cpython-3.12.16%2B20261215-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz",
            "sha256": "482ab7e324d42b0701f9ae88a8a86e9591b84a9a89d69e91d760796474609aad",
        },
        "uv": {
            "version": "0.14.0",
            "filename": "uv-0.14.0-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
            "url": "https://files.pythonhosted.org/packages/82/2e/71128f4d8235d7d82560f0c9ab305f26880a2122e4402f464dff7aae14f1/"
                   "uv-0.14.0-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
            "sha256": "db600d1278ae358b79cad74f956e1e147a9d234303dbf67c2749bb9f0446bb66",
        },
    },
}

# 执行时依赖独立 envs/yolo 的出厂工具（仅标注 manifest，不声称 base 可运行）
SPECIAL_RUNTIME_TOOLS = {"yolo-train": "envs/yolo", "yolo-infer": "envs/yolo"}

# 复制源码时始终排除（任意层级）
_ALWAYS_IGNORE = {
    ".git", ".github", ".codebuddy", ".idea", ".vscode",
    "venv", ".venv", "envs", "node_modules", ".runtime",
    "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".cache",
    ".run", ".trae-html-share-packages", ".env", ".env.local",
}

# 仅项目根下排除（运行期数据/开发产物；不影响 resources/data 等种子目录）
_ROOT_IGNORE = {
    "models", "frontend", "tests", "docs", "Makefile", "README.md",
    "dist", "build", "storage", "logs", "data", "output", "downloads",
    "uploaded_images", ".env.example", "sotaband_engine.egg-info",
}

LAUNCHER = """#!/bin/sh
# SOTABand 启动器（由 scripts/pack_release.py 生成；升级覆盖即可，勿手改）
# 用法: ./start.sh [start|foreground|stop|status|restart] [--offline] ...
#   ./start.sh            # 等价于 start：引导 + 后台常驻（断开 SSH 仍运行）
#   ./start.sh --offline  # 本次强制仅用本地 wheelhouse（SOTABAND_ALLOW_ONLINE_PIP=0）
set -eu
if (set -o pipefail) 2>/dev/null; then set -o pipefail; fi

case "$0" in
  */*) PKG_DIR=${0%/*} ;;
  *)   PKG_DIR=. ;;
esac
PKG_DIR=$(cd "$PKG_DIR" && pwd)
APP_ROOT="$PKG_DIR/SOTABand"

# 兼容不保留 Unix 权限位的解压方式（如 python -m zipfile -e）：启动时尽力补齐执行位
for _f in "$PKG_DIR/start.sh" "$PKG_DIR/runtime/uv" "$PKG_DIR/runtime/python/bin/python3.12" "$PKG_DIR/runtime/python/bin/python3"; do
  if [ -f "$_f" ] && [ ! -x "$_f" ]; then
    chmod +x "$_f" 2>/dev/null || true
  fi
done

PY="$PKG_DIR/runtime/python/bin/python3.12"
if [ ! -x "$PY" ]; then
  PY="$PKG_DIR/runtime/python/bin/python3"
fi
if [ ! -x "$PY" ]; then
  if [ -f "$PY" ]; then
    echo "[start] 包内 Python 缺少执行权限: $PY（请执行 chmod +x runtime/python/bin/python3.12 runtime/uv，或改用 .tar.gz 包并用 tar -xzf 解压）" >&2
  else
    echo "[start] 未找到包内 Python: $PY" >&2
  fi
  exit 1
fi

PATH="$PKG_DIR/runtime/python/bin:$PKG_DIR/runtime:$PATH"
export PATH
# 注意：这里刻意不导出 SOTABAND_HOME / SOTABAND_ALLOW_ONLINE_PIP / SOTABAND_WHEELHOUSE 等
# 配置键——默认值由 Python 按包布局推导，用户写在 SOTABand/.env 的配置优先生效。
# 只有命令行显式传入的 --offline 会覆盖本次运行。

if [ "$#" -gt 0 ]; then
  case "$1" in
    -*) CMD=start ;;
    *)  CMD=$1; shift ;;
  esac
else
  CMD=start
fi

exec "$PY" "$APP_ROOT/scripts/serve.py" "$CMD" "$@"
"""

README_TEMPLATE = """SOTABand 发布包 {version}（{target}）
================================================

解压:
  tar -xzf {archive}     # 推荐（Linux 自带 tar；保留可执行权限）

启动（无需系统 Python / Node）:
  ./start.sh                 首次引导虚拟环境并后台启动（幂等；断开 SSH 仍运行）
  ./start.sh status          查看运行状态
  ./start.sh stop            停止服务
  ./start.sh restart         重启服务
  ./start.sh foreground      前台运行（供 Docker / systemd 使用）
  ./start.sh --offline       本次强制仅用本地 wheelhouse

访问地址:
  默认 http://127.0.0.1:{port} （端口在 SOTABand/.env 的 SOTABAND_API_PORT 配置）

配置（.env 位置：SOTABand/.env，首次启动若缺失会从 env.example 生成默认配置）:
  优先级：进程环境变量 > SOTABand/.env > 默认值
  解压后可先手动创建/编辑 SOTABand/.env 再执行 ./start.sh，启动器不会覆盖已有文件。
  常用项：LLM_PROVIDER / LLM_API_KEY / SOTABAND_API_PORT / SOTABAND_HOME / SOTABAND_ALLOW_ONLINE_PIP

依赖与离线:
  - runtime/wheelhouse/base 含平台核心与轻量工具依赖（联网时优先在线索引，本地兜底）；
  - 严格离线环境请在 SOTABand/.env 设 SOTABAND_ALLOW_ONLINE_PIP=0 或使用 ./start.sh --offline；
  - 可选重依赖卷放在 runtime/wheelhouse/packs/<name>，按需拷入本包后自动被识别。

升级:
  解压新版本包覆盖本目录（SOTABand/、runtime/、start.sh），保留 SB-USER/；
  平台依赖按 manifest.json 的依赖指纹自动刷新。

数据:
  用户数据在 SB-USER/（内置默认，与 SOTABand/ 平级）；不在 zip 内，升级不覆盖。
"""


# ── 纯函数辅助（便于单测） ─────────────────────────────────────────────

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sanitize_version(raw: str) -> str:
    v = re.sub(r"[^A-Za-z0-9._+-]+", "-", (raw or "").strip())
    return v.strip("-") or "0.0.0"


def default_version(root: Path = ROOT) -> tuple[str, dict]:
    """从 git 推导版本与元信息；无 git 时回退时间戳。"""
    info = {"commit": "", "dirty": False}
    try:
        commit = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True, check=False, timeout=20)
        if commit.returncode == 0:
            info["commit"] = commit.stdout.strip()
        status = subprocess.run(["git", "-C", str(root), "status", "--porcelain"],
                                capture_output=True, text=True, check=False, timeout=20)
        info["dirty"] = status.returncode == 0 and bool(status.stdout.strip())
        desc = subprocess.run(["git", "-C", str(root), "describe", "--tags", "--always"],
                              capture_output=True, text=True, check=False, timeout=20)
        raw = desc.stdout.strip() if desc.returncode == 0 and desc.stdout.strip() else (info["commit"] or "0.0.0")
    except (OSError, subprocess.SubprocessError):
        raw = time.strftime("%Y.%m.%d")
    version = sanitize_version(raw)
    if info["dirty"] and "dirty" not in version:
        version += "-dirty"
    return version, info


def discover_tools(root: Path) -> tuple[dict[str, Path], list[str]]:
    """返回 (有 requirements.txt 的工具 id→路径, 全部实现目录工具 id 列表)。"""
    impl = root / "resources" / "tools" / "implementations"
    reqs: dict[str, Path] = {}
    all_tools: list[str] = []
    if not impl.is_dir():
        return reqs, all_tools
    for d in sorted(impl.iterdir()):
        if not d.is_dir() or d.name.startswith("_") or d.name.startswith("."):
            continue
        if not (d / "tool.py").exists():
            continue
        all_tools.append(d.name)
        rf = d / "requirements.txt"
        if rf.is_file():
            reqs[d.name] = rf
    return reqs, all_tools


def _filter_deps_for_target(deps: list[str], target: dict) -> list[str]:
    env_overrides = {
        "sys_platform": target["sys_platform"],
        "platform_system": target["platform_system"],
        "os_name": target["os_name"],
        "platform_machine": target["platform_machine"],
    }
    try:
        from packaging.markers import default_environment
        from packaging.requirements import Requirement
    except Exception:  # noqa: BLE001 - 打包机缺 packaging 时保留全部依赖
        return list(deps)
    env = dict(default_environment())
    env.update(env_overrides)
    out = []
    for dep in deps:
        try:
            req = Requirement(dep)
        except ValueError:
            out.append(dep)
            continue
        if req.marker is not None and not req.marker.evaluate(env):
            continue
        out.append(dep)
    return out


def platform_requirement_text(root: Path, target: dict) -> str:
    """从 pyproject.toml 生成目标平台锁定的输入依赖（含 build-system 与 setuptools/wheel）。"""
    try:
        import tomllib
    except ImportError:  # pragma: no cover - Python 3.11+ 必带
        tomllib = None
    data = {}
    pyproject = root / "pyproject.toml"
    if tomllib and pyproject.is_file():
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = list((data.get("project") or {}).get("dependencies") or [])
    build_req = list((data.get("build-system") or {}).get("requires") or [])
    if not build_req:
        build_req = ["setuptools>=65", "wheel"]
    combined = _filter_deps_for_target(deps + build_req, target)
    seen = set()
    lines = ["# 自动生成：平台运行依赖（目标平台 marker 已求值）"]
    for dep in combined:
        key = pack_policy.normalize_dist_name(re.split(r"[<>=!~;\[\s]", dep, maxsplit=1)[0])
        if key and key not in seen:
            seen.add(key)
            lines.append(dep)
    for extra in ("setuptools>=65", "wheel"):
        key = pack_policy.normalize_dist_name(re.split(r"[<>=!~;\[\s]", extra, maxsplit=1)[0])
        if key not in seen:
            seen.add(key)
            lines.append(extra)
    return "\n".join(lines) + "\n"


def compute_coverage(tool_wheels: dict[str, list[str]],
                     all_tools: list[str],
                     built_packs: list[str]) -> dict[str, dict]:
    """生成每个工具的离线覆盖表（base_ready / required_packs / missing）。"""
    built = set(built_packs)
    out: dict[str, dict] = {}
    for tid in sorted(set(all_tools) | set(tool_wheels)):
        files = tool_wheels.get(tid)
        if files is None:
            out[tid] = {
                "requirements": False,
                "wheels": 0,
                "base_ready": True,
                "required_packs": [],
                "missing": [],
            }
        else:
            packs = sorted({pack_policy.classify_wheel(f) for f in files} - {"base"})
            missing = sorted(
                f for f in files
                if pack_policy.classify_wheel(f) != "base" and pack_policy.classify_wheel(f) not in built
            )
            entry = {
                "requirements": True,
                "wheels": len(files),
                "base_ready": not packs,
                "required_packs": packs,
                "missing": missing,
            }
            out[tid] = entry
        if tid in SPECIAL_RUNTIME_TOOLS:
            out[tid]["special_runtime"] = SPECIAL_RUNTIME_TOOLS[tid]
    return out


def build_manifest(*, version: str, git: dict, target_name: str, target: dict,
                   platform_wheels: list[str], base_wheels: list[str],
                   pack_wheels: dict[str, list[str]], built_packs: list[str],
                   tool_wheels: dict[str, list[str]], all_tools: list[str]) -> dict:
    coverage = compute_coverage(tool_wheels, all_tools, built_packs)
    deps_fingerprint = sha256_text("\n".join(sorted(platform_wheels)))[:16]
    return {
        "schema": 1,
        "app": "SOTABand",
        "version": version,
        "git": git,
        "platform": target_name,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": {
            "version": target["python"]["version"],
            "build": target["python"]["build"],
            "sha256": target["python"]["sha256"],
        },
        "uv": {
            "version": target["uv"]["version"],
            "sha256": target["uv"]["sha256"],
        },
        "deps_fingerprint": deps_fingerprint,
        "wheelhouse": {
            "base": {"wheels": len(base_wheels)},
            "packs": {
                name: {"wheels": len(pack_wheels.get(name, []))}
                for name in built_packs
            },
        },
        "tools": coverage,
    }


# ── 下载 / 解包 ──────────────────────────────────────────────────────

def download_file(url: str, dest: Path, sha256: str | None = None, label: str = "") -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if not sha256 or sha256_file(dest) == sha256:
            return dest
        dest.unlink()
    print(f"  [download] {label or dest.name} ...", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "sotaband-pack/1.0"})
    tmp = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(req, timeout=300) as resp, open(tmp, "wb") as f:
            shutil.copyfileobj(resp, f, length=1024 * 1024)
        got = sha256_file(tmp)
        if sha256 and got != sha256:
            raise RuntimeError(f"sha256 不匹配: {dest.name} 期望 {sha256} 实际 {got}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def _safe_rel_target(dest: Path, member_name: str) -> Path:
    target = (dest / member_name).resolve()
    try:
        target.relative_to(dest.resolve())
    except ValueError as exc:
        raise RuntimeError(f"压缩包成员路径越界: {member_name}") from exc
    return target


def extract_tar_no_symlinks(archive: Path, dest: Path) -> None:
    """解包 tar.gz：跨平台无法建 Linux 符号链接，改为「跳过 bin/ 别名 + 其余解引用复制」。

    python-build-standalone 里 bin/python、bin/python3 等是 python3.12 的符号链接，
    start.sh 直接调用 bin/python3.12，因此 bin/ 下别名可安全跳过；
    lib/libpython3.12.so 等库符号链接则复制成真实文件，避免动态链接缺库。
    """
    dest.mkdir(parents=True, exist_ok=True)
    links: dict[str, str] = {}
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym():
                links[member.name] = member.linkname
                continue
            if member.islnk():
                continue
            # 包内不携带 pip / ensurepip（体积大且含 vendored certifi 证书）；
            # 发布包用 uv 管理依赖，venv 以 --without-pip 创建。
            parts = Path(member.name).parts
            if "ensurepip" in parts:
                continue
            if "site-packages" in parts:
                idx = parts.index("site-packages")
                top = parts[idx + 1] if idx + 1 < len(parts) else ""
                if top == "pip" or (top.startswith("pip-") and top.endswith(".dist-info")):
                    continue
            target = _safe_rel_target(dest, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                try:
                    os.chmod(target, member.mode & 0o777)
                except OSError:
                    pass

    # 第二遍：解引用符号链接（bin/ 下入口别名跳过）
    for name, link_target in links.items():
        rel = Path(name)
        if any(part == "bin" for part in rel.parts[:-1]) or "man" in rel.parts:
            continue
        cur = rel
        target_text = link_target
        candidate: Path | None = None
        for _ in range(20):
            if target_text.startswith("/"):
                break
            nxt = Path(os.path.normpath(str(cur.parent / target_text)))
            nxt_posix = nxt.as_posix()
            if nxt_posix in links:
                cur, target_text = nxt, links[nxt_posix]
                continue
            candidate = nxt
            break
        if candidate is None:
            continue
        src = dest / candidate
        dst = dest / rel
        if src.is_file() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            try:
                os.chmod(dst, src.stat().st_mode & 0o777)
            except OSError:
                pass


def extract_uv_from_wheel(wheel_path: Path, dest_file: Path) -> None:
    """从 uv PyPI wheel（zip）中解出 uv 二进制。"""
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path) as zf:
        candidates = [
            n for n in zf.namelist()
            if Path(n).name in ("uv", "uv.exe") and not n.endswith(".pth")
        ]
        if not candidates:
            raise RuntimeError(f"uv wheel 中未找到二进制: {wheel_path.name}")
        # 优先放在 *.data/scripts/ 下的入口
        candidates.sort(key=lambda n: (0 if ".data/scripts/" in n else 1, len(n)))
        data = zf.read(candidates[0])
    dest_file.write_bytes(data)
    try:
        os.chmod(dest_file, 0o755)
    except OSError:
        pass


# ── wheelhouse 收集 ──────────────────────────────────────────────────

def _pip_download_base(target: dict) -> list[str]:
    argv = [
        sys.executable, "-m", "pip", "download",
        "--only-binary=:all:",
        "--python-version", target["python_version"],
        "--implementation", target["implementation"],
        "--abi", target["abi"],
        "--disable-pip-version-check",
    ]
    for plat in target.get("pip_platforms") or [target.get("pip_platform")]:
        if plat:
            argv += ["--platform", plat]
    return argv


def _host_uv_triplet() -> tuple[str, ...]:
    """当前打包机平台的 uv wheel 文件名关键字。"""
    if sys.platform.startswith("win"):
        return ("win_amd64",)
    if sys.platform == "darwin":
        return ("macosx", "arm64" if os.uname().machine == "arm64" else "x86_64")
    return ("manylinux", "x86_64" if os.uname().machine in ("x86_64", "amd64") else os.uname().machine)


def ensure_packer_uv(cache_root: Path) -> Path:
    """获取打包机本机可执行的 uv（用于跨平台求解依赖），缓存于 cache/tools/。"""
    override = os.environ.get("SOTABAND_PACK_UV", "").strip()
    if override and Path(override).exists():
        return Path(override)
    exe_name = "uv.exe" if os.name == "nt" else "uv"
    dest = cache_root / "tools" / exe_name
    if dest.is_file():
        return dest
    version = next(iter(TARGETS.values()))["uv"]["version"]
    print(f"  [uv] 获取打包机 uv {version} ...", flush=True)
    api = f"https://pypi.org/pypi/uv/{version}/json"
    try:
        with urllib.request.urlopen(api, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except OSError as exc:
        raise RuntimeError(f"获取 uv {version} 元数据失败: {exc}") from exc
    keys = _host_uv_triplet()
    cand = next(
        (f for f in data.get("urls") or []
         if f["filename"].endswith(".whl") and all(k in f["filename"] for k in keys)),
        None,
    )
    if cand is None:
        raise RuntimeError(f"未找到适配当前打包机的 uv wheel（{keys}）")
    wheel = download_file(cand["url"], cache_root / "downloads" / cand["filename"],
                          (cand.get("digests") or {}).get("sha256"), label=cand["filename"])
    extract_uv_from_wheel(wheel, dest)
    return dest


def requirement_option_lines(text: str) -> list[str]:
    """提取 requirements 中的 pip 索引/源选项行（--extra-index-url 等）。

    uv compile 求解时会读取这些选项，但锁定输出默认不含选项行；下载阶段需原样
    带回（仅在线下载分支），否则 torch==...+cpu 等本地版本在默认索引找不到。
    """
    opts: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-"):
            opts.append(line)
    return opts


def _uv_compile_pins(text: str, target: dict, cache_root: Path, label: str) -> str:
    """用 uv 按目标平台/版本求解依赖（正确处理目标平台的环境 marker）。"""
    uv = ensure_packer_uv(cache_root)
    with tempfile.TemporaryDirectory(dir=str(cache_root), prefix="uvcmp-") as td:
        req = Path(td) / "requirements.txt"
        req.write_text(text, encoding="utf-8")
        cmd = [
            str(uv), "pip", "compile", str(req),
            "--python-platform", target["uv_platform"],
            "--python-version", target["python_version"],
            "--no-header", "--no-annotate",
            "--index-strategy", "unsafe-best-match",
        ]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", check=False, timeout=600)
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or "").strip()[-1500:]
            raise RuntimeError(f"依赖求解失败（{label}）:\n{tail}")
    pins: list[str] = []
    for raw in r.stdout.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or raw.startswith((" ", "\t")):
            continue
        line = line.split(" #", 1)[0].strip()
        if line:
            pins.append(line)
    return "\n".join(pins) + ("\n" if pins else "")


def resolve_requirements_text(text: str, target: dict, target_name: str,
                              cache_root: Path, label: str) -> list[str]:
    """解析一份 requirements 文本为 wheel 文件名列表（缓存命中则离线复用）。

    1) uv 按目标平台求解完整依赖闭包（跨平台环境 marker 正确，如排除 Windows-only 依赖）；
    2) 目标平台 wheel 下载到 ``cache_root/wheels``（``--no-deps`` 只取闭包内的精确版本）；
    3) 结果按（目标+内容哈希）缓存到 ``cache_root/resolved/<hash>.json``。
    """
    wheels_dir = cache_root / "wheels"
    resolved_dir = cache_root / "resolved"
    wheels_dir.mkdir(parents=True, exist_ok=True)
    resolved_dir.mkdir(parents=True, exist_ok=True)
    key = sha256_text("uv3|" + target_name + "\n" + text)
    cache_file = resolved_dir / f"{key}.json"

    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8")).get("wheels") or []
            if all((wheels_dir / name).is_file() for name in cached):
                return list(cached)
        except (OSError, ValueError):
            pass

    locked_text = _uv_compile_pins(text, target, cache_root, label)
    if not locked_text.strip():
        cache_file.write_text(json.dumps({"wheels": []}, ensure_ascii=False), encoding="utf-8")
        return []
    option_lines = requirement_option_lines(text)
    online_locked = "".join(f"{ln}\n" for ln in option_lines) + locked_text

    with tempfile.TemporaryDirectory(dir=str(cache_root), prefix="req-") as td:
        tmp = Path(td)
        offline_req = tmp / "locked.offline.txt"
        offline_req.write_text(locked_text, encoding="utf-8")
        online_req = tmp / "locked.online.txt"
        online_req.write_text(online_locked, encoding="utf-8")
        dest = tmp / "downloads"
        dest.mkdir()
        base = _pip_download_base(target)
        # 1) 先尝试完全离线地从既有缓存解析（改 requirements 后仅新增包时才走网络）
        offline_cmd = base + ["--no-index", "--find-links", str(wheels_dir),
                              "--no-deps", "-r", str(offline_req), "-d", str(dest)]
        r = subprocess.run(offline_cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", check=False)
        if r.returncode != 0:
            for p in dest.iterdir():
                if p.is_file():
                    p.unlink()
            online_cmd = base + ["--no-deps", "-r", str(online_req), "-d", str(dest)]
            print(f"  [resolve] {label} ...", flush=True)
            r = subprocess.run(online_cmd, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", check=False)
            if r.returncode != 0:
                tail = (r.stderr or r.stdout or "").strip()[-1200:]
                raise RuntimeError(f"依赖下载失败（{label}）:\n{tail}\n锁定依赖:\n{online_locked[-800:]}")

        names: list[str] = []
        for p in sorted(dest.iterdir()):
            if not p.is_file():
                continue
            if not p.name.endswith(".whl"):
                raise RuntimeError(
                    f"依赖解析结果含非 wheel 文件（{label}）: {p.name}；"
                    "目标平台可能缺预编译 wheel"
                )
            names.append(p.name)
            target_file = wheels_dir / p.name
            if not target_file.exists():
                shutil.move(str(p), str(target_file))
        names.sort()
        cache_file.write_text(json.dumps({"wheels": names}, ensure_ascii=False), encoding="utf-8")
        return names


def collect_wheel_sets(root: Path, target_name: str, target: dict, cache_root: Path):
    """自动发现并解析平台 + 全部工具依赖，返回 (platform_wheels, tool_wheels, all_tools)。"""
    platform_text = platform_requirement_text(root, target)
    print("  [resolve] platform pyproject.toml ...", flush=True)
    platform_wheels = resolve_requirements_text(platform_text, target, target_name, cache_root, "platform")
    reqs, all_tools = discover_tools(root)
    tool_wheels: dict[str, list[str]] = {}
    for tid, rf in reqs.items():
        text = rf.read_text(encoding="utf-8", errors="replace")
        tool_wheels[tid] = resolve_requirements_text(text, target, target_name, cache_root, f"tool {tid}")
    return platform_wheels, tool_wheels, all_tools


# ── 源码与运行时装配 ────────────────────────────────────────────────

def build_frontend(root: Path, skip: bool) -> Path:
    frontend = root / "frontend"
    dist = frontend / "dist"
    if skip:
        if not (dist / "index.html").is_file():
            raise RuntimeError("--skip-frontend-build 但 frontend/dist/index.html 不存在")
        return dist
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm:
        raise RuntimeError("未找到 npm（打包机需要 Node.js >= 18 构建前端；或用 --skip-frontend-build 复用已有 dist）")
    if not (frontend / "node_modules").is_dir():
        print("  [frontend] npm ci ...", flush=True)
        r = subprocess.run([npm, "ci"], cwd=str(frontend), check=False,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise RuntimeError(f"npm ci 失败:\n{(r.stderr or r.stdout)[-1200:]}")
    print("  [frontend] npm run build ...", flush=True)
    r = subprocess.run([npm, "run", "build"], cwd=str(frontend), check=False,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"前端构建失败:\n{(r.stderr or r.stdout)[-1200:]}")
    if not (dist / "index.html").is_file():
        raise RuntimeError("前端构建完成但未找到 frontend/dist/index.html")
    return dist


def stage_project(root: Path, stage_project_dir: Path, dist_dir: Path) -> None:
    if stage_project_dir.exists():
        shutil.rmtree(stage_project_dir)

    def _ignore(dir_path: str, names: list[str]) -> set[str]:
        rel = Path(dir_path).resolve().relative_to(root.resolve())
        ignored = set()
        for name in names:
            if (name in _ALWAYS_IGNORE or name.endswith((".pyc", ".pyo", ".egg-info"))
                    or (rel == Path(".") and name in _ROOT_IGNORE)):
                ignored.add(name)
            elif rel == Path(".") and name.endswith((".pt", ".pth", ".pkl")):
                # 根目录训练/推理产物不入包（resources/ 内的种子资产不受影响）
                ignored.add(name)
            elif rel == Path("scripts") and name == "e2e":
                ignored.add(name)
        return ignored

    shutil.copytree(root, stage_project_dir, ignore=_ignore)
    # 首启默认配置模板以 env.example 随包分发（serve.py 兼容 .env.example / env.example）
    for cand in (root / ".env.example", root / "env.example"):
        if cand.is_file():
            (stage_project_dir / "env.example").write_bytes(cand.read_bytes())
            break
    # 只带预构建前端产物（不复制 vite 源码树）
    dest_dist = stage_project_dir / "frontend" / "dist"
    if dest_dist.exists():
        shutil.rmtree(dest_dist)
    shutil.copytree(dist_dir, dest_dist)


def stage_runtime(stage_dir: Path, target: dict, cache_root: Path) -> None:
    runtime = stage_dir / "runtime"
    python_dir = runtime / "python"
    if python_dir.exists():
        shutil.rmtree(python_dir)
    downloads = cache_root / "downloads"
    py = target["python"]
    archive = download_file(py["url"], downloads / py["filename"], py["sha256"], label=py["filename"])
    with tempfile.TemporaryDirectory(dir=str(cache_root), prefix="py-extract-") as td:
        tmp = Path(td)
        extract_tar_no_symlinks(archive, tmp)
        # python-build-standalone install_only 包顶层为 python/；兼容直接 bin/ 的布局
        src_root = tmp / "python" if (tmp / "python").is_dir() else tmp
        shutil.copytree(src_root, python_dir)
    uv = target["uv"]
    uv_wheel = download_file(uv["url"], downloads / uv["filename"], uv["sha256"], label=uv["filename"])
    extract_uv_from_wheel(uv_wheel, runtime / "uv")


def copy_wheels(cache_root: Path, stage_dir: Path, base_wheels: list[str],
                pack_wheels: dict[str, list[str]], built_packs: list[str]) -> None:
    wheelhouse = stage_dir / "runtime" / "wheelhouse"
    base_dir = wheelhouse / "base"
    base_dir.mkdir(parents=True, exist_ok=True)
    for name in base_wheels:
        shutil.copy2(cache_root / "wheels" / name, base_dir / name)
    for pack in built_packs:
        names = pack_wheels.get(pack, [])
        if not names:
            continue
        pdir = wheelhouse / "packs" / pack
        pdir.mkdir(parents=True, exist_ok=True)
        for name in names:
            shutil.copy2(cache_root / "wheels" / name, pdir / name)


def write_launcher(stage_dir: Path) -> None:
    path = stage_dir / "start.sh"
    path.write_text(LAUNCHER, encoding="utf-8", newline="\n")
    try:
        os.chmod(path, 0o755)
    except OSError:
        pass


def _is_exec_rel(rel: str) -> bool:
    return (
        rel == "start.sh"
        or rel == "runtime/uv"
        or rel.startswith("runtime/python/bin/")
    )


def make_tar_gz(stage_dir: Path, tar_path: Path) -> None:
    """打 tar.gz（推荐分发格式：保留权限位，Linux 自带 tar 可直接解压）。"""
    tar_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tar_path.with_name(tar_path.name + ".part")
    base_name = stage_dir.name
    with tarfile.open(tmp, "w:gz", compresslevel=6) as tf:
        for path in sorted(stage_dir.rglob("*")):
            if path.is_symlink():
                continue
            rel_in_stage = path.relative_to(stage_dir).as_posix()
            arc = f"{base_name}/{rel_in_stage}"
            ti = tf.gettarinfo(str(path), arcname=arc)
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            if path.is_dir():
                ti.mode = 0o755
                tf.addfile(ti)
            elif path.is_file():
                executable = bool(path.stat().st_mode & 0o111) or _is_exec_rel(rel_in_stage)
                ti.mode = 0o755 if executable else 0o644
                with open(path, "rb") as src:
                    tf.addfile(ti, src)
    os.replace(tmp, tar_path)


def make_zip(stage_dir: Path, zip_path: Path) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = zip_path.with_name(zip_path.name + ".part")
    base_name = stage_dir.name

    def _is_exec(rel: str) -> bool:
        return _is_exec_rel(rel)

    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(stage_dir.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel_in_stage = path.relative_to(stage_dir).as_posix()
            arc = f"{base_name}/{rel_in_stage}"
            st = path.stat()
            executable = bool(st.st_mode & 0o111) or _is_exec(rel_in_stage)
            mode = 0o755 if executable else 0o644
            zi = zipfile.ZipInfo(arc, date_time=time.localtime(st.st_mtime)[:6])
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.create_system = 3  # Unix，保证 unzip 读取 external_attr
            zi.external_attr = ((mode | stat.S_IFREG) << 16)
            with open(path, "rb") as src, zf.open(zi, "w") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
    os.replace(tmp, zip_path)


# ── 主流程 ───────────────────────────────────────────────────────────

def select_packs(spec: str) -> list[str]:
    raw = (spec or "").strip()
    if not raw:
        return []
    if raw == "all":
        return list(pack_policy.PACK_ORDER)
    names = []
    valid = set(pack_policy.PACK_ORDER)
    for part in raw.split(","):
        name = part.strip()
        if not name:
            continue
        if name not in valid:
            raise SystemExit(f"未知 pack: {name}（可选: {', '.join(pack_policy.PACK_ORDER)} 或 all）")
        if name not in names:
            names.append(name)
    return names


def pack(root: Path, *, target_name: str, version: str | None, out_dir: Path,
         packs_spec: str, skip_frontend_build: bool, cache_dir: Path,
         no_archive: bool = False, archive_format: str = "tar.gz") -> Path:
    if target_name not in TARGETS:
        raise SystemExit(f"不支持的 target: {target_name}（可选: {', '.join(TARGETS)}）")
    target = TARGETS[target_name]
    if version is None:
        version, git = default_version(root)
    else:
        version = sanitize_version(version)
        _, git = default_version(root)

    print(f"[pack] SOTABand {version} → {target_name}", flush=True)
    cache_root = cache_dir.expanduser().resolve()
    cache_root.mkdir(parents=True, exist_ok=True)

    print("[pack] 1/6 构建前端产物", flush=True)
    dist_dir = build_frontend(root, skip_frontend_build)

    print("[pack] 2/6 解析依赖并收集 wheelhouse（自动发现 pyproject + 全部工具 requirements）", flush=True)
    platform_wheels, tool_wheels, all_tools = collect_wheel_sets(root, target_name, target, cache_root)
    all_wheels = sorted(set(platform_wheels) | {w for ws in tool_wheels.values() for w in ws})
    base_wheels = [w for w in all_wheels if pack_policy.classify_wheel(w) == "base"]
    pack_wheels: dict[str, list[str]] = {p: [] for p in pack_policy.PACK_ORDER}
    for w in all_wheels:
        pack = pack_policy.classify_wheel(w)
        if pack != "base":
            pack_wheels.setdefault(pack, []).append(w)
    built_packs = select_packs(packs_spec)

    out_dir = out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stage_name = f"sotaband-{version}-{target['slug']}"
    stage_dir = out_dir / stage_name
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True)

    print("[pack] 3/6 复制裁剪源码 + 预构建前端", flush=True)
    stage_project(root, stage_dir / "SOTABand", dist_dir)

    print("[pack] 4/6 准备独立运行时（CPython + uv）", flush=True)
    stage_runtime(stage_dir, target, cache_root)

    print(f"[pack] 5/6 拷贝 wheelhouse（base {len(base_wheels)} 个；packs: {', '.join(built_packs) or '无'}）",
          flush=True)
    copy_wheels(cache_root, stage_dir, base_wheels, pack_wheels, built_packs)

    manifest = build_manifest(
        version=version, git=git, target_name=target_name, target=target,
        platform_wheels=platform_wheels, base_wheels=base_wheels,
        pack_wheels=pack_wheels, built_packs=built_packs,
        tool_wheels=tool_wheels, all_tools=all_tools,
    )
    (stage_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_launcher(stage_dir)
    (stage_dir / "README.txt").write_text(
        README_TEMPLATE.format(version=version, target=target["slug"], port=8201,
                               archive=stage_dir.name + ".tar.gz"),
        encoding="utf-8", newline="\n")

    zip_path = out_dir / f"{stage_name}.zip"
    artifacts: list[Path] = []
    if not no_archive:
        if archive_format in ("tar.gz", "both"):
            tar_path = out_dir / f"{stage_name}.tar.gz"
            print("[pack] 6/6 打包 tar.gz（保留权限位；Linux 自带 tar 可直接解压）", flush=True)
            make_tar_gz(stage_dir, tar_path)
            artifacts.append(tar_path)
        if archive_format in ("zip", "both"):
            print("[pack] 6/6 打包 zip（保留 start.sh / 运行时可执行位）", flush=True)
            make_zip(stage_dir, zip_path)
            artifacts.append(zip_path)

    base_ready = sum(1 for t in manifest["tools"].values() if t.get("base_ready"))
    total_tools = len(manifest["tools"])
    print(f"[pack] 完成: {stage_dir}")
    for art in artifacts:
        size_mb = art.stat().st_size / 1024 / 1024
        print(f"[pack] 归档: {art} ({size_mb:.1f} MB)")
    print(f"[pack] 工具覆盖: base 可直接离线运行 {base_ready}/{total_tools}；"
          f"未随包的重依赖卷: {', '.join(p for p in pack_policy.PACK_ORDER if p not in built_packs) or '无'}")
    return artifacts[0] if artifacts else stage_dir


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SOTABand 发布包构建脚本")
    ap.add_argument("--target", default="linux-x86_64", choices=sorted(TARGETS),
                    help="目标平台（默认 linux-x86_64）")
    ap.add_argument("--version", default=None, help="版本号（默认取 git describe）")
    ap.add_argument("--out", default=str(ROOT / "dist" / "releases"), help="输出目录")
    ap.add_argument("--packs", default="", help="可选重依赖卷：如 torch,cv 或 all（默认只打 base）")
    ap.add_argument("--skip-frontend-build", action="store_true",
                    help="跳过 npm 构建，复用现有 frontend/dist")
    ap.add_argument("--cache-dir", default=str(ROOT / "dist" / ".cache" / "pack"),
                    help="下载与解析缓存目录")
    ap.add_argument("--format", dest="archive_format", default="tar.gz",
                    choices=["tar.gz", "zip", "both"],
                    help="归档格式（默认 tar.gz：Linux 自带 tar 可解压且保留权限位；zip 需 unzip）")
    ap.add_argument("--no-zip", action="store_true", help="兼容旧参数：只输出展开目录，不打归档包")
    args = ap.parse_args(argv)
    try:
        pack(ROOT, target_name=args.target, version=args.version,
             out_dir=Path(args.out), packs_spec=args.packs,
             skip_frontend_build=args.skip_frontend_build,
             cache_dir=Path(args.cache_dir), no_archive=args.no_zip,
             archive_format=args.archive_format)
    except RuntimeError as exc:
        print(f"[fail] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
