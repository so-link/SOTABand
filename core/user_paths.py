"""项目根 / 用户目录解析（多用户路径规划的单一实现）

规划（2026-11 确认）：

- **PROJECT_ROOT**（项目根，如 /root/SOTABand）：代码仓库——代码、
  .env 配置、出厂种子包（resources/，运行期不解析，仅导入/哈希参照）。
  随 git 分发，只读用途，不放运行数据。
- **USER_HOME**（默认根 = 项目根父目录下的 `SB-USER`，与项目根平级；
  可用环境变量 SOTABAND_HOME 覆盖）：
  用户数据一律落在 ``<USER_HOME_ROOT>/<uid>/`` 下（扁平布局，无中间层）：

      platform.db          会话/消息/任务历史/cron/审计/个人偏好（SQLite）
      tools/ agents/ data/ models/   用户的工具/Agent/数据集/模型（资源空间）
      uploads/             对话附件与工作区上传
      plots/               工具绘图产物
      workspace_tools.json 工具空间清单
      workspace_tree.json  工作区文件树
      agent_logs/          Agent 执行步骤日志

- **超级用户 uid = "0"**（目录 <USER_HOME_ROOT>/0/）：类比 Linux root，
  沿用迁移脚本已经落地的 0 号目录，历史数据（对话/私有资源/上传/工作区
  清单）天然归属超管，无需再搬一次。密码来自 .env
  ``SOTABAND_ROOT_PASSWORD``；用户名/显示名在用户表（见 core.auth）。
- **系统用户 uid = "100"**（目录 <USER_HOME_ROOT>/100/）：类比 Linux 的
  root/bin 等系统账号。公共资源（内置数据集/工具/模型/Agent、系统定时
  任务）一律归属它；**不可登录、无密码**，仅超管可代管（领取短时令牌，
  见 POST /api/auth/act-as-system）。
- **普通用户 uid 从 1000 起**（类比 Linux 普通账号），由系统顺序分配、
  不可修改，目录如 <USER_HOME_ROOT>/1000/。uid < 1000 的号位是保留位，
  永远不会分配给普通用户。

登录后（core/auth）取登录用户 id；无登录态读环境变量 SOTABAND_USER_ID；
都没有就是超管 "0"。

**系统级例外（不属于任何用户）**：
- ``users.json`` / ``secret.key``（登录用户表与令牌密钥）：平台级实体，
  验证任何用户的令牌都需要同一把密钥 → USER_HOME_ROOT/_platform/auth/。
  源码目录（PROJECT_ROOT）只放代码，不放运行数据。
- 公共资源归属系统用户 "100"（内置资源运行期安装进系统目录后，
  owner 统一为 "100"）。
"""

from __future__ import annotations

import contextvars
import logging
import os
import re
from pathlib import Path, PureWindowsPath

from config.settings import settings

# 项目根：代码仓库目录（只放代码与出厂种子包，不放运行数据）
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 旧版默认根（仅用于存量数据兼容探测；新部署默认落在项目根父目录下）
_LEGACY_USER_HOME_ROOT = Path("/root/SB-USER")


def _resolve_user_home_root() -> Path:
    """用户目录根：SOTABAND_HOME > 默认（项目根父目录/SB-USER）。

    兼容存量机器：未显式配置且新默认路径不存在、旧默认 /root/SB-USER 存在时，
    继续沿用旧路径并提示迁移（否则升级后原有数据会“凭空消失”）。
    与工具模板/构建器的兜底 ``PROJECT_ROOT.parent / "SB-USER"`` 保持同一算法。
    """
    env = os.environ.get("SOTABAND_HOME", "").strip()
    if env:
        return Path(env).expanduser()
    default = PROJECT_ROOT.parent / "SB-USER"
    if not default.exists() and _LEGACY_USER_HOME_ROOT.exists():
        logging.getLogger(__name__).warning(
            "未找到 %s，继续使用旧默认用户目录 %s；如需迁移请移动数据目录或设置 SOTABAND_HOME",
            default, _LEGACY_USER_HOME_ROOT,
        )
        return _LEGACY_USER_HOME_ROOT
    return default


USER_HOME_ROOT = _resolve_user_home_root()

# 超级用户 uid（无登录态时的回退值，见 current_uid）
DEFAULT_UID = "0"

# 系统用户 uid：公共资源（内置数据集/工具/模型/Agent、系统定时任务）的归属。
# 类比 Linux 系统账号，落在普通用户段（≥1000）之下的保留位，不可登录、无密码，
# 仅超管可代管。见 core.auth。
SYSTEM_UID = "100"

# uid 消毒：只允许安全字符，防 token/env 注入路径穿越
_UID_RE = re.compile(r"[^A-Za-z0-9_.-]")

