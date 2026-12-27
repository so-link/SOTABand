"""网关本地 HTTP 客户端（Adapter 唯一出口）。

只做 HTTP 收发：提交报文、查回执、读状态快照、媒体列表与下载。
不做协议校验（网关负责）、不做重试（上层按错误码决定）、不打印令牌。
契约出处：《PROTOCOLV1.1-LOCAL-COMMAND.md》。

例外（临时方案，2026-12-21）：真机 1.3.0 的 `/api/status` 不含 HM 云台遥测，
`status()` 在显式启用 `hmtd_ws` 时会把只读 WebSocket 读到的 HM 测量块叠加到
`osd.extensions.hmtd.measurements`（见 hmtd_ws.py 模块说明）。控制仍只走 HTTP。
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests

from . import hmtd_ws as hmtd_ws_mod

# P2：媒体下载流字节上限（正常照片 0.5–2MB，64 MiB 仅作异常/篡改响应兜底）
MAX_MEDIA_DOWNLOAD_BYTES = 64 * 1024 * 1024


def _close_quietly(resp) -> None:
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


class GatewayError(RuntimeError):
    """网络或响应格式错误。"""

    def __init__(self, message: str, status_code: int | None = None,
                 timed_out: bool = False, retryable: bool | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.timed_out = bool(timed_out)
        # 可选重试提示：True/False 为调用方明确标注；None 表示未标注（由上层按状态码判定）。
        self.retryable = retryable


def _validate_origin(url: str) -> str:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise GatewayError(f"网关地址必须是 http(s)://host[:port]：{url}")
    if p.username or p.password or p.path not in ("", "/") or p.query or p.fragment:
        raise GatewayError(f"网关地址只能是 origin，不能带账号/路径/查询/片段：{url}")
    return f"{p.scheme}://{p.netloc}"


def _find_download_url(body) -> str | None:
    """从下载响应里取 URL；按真机样例做宽松解析。

    真机 2026-12-22 样例（13_media_download.json）：{"url": "/media-library/download/<ticket>"}
    即相对网关 origin 的路径，下载 GET 不需要 Bearer；另兼容
    url/download_url/downloadUrl（顶层或 data 内）。其他字段名/鉴权变化再按样本补。
    """
    if not isinstance(body, dict):
        return None
    for key in ("url", "download_url", "downloadUrl"):
        v = body.get(key)
        if isinstance(v, str) and v:
            return v
    data = body.get("data")
    if isinstance(data, dict):
        for key in ("url", "download_url", "downloadUrl"):
            v = data.get(key)
            if isinstance(v, str) and v:
                return v
    return None


def _overlay_hmtd_ws(snapshot: dict, reader: hmtd_ws_mod.HmtdWsTelemetry) -> None:
    """把只读 WebSocket 的 HM 测量块叠加进状态快照（仅当 HTTP 未提供时）。

    - 真机 1.3.0：`/api/status.osd` 只有 V1 基础 OSD，没有 `extensions`，
      这里补上 `osd.extensions.hmtd.measurements` 并标记 `source=ws_accessory`；
    - 未来网关若把扩展测量并入 HTTP，则 HTTP 值优先、不再连 WebSocket；
    - 读不到就什么都不加，caps 层自然降级为“位置质量未知”。
    """
    if not isinstance(snapshot, dict):
        return
    osd = snapshot.get("osd")
    if not isinstance(osd, dict):
        return
    extensions = osd.get("extensions")
    existing = extensions.get("hmtd") if isinstance(extensions, dict) else None
    if isinstance(existing, dict):
        measurements = existing.get("measurements")
        if isinstance(measurements, dict) and isinstance(measurements.get("position"), dict):
            return  # HTTP 已带云台位置遥测，优先用 HTTP
    measurements = reader.get()
    if not isinstance(measurements, dict) or not isinstance(measurements.get("position"), dict):
        return
    new_ext = dict(extensions) if isinstance(extensions, dict) else {}
    new_hmtd = dict(existing) if isinstance(existing, dict) else {}
    new_hmtd["measurements"] = measurements
    new_hmtd["source"] = "ws_accessory"
    new_ext["hmtd"] = new_hmtd
    osd["extensions"] = new_ext


class LocalGateway:
    """与企业网关对话的客户端。

    token 是网关令牌值本身（直接使用，不读文件）；空值直接报错。
    """

    def __init__(self, base_url: str, token: str, timeout_s: float = 12.0,
                 hmtd_ws: bool = False):
        self.base_url = _validate_origin(str(base_url).rstrip("/"))
        self._token = str(token or "").strip()
        if not self._token:
            raise GatewayError("网关令牌为空")
        self.timeout_s = float(timeout_s)
        # TRADEOFF: 临时用未文档化的只读 WebSocket 补 HM 遥测缺口，避免接 MQTT
        # 或等企业改网关；| 降低: 本地 HTTP 读不到位置导致到位判定全超时 |
        # 增加: 依赖未文档化接口、多一个 websocket-client 依赖、短连接开销 |
        # 触发重构条件: 企业提供本地 HTTP 云台遥测读口后删除 hmtd_ws.py 与本开关。
        self._hmtd_ws = (hmtd_ws_mod.HmtdWsTelemetry(self.base_url, self._token)
                         if hmtd_ws else None)

    def __repr__(self) -> str:
        return f"LocalGateway(base_url={self.base_url!r}, token=***)"

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token}"}

    def _request(self, method: str, path: str, **kwargs):
        url = self.base_url + path
        # 网关本地 HTTP 只接受本机回环直连；显式禁用环境代理（文档示例同样绕开代理）
        try:
            return requests.request(method, url, headers=self._headers(),
                                    timeout=self.timeout_s, allow_redirects=False,
                                    proxies={"http": None, "https": None}, **kwargs)
        except requests.exceptions.Timeout as exc:
            # 超时只代表结果未知，不代表请求没发出/没执行
            raise GatewayError(
                f"{method} {path} 请求超时：{type(exc).__name__}",
                timed_out=True,
            ) from exc
        except requests.RequestException as exc:
            raise GatewayError(f"{method} {path} 请求失败：{type(exc).__name__}") from exc

    @staticmethod
    def _topic_path(path: str, topic: str | None) -> str:
        """默认 control 不带 topic 查询参数；其他主题按文档传 ?topic=。"""
        if not topic or topic == "control":
            return path
        return f"{path}?topic={topic}"

    @staticmethod
    def _json(resp) -> dict:
        try:
            body = resp.json()
        except ValueError:
            return {"raw": getattr(resp, "text", "")[:500]}
        return body if isinstance(body, dict) else {"data": body}

    def _get_json(self, path: str, **kwargs) -> dict:
        """GET 并检查 HTTP 状态与 JSON 形状；非 200/非 JSON/非对象都抛 GatewayError。

        只读接口如果只返回 body 不判状态码，5xx/HTML 或 {"code": ...} 错误体
        会被上层当成“成功空数据”；这里统一转成带 status_code 的 GatewayError，
        由调用方按 errors.map_http 映射错误码并如实失败。
        """
        resp = self._request("GET", path, **kwargs)
        status = getattr(resp, "status_code", None)
        if status != 200:
            detail = ""
            try:
                body = resp.json()
                if isinstance(body, dict):
                    for key in ("detail", "error", "message"):
                        val = body.get(key)
                        if isinstance(val, str) and val:
                            detail = val
                            break
            except ValueError:
                pass
            msg = f"GET {path} 失败：HTTP {status}"
            if detail:
                msg += f"（{detail[:200]}）"
            raise GatewayError(msg, status_code=status)
        try:
            body = resp.json()
        except ValueError as exc:
            raise GatewayError(f"GET {path} 响应不是 JSON", status_code=status) from exc
        if not isinstance(body, dict):
            raise GatewayError(f"GET {path} 响应不是 JSON 对象", status_code=status)
        return body

    # ── 指令 ──────────────────────────────────────────────

    def submit(self, topic: str, envelope: dict) -> dict:
        """提交一条报文；返回 {status_code, body}。"""
        path = self._topic_path("/api/local/command", topic)
        resp = self._request("POST", path, json=envelope)
        return {"status_code": resp.status_code, "body": self._json(resp)}

    def query(self, request_id: str, topic: str = "control") -> dict | None:
        """查询回执；404 返回 None。"""
        path = self._topic_path(f"/api/local/command/{request_id}", topic)
        resp = self._request("GET", path)
        if resp.status_code == 404:
            return None
        return {"status_code": resp.status_code, "body": self._json(resp)}

    # ── 只读 ──────────────────────────────────────────────

    def status(self) -> dict:
        """能力与状态快照（启用 hmtd_ws 时叠加只读 WebSocket 的 HM 遥测）。

        真机待验证（暂缓）：只读 WS 连接是否被网关算作本地占用/触发 LOCAL_PRIORITY
        尚未真机确认；当前只读查询、安全门能力快照与参数越界取当前值都会经本方法
        触发 WS 叠加（见 hmtd_ws.py）。
        """
        snapshot = self._get_json("/api/status")
        if self._hmtd_ws is not None:
            _overlay_hmtd_ws(snapshot, self._hmtd_ws)
        return snapshot

    def streams(self) -> dict:
        """本地视频流状态（网关返回哪些通道就返回哪些，本机当前为 0/2/3）。"""
        return self._get_json("/api/local-streams")

    def media_list(self, **filters) -> dict:
        """媒体列表；filters 透传为查询参数。"""
        return self._get_json("/api/media-library", params=filters)

    def ai_result(self, result_id: str) -> dict:
        """单条算法结果（含图片 Base64）。"""
        return self._get_json(f"/api/ai/results/{quote(str(result_id), safe='')}")

    def ai_results(self, **filters) -> dict:
        """算法结果列表/分组元数据（不带图片 Base64）；filters 透传为查询参数。"""
        return self._get_json("/api/ai/results", params=filters)

    # ── 媒体下载 ──────────────────────────────────────────

    def media_download(self, file_id: str, dest_path: str) -> str:
        """取 60 秒下载链接并下载到 dest_path；返回本地路径。

        2026-12-22 真机样例（网关 1.3.0）：POST 返回 `{"url": "/media-library/download/<ticket>"}`
        即相对网关 origin 的路径，且下载目录不带 Bearer 即可 GET；这里按网关
        `base_url` 解析相对地址后再下载（绝对 URL 保持原样）。其他响应字段/鉴权要求
        等真机/接口变更再按实际样本补。
        """
        resp = self._request(
            "POST",
            f"/api/media-library/files/{quote(str(file_id), safe='')}/download",
            json={},
        )
        try:
            if resp.status_code != 200:
                raise GatewayError(f"获取下载链接失败：HTTP {resp.status_code}",
                                   status_code=resp.status_code)
            url = _find_download_url(self._json(resp))
        finally:
            _close_quietly(resp)
        if not url:
            raise GatewayError("下载响应里没有 url 字段", retryable=False)
        # TRADEOFF: 统一 urljoin 解析后按规范化 origin 三元组比对，不靠前缀判 scheme |
        # 降低: 大写 scheme 绕过同源白名单造成 SSRF | 增加: 协议相对跨源 //host 一并显式拒绝 |
        # 触发重构条件: 企业提供额外可信下载域白名单时再扩展为白名单列表
        url = urljoin(self.base_url + "/", url)
        parsed = urlparse(url)
        base_parsed = urlparse(self.base_url)

        def _port(p):
            return p.port or (443 if p.scheme.lower() == "https" else 80)

        same_origin = (
            parsed.scheme.lower() in ("http", "https")
            and not parsed.username and not parsed.password
            and (parsed.scheme.lower(), (parsed.hostname or "").lower(), _port(parsed))
            == (base_parsed.scheme.lower(), (base_parsed.hostname or "").lower(), _port(base_parsed))
        )
        if not same_origin:
            raise GatewayError("下载地址不是网关同源地址，已拒绝", retryable=False)
        try:
            got = requests.get(url, timeout=self.timeout_s, stream=True,
                               allow_redirects=False,
                               proxies={"http": None, "https": None})
        except requests.RequestException as exc:
            raise GatewayError(f"下载失败：{type(exc).__name__}") from exc
        dest = Path(dest_path)
        tmp: Path | None = None
        try:
            if 300 <= got.status_code < 400:
                raise GatewayError(f"下载被重定向（HTTP {got.status_code}），已拒绝",
                                   status_code=got.status_code)
            if got.status_code != 200:
                raise GatewayError(f"下载失败：HTTP {got.status_code}",
                                   status_code=got.status_code)
            dest.parent.mkdir(parents=True, exist_ok=True)
            # TRADEOFF: 先写同目录唯一临时文件，完整落盘后再 os.replace 原子替换 |
            # 降低: 断流/写盘失败把已有同名旧文件截断或删掉，或留半成品 |
            # 增加: 下载期间目录多一个 .part 临时文件，失败路径需清理 |
            # 触发重构条件: 网关提供带校验的官方下载 SDK 时改为 SDK 流式写。
            tmp = dest.with_name(f".{dest.name}.part-{uuid.uuid4().hex}")
            total = 0
            with open(tmp, "wb") as f:
                for chunk in got.iter_content(65536):
                    if chunk:
                        total += len(chunk)
                        if total > MAX_MEDIA_DOWNLOAD_BYTES:
                            raise GatewayError(
                                f"下载内容超过大小上限（{MAX_MEDIA_DOWNLOAD_BYTES} 字节），已中止",
                                retryable=False)
                        f.write(chunk)
            os.replace(tmp, dest)
            tmp = None
        except requests.RequestException as exc:
            raise GatewayError(f"下载中断：{type(exc).__name__}") from exc
        finally:
            _close_quietly(got)
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        return str(dest)
