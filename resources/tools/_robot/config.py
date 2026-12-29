"""Adapter 运行配置。

规则：
- 不区分环境模式：网关地址和令牌由配置决定，同一套本地 HTTP 逻辑；本地假网关
  填它的地址+端口与令牌值即可。
- 唯一配置源是项目根 `.env.robot.local`（独立机器人配置文件，不进平台全局 `.env`，
  已被 `.gitignore` 忽略；格式模板见 `resources/tools/_robot/.env.robot.local.example`），
  只认以下两项：
  - ROBOT_GATEWAY_URL: http(s)://host[:port]（仅 origin，不含账号/路径/查询/片段）
  - ROBOT_TOKEN: 网关令牌值
- 不读进程环境变量（令牌不随环境传播、不经命令行传递）：工具每次调用直接读
  `.env.robot.local` 文件；缺失网关地址或令牌直接报错，不设默认网关。
- TRADEOFF: 单业务凭据放 `.env.robot.local` 由本模块按需直读，不进全局 `.env` 与环境变量 |
  降低: 业务令牌随环境传播给无关工具、半配置阻塞 `scripts/serve.py` 启动 |
  增加: 工具每次调用需直读一次本地文件，且协作者需按模板自建该文件 |
  触发重构条件: 平台后续统一建设插件级私有凭据托管与隔离注入框架时
- HM 云台遥测只读 WebSocket 叠加（临时方案，见 hmtd_ws.py）默认开启，不作为
  用户配置项；仅在直接调用 `load(hmtd_ws=False)` / 测试里显式关闭。
- 读取位置：平台运行时优先用 SOTABAND_ROOT（平台注入的系统根）定位 .env.robot.local；
  独立运行时按共享库自身所在项目根定位。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

# 只读这两个键；不读取平台根 `.env` 中的其它配置。
_ENV_KEYS = ("ROBOT_GATEWAY_URL", "ROBOT_TOKEN")
# 与 config/settings.py::_strip_inline_comment 保持一致的「空白 + #」行内注释规则。
_INLINE_COMMENT_RE = re.compile(r"\s+#.*$")


class ConfigError(RuntimeError):
    """配置缺失或非法。"""


@dataclass(frozen=True)
class RobotConfig:
    gateway_url: str
    # 令牌不参与 repr：避免 dataclass 默认 __repr__ 把令牌打进日志/异常信息。
    token: str = field(repr=False)
    hmtd_ws: bool = False


def default_env_file() -> Path:
    """项目根 `.env.robot.local`：平台注入的 SOTABAND_ROOT 优先，独立运行按共享库位置回推。"""
    root = (os.environ.get("SOTABAND_ROOT") or "").strip()
    if root:
        return Path(root) / ".env.robot.local"
    # 共享库固定位于 <项目根>/resources/tools/_robot/config.py，不随用户目录复制。
    return Path(__file__).resolve().parents[3] / ".env.robot.local"


def read_env_file(path: str | Path) -> dict[str, str]:
    """只解析机器人配置文件中网关相关的两个键；其它键不读取、不注入环境。

    跳过空行与整行注释，`=` 两侧去空白；非引号值的「空白 + # 到行尾」视为行内注释，
    引号值取闭合引号内部内容（其后空白与 # 注释忽略）；按 UTF-8（兼容 utf-8 BOM）读取。
    文件缺失返回空字典；存在但读不了（权限/编码）抛 ConfigError。
    """
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        text = p.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"无法读取配置文件 {p}：{exc}") from exc

    out: dict[str, str] = {}
    for line in text.splitlines():
        t = line.strip()
        if not t or t.startswith("#") or "=" not in t:
            continue
        key, _, val = t.partition("=")
        key = key.strip()
        if key not in _ENV_KEYS:
            continue
        raw = val.strip()
        if raw.startswith(('"', "'")):
            quote = raw[0]
            end = raw.find(quote, 1)
            raw = raw[1:end] if end > 0 else raw.strip('"').strip("'")
        else:
            raw = _INLINE_COMMENT_RE.sub("", raw).strip()
        out[key] = raw
    return out


def load(*, gateway_url: str | None = None, token: str | None = None,
         hmtd_ws: bool | None = None,
         env_file: str | Path | None = None) -> RobotConfig:
    """读取并校验配置；缺失时抛 ConfigError，不静默回落。

    优先级：显式参数 > `.env.robot.local` 文件（env_file 默认 default_env_file()）。
    本函数不读 ROBOT_GATEWAY_URL / ROBOT_TOKEN 环境变量：令牌只从独立文件读取，
    不随进程环境传播。hmtd_ws 默认 True，仅直接调用/测试可显式传 False 关闭。
    """
    file_cfg = read_env_file(env_file if env_file is not None else default_env_file())
    url = (gateway_url or file_cfg.get("ROBOT_GATEWAY_URL") or "").strip()
    tok = (token or file_cfg.get("ROBOT_TOKEN") or "").strip()

    if not url:
        raise ConfigError(
            "缺少网关地址：请参照 resources/tools/_robot/.env.robot.local.example "
            "在项目根 .env.robot.local 中设置 ROBOT_GATEWAY_URL（如 http://127.0.0.1:8088）"
        )
    if not tok:
        raise ConfigError(
            "缺少网关令牌：请参照 resources/tools/_robot/.env.robot.local.example "
            "在项目根 .env.robot.local 中设置 ROBOT_TOKEN"
        )
    parsed = urlparse(url)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ConfigError(f"网关地址端口非法：{url}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConfigError(f"网关地址必须是 http(s)://host[:port]：{url}")
    if (parsed.username or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment):
        raise ConfigError(
            "网关地址只能是 origin（http(s)://host[:port]），"
            f"不能带账号/路径/查询/片段：{url}"
        )

    if hmtd_ws is None:
        hmtd_ws = True

    return RobotConfig(
        gateway_url=f"{parsed.scheme}://{parsed.netloc}",
        token=tok,
        hmtd_ws=bool(hmtd_ws),
    )