# 执行身份：Agent 子进程内按「本轮 execute / 本次 RPC」设置。
#
# 为什么需要它：``SOTABAND_USER_ID`` 是**进程级**环境变量，Agent 子进程常驻
# 并被多用户复用时，一轮覆写会影响同一进程里的其它协程；而模块级常量
# （工具/Agent 模板的 ``_USER_HOME``）更是在导入时就固化，永远看不到后续覆写。
# contextvar 随 asyncio task 复制、互不干扰，是「实时当前身份」的权威来源。
#
# 优先级见 :func:`current_uid`：登录身份 > 执行身份 > 环境变量 > "0"。
_exec_uid: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "sotaband_exec_uid", default=None
)


def set_exec_uid(uid: str | None):
    """设置当前执行身份，返回 token 供 :func:`reset_exec_uid`。

    只影响当前协程/任务及其派生子任务，不污染同进程的其它用户请求。
    """
    return _exec_uid.set(sanitize_uid(uid) if uid else None)


def reset_exec_uid(token) -> None:
    """恢复上一个执行身份（必须与 set 成对出现）。"""
    _exec_uid.reset(token)


def exec_uid() -> str | None:
    """当前协程的执行身份；未设置返回 None。"""
    return _exec_uid.get()


def sanitize_uid(uid: str) -> str:
    uid = _UID_RE.sub("_", str(uid or "").strip())
    return uid or DEFAULT_UID


def is_onboard_mode() -> bool:
    return settings.runtime.mode == "onboard"


def onboard_runtime_dir() -> Path:
    return settings.runtime.runtime_dir


def onboard_run_db() -> Path:
    return onboard_runtime_dir() / "run.db"


def onboard_run_audit_db() -> Path:
    return onboard_runtime_dir() / "run_audit.db"


def onboard_artifacts_dir() -> Path:
    return onboard_runtime_dir() / "artifacts"


def current_uid() -> str:
    """当前用户 ID：登录身份 > 执行身份（contextvar）> SOTABAND_USER_ID > "0"。

    登录身份优先：Web 请求线程里 contextvar 由鉴权中间件设置，agent 子进程内
    为空，于是落到执行身份；两者都没有才回退到进程 env（兼容直跑脚本）。
    """
    if is_onboard_mode():
        return settings.runtime.device_uid
    try:
        from core.auth.session import current_identity
        rid = current_identity()
        if rid:
            return sanitize_uid(rid)
    except Exception:
        logging.getLogger(__name__).debug("身份上下文不可用", exc_info=True)
    exec_id = _exec_uid.get()
    if exec_id:
        return sanitize_uid(exec_id)
    env = os.environ.get("SOTABAND_USER_ID", "").strip()
    return sanitize_uid(env) if env else DEFAULT_UID


def user_home(uid: str | None = None) -> Path:
    """用户目录（不自动创建；写操作前各自 mkdir）。"""
    if is_onboard_mode():
        return onboard_artifacts_dir()
    return USER_HOME_ROOT / (sanitize_uid(uid) if uid is not None else current_uid())


def platform_db(uid: str | None = None) -> Path:
    """该用户的 SQLite（会话/任务/cron/审计同库）。"""
    if is_onboard_mode():
        return onboard_runtime_dir() / "platform.db"
    return user_home(uid) / "platform.db"


def runtime_env(extra: dict | None = None) -> dict:
    """子进程（工具脚本 / Agent / 调试沙箱）统一环境变量。

    生成的工具与 Agent 代码**只能靠这些变量定位目录**——不允许绝对路径，
    也不允许 ``Path(__file__).parents[N]`` 反推根目录（资源搬到任何深度、
    换用户目录、复制到系统目录或换机器，反推都会算错）。

    取值时机是关键：本函数每次都按**当前执行身份**现算（:func:`current_uid`
    读 contextvar），因此只在「拉起子进程」的那一刻调用它才是正确的。把结果
    缓存在常驻进程里，就会退化成启动者快照。

    - ``SOTABAND_ROOT``      项目根（代码 + 出厂种子包），只读用途
    - ``SOTABAND_USER_HOME`` 当前用户目录，一切产物写这里
    - ``SOTABAND_USER_ID``   当前用户 ID
    """
    env = {
        "SOTABAND_ROOT": str(PROJECT_ROOT),
        "SOTABAND_USER_HOME": str(user_home()),
        "SOTABAND_USER_ID": current_uid(),
    }
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    # 覆盖宿主继承来的凭据，也防止子进程重新从工作台 .env 加载。
    env.update(SOTABAND_CHILD_PROCESS="1", SOTABAND_OPS_TOKEN="", SOTABAND_ONBOARD_CONFIG="")
    if is_onboard_mode():
        runtime = settings.runtime
        env.update(
            SOTABAND_MODE="onboard", SOTABAND_DEVICE_ID=runtime.device_id,
            SOTABAND_DEVICE_UID=runtime.device_uid, SOTABAND_USER_ID=runtime.device_uid,
            SOTABAND_OWNER_UID=runtime.device_uid, SOTABAND_USER_HOME=str(user_home()),
            SOTABAND_RUNTIME_DIR=str(runtime.runtime_dir), SOTABAND_RELEASE_ROOT=str(runtime.release_root),
            SOTABAND_ALLOW_AGENT_HTTP=str(runtime.allow_agent_http),
            PYTHONDONTWRITEBYTECODE="1",
        )
    return env


