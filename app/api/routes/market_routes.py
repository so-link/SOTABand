"""在线工具库的只读接口。市场独立部署，站点由管理员在 .env 中选择。"""

import os
from typing import TypeVar
from uuid import UUID

import requests
from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    HttpUrl,
    TypeAdapter,
    ValidationError,
    computed_field,
    field_validator,
)

from core.migration.tool_bundle import BUNDLE_VERSION, MAX_BUNDLE_MB

router = APIRouter()
MarketResponse = TypeVar("MarketResponse", bound=BaseModel)


class Release(BaseModel):
    # id 是 Hub 的发布记录，sha256 校验下载的 ZIP。两者都不表示本地分支。
    id: UUID
    version: str
    notes: str
    dependencies: str
    minAppVersion: str | None
    fileName: str
    size: int
    sha256: str
    inspection: str | None = None
    formatVersion: int | None = None

    @computed_field
    @property
    def compatibilityHint(self) -> str:
        """以本机导入器为准。旧站点的 formatVersion 来自表单，单凭该值无法识别标准包。"""
        if self.size > MAX_BUNDLE_MB * 1024**2:
            return f"此包超过本地导入上限（{MAX_BUNDLE_MB} MiB），可下载原包"
        if self.inspection == "bundle" and self.formatVersion and self.formatVersion > 0:
            if self.formatVersion > BUNDLE_VERSION:
                return f"工具包格式 v{self.formatVersion}，本机最高支持 v{BUNDLE_VERSION}"
            return f"标准工具包 v{self.formatVersion}，导入时将进一步校验"
        return {
            "generic": "通用 ZIP，无法直接导入 SOTABand",
            "invalid": "ZIP 结构或工具清单无效，无法直接导入 SOTABand",
            "unchecked": "包内目录或清单超出检测范围，兼容性未确认",
        }.get(self.inspection or "", "兼容性未检测")


class Author(BaseModel):
    name: str


class Tool(BaseModel):
    id: UUID
    title: str
    summary: str
    description: str
    tags: list[str]
    license: str
    author: Author
    releases: list[Release]


class Catalog(BaseModel):
    items: list[Tool]
    page: int
    pages: int
    total: int


def _market_url() -> str:
    value = os.getenv("SOTABAND_HUB_URL", "").strip().rstrip("/")
    if not value:
        raise HTTPException(503, "尚未配置在线工具库，请设置 SOTABAND_HUB_URL 后重启后端")
    try:
        url = TypeAdapter(HttpUrl).validate_python(value)
    except ValidationError:
        raise HTTPException(503, "在线工具库地址配置无效") from None
    if url.username or url.password or url.query or url.fragment:
        raise HTTPException(503, "在线工具库地址应填写站点根地址")
    return str(url).rstrip("/")


def _get(base: str, path: str, model: type[MarketResponse],
         params: dict | None = None) -> MarketResponse:
    # 仅请求配置站点的固定 API。使用独立会话，避免携带本地登录令牌或系统 netrc 凭据。
    try:
        with requests.Session() as session:
            session.trust_env = False
            res = session.get(f"{base}/api/v1/{path}", params=params,
                              timeout=(4, 15), allow_redirects=False)
        if res.status_code == 404:
            raise HTTPException(404, "该资源或版本已下架，或已不存在")
        if res.status_code != 200:
            raise HTTPException(502, "工具共享站点暂时无法提供服务")
        return model.model_validate(res.json())
    except requests.Timeout:
        raise HTTPException(504, "连接工具共享站点超时，请稍后重试") from None
    except requests.RequestException:
        raise HTTPException(502, "无法读取工具共享站点，请检查站点地址和网络") from None
    except ValueError:
        raise HTTPException(502, "工具共享站点返回的数据格式不兼容") from None


@router.get("/tools")
def list_tools(q: str = Query("", max_length=100), page: int = Query(1, ge=1, le=1000)):
    base = _market_url()
    result = _get(base, "resources", Catalog, {"type": "tool", "q": q.strip(), "page": page})
    return {**result.model_dump(), "site": base}


@router.get("/tools/{tool_id}")
def tool_detail(tool_id: UUID):
    return _get(_market_url(), f"resources/{tool_id}", Tool)


class Download(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def check_signed_url(cls, value: str) -> str:
        # 对象存储的签名可能很长。校验协议后保留原串，避免重组路径或查询参数使签名失效。
        TypeAdapter(AnyHttpUrl).validate_python(value)
        return value


@router.get("/releases/{release_id}/download")
def download_release(release_id: UUID, response: Response):
    # 每次点击才领取短期签名。文件可以位于对象存储，浏览器直接下载原包；
    # 本机不解压、不改写 manifest，也不会在当前用户的工具仓库产生记录。
    link = _get(_market_url(), f"releases/{release_id}/download", Download)
    response.headers["Cache-Control"] = "no-store"
    return {"url": link.url}
