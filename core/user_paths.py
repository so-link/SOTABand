"""项目根 / 用户目录解析（多用户路径规划的单一实现）

规划（2026-11 确认）：

- **PROJECT_ROOT**（默认 = 项目根 /root/SOTABand）：代码仓库——代码、
  .env 配置、出厂种子包（resources/，运行期不解析，仅导入/哈希参照）。
  随 git 分发，只读用途，不放运行数据。
- **USER_HOME**（默认根 /root/SB-USER，可用环境变量 SOTABAND_HOME 覆盖）：
  用户数据一律落在 ``<USER_HOME_ROOT>/<uid>/`` 下（扁平布局，无中间层）：

      platform.db          会话/消息/任务历史/cron/审计/个人偏好（SQLite）
      tools/ agents/ data/ models/   用户的工具/Agent/数据集/模型（资源空间）
      uploads/             对话附件与工作区上传
      plots/               工具绘图产物
      workspace_tools.json 工具空间清单
      workspace_tree.json  工作区文件树
      agent_logs/          Agent 执行步骤日志

- **超级用户 uid = "0"**（目录 /root/SB-USER/0/）：类比 Linux root，
  沿用迁移脚本已经落地的 0 号目录，历史数据（对话/私有资源/上传/工作区
  清单）天然归属超管，无需再搬一次。密码来自 .env
  ``SOTABAND_ROOT_PASSWORD``；用户名/显示名在用户表（见 core.auth）。
- **系统用户 uid = "100"**（目录 /root/SB-USER/100/）：类比 Linux 的
  root/bin 等系统账号。公共资源（内置数据集/工具/模型/Agent、系统定时
  任务）一律归属它；**不可登录、无密码**，仅超管可代管（领取短时令牌，
  见 POST /api/auth/act-as-system）。
- **普通用户 uid 从 1000 起**（类比 Linux 普通账号），由系统顺序分配、
  不可修改，目录如 /root/SB-USER/1000/。uid < 1000 的号位是保留位，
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
from pathlib import Path

from config.settings import settings

# 项目根：代码仓库目录（只放代码与出厂种子包，不放运行数据）
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 用户目录根：默认 /root/SB-USER；可用 SOTABAND_HOME 覆盖
USER_HOME_ROOT = Path(os.environ.get("SOTABAND_HOME", "/root/SB-USER"))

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


def onboard_mission_db() -> Path:
    return onboard_runtime_dir() / "mission.db"


def onboard_audit_db() -> Path:
    return onboard_runtime_dir() / "audit.db"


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
