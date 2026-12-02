"""市场配置、Hub 故障映射及签名下载地址的单元测试，全程不访问网络。"""

from unittest.mock import Mock

import pytest
import requests
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.routes import market_routes as market

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("value", [None, " ", "不是网址", "ftp://hub.test",
                                   "https://user@hub.test", "https://hub.test/?q=1",
                                   "https://hub.test/#section"])
def test_invalid_site_configuration(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("SOTABAND_HUB_URL", raising=False)
    else:
        monkeypatch.setenv("SOTABAND_HUB_URL", value)
    with pytest.raises(HTTPException) as exc:
        market._market_url()
    assert exc.value.status_code == 503


def test_site_preserves_deployment_prefix(monkeypatch):
    monkeypatch.setenv("SOTABAND_HUB_URL", " https://hub.test/team/ ")
    assert market._market_url() == "https://hub.test/team"


@pytest.mark.parametrize(("upstream", "expected"), [
    (302, 502), (404, 404), (500, 502),
    (requests.ConnectionError(), 502), (requests.Timeout(), 504),
])
def test_upstream_error_mapping(monkeypatch, upstream, expected):
    get = Mock()
    if isinstance(upstream, int):
        get.return_value.status_code = upstream
    else:
        get.side_effect = upstream
    monkeypatch.setattr(requests.Session, "get", get)
    with pytest.raises(HTTPException) as exc:
        market._get("https://hub.test", "resources", market.Catalog)
    assert exc.value.status_code == expected


def test_invalid_catalog_is_an_upstream_error(monkeypatch):
    response = Mock(status_code=200)
    response.json.return_value = {"items": []}  # 缺少页码和总数，不能当成空库。
    monkeypatch.setattr(requests.Session, "get", Mock(return_value=response))
    with pytest.raises(HTTPException) as exc:
        market._get("https://hub.test", "resources", market.Catalog)
    assert exc.value.status_code == 502


def test_download_keeps_signature_verbatim():
    # 查询参数的顺序、转义和长度均可能参与对象存储的签名计算。
    url = "https://cdn.test/pkg?name=a%2Fb&sig=" + "a" * 3200 + "%2B%3D"
    assert market.Download(url=url).url == url


@pytest.mark.parametrize("url", ["", "/relative.zip", "ftp://cdn.test/pkg"])
def test_download_requires_http_address(url):
    with pytest.raises(ValidationError):
        market.Download(url=url)