def auth_dir() -> Path:
    """系统级认证目录（用户表 + 令牌密钥）：平台实体，不随用户走。

    放用户根下的 _platform/（非数字目录一律不是用户），不落源码目录。
    """
    return USER_HOME_ROOT / "_platform" / "auth"


# ── 用户目录内相对路径校验（文件夹上传 / 数据集增删对象共用） ──
# 以下常量与 :func:`safe_rel_path` 是从 ``app/api/routes/file_routes.py``
# 下沉来的唯一实现：上传接口与数据集编辑接口都接收浏览器给的相对路径，
# 两处各维护一份校验迟早会漏掉一条绕过写法。纯核心层只抛 ``ValueError``，
# HTTP 状态码由路由层自行包装。

REL_PATH_MAX_LEN = 1024
REL_PATH_MAX_PARTS = 32
REL_SEGMENT_MAX = 255
# Windows 文件名禁用字符 + 控制字符
_REL_PATH_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
# Windows 保留设备名：CON / NUL / COM1 … 在 NTFS 上创建会失败或行为异常
_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CLOCK$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_rel_path(raw: str) -> str:
    """校验并归一化「用户目录内的相对路径」。

    接受形如 ``mydata/images/a.jpg`` 的 POSIX 分隔路径，返回同样形态。
    非法一律抛 ``ValueError``，不做"尽力修复"——修复过的路径更容易写出
    预期之外的位置。

    挡掉的写法（都有对应的绕过手法，缺一条就是路径穿越）：
    - 反斜杠：Windows 分隔符，``a\\..\\..\\x`` 在只检查 "/" 的实现里会漏
    - 盘符：``E:/x`` 在 Windows 上被 Path 当作绝对路径，直接跳到 E 盘
    - 前导 "/"：绝对路径
    - ".." / "." / 空段：``a//b`` 这类会被某些路径函数压缩，结果和预期不一致
    - Windows 禁用字符与控制字符
    """
    s = (raw or "").strip()
    if not s:
        raise ValueError("文件相对路径为空")
    if len(s) > REL_PATH_MAX_LEN:
        raise ValueError("文件相对路径过长")
    if "\\" in s:
        raise ValueError("文件相对路径不能含反斜杠")
    # 盘符必须在归一化前判断：PureWindowsPath 才认 "E:/x"
    if PureWindowsPath(s).drive:
        raise ValueError("文件相对路径不能含盘符")
    if s.startswith("/"):
        raise ValueError("文件相对路径不能是绝对路径")

    parts = s.split("/")
    if len(parts) > REL_PATH_MAX_PARTS:
        raise ValueError("文件相对路径层级过深")
    for part in parts:
        if not part or part in (".", ".."):
            raise ValueError(f"文件相对路径含非法片段: {part!r}")
        if _REL_PATH_BAD_CHARS.search(part):
            raise ValueError(f"文件名含非法字符: {part!r}")
        if len(part) > REL_SEGMENT_MAX:
            raise ValueError(f"文件名过长（>{REL_SEGMENT_MAX} 字符）: {part[:20]}…")
        # Windows 会把结尾的点和空格静默去掉，导致两个不同名字落到同一文件
        if part.rstrip(" .") != part:
            raise ValueError(f"文件名不能以点或空格结尾: {part!r}")
        # 保留设备名对扩展名同样生效（CON.txt 也是 CON）
        stem = part.split(".")[0].strip().upper()
        if stem in _WIN_RESERVED_NAMES:
            raise ValueError(f"文件名是 Windows 保留名: {part!r}")
    return "/".join(parts)


def execution_output_dir(run_id: str, node_id: str, activation_id: str) -> Path:
    """Unique writable root for a graph activation, relative to the executing UID."""
    home = user_home().resolve()
    folder = (home / "runs" / run_id / node_id / activation_id).resolve()
    if not folder.is_relative_to(home):
        raise ValueError("invalid graph output directory")
    folder.mkdir(parents=True, exist_ok=True)
    return folder
