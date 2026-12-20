"""Release closure, resource validation and execution boundaries."""

import pytest

from core.api.policy import deployment_apis
from core.executor.gateway import ToolGateway
from core.executor.tool_executor import ToolExecutor
from core.resource.governance import ToolGovernanceMeta
from core.runtime.release import LocalWorkspaceReleaseLoader
from core.security.trusted_boundary import scan_registered
from tests.platform_base.mocks.release import AGENT, Workspace

pytestmark = pytest.mark.unit


@pytest.fixture
def w(tmp_path, monkeypatch):
    return Workspace(tmp_path, monkeypatch)


def load(w):
    w.save()
    return LocalWorkspaceReleaseLoader(w.root).load()


def test_service_dependency_not_role(w):
    w.scheme["infra_deps"] = ["start"]
    with pytest.raises(ValueError, match="缺失部署服务"):
        load(w)
    w.service()
    w.scheme["infra_deps"] = ["svc"]
    w.add("agent", "ignored", "broken syntax")
    assert load(w).allowed_agent_ids == {"entry", "listener"}


def test_no_repeated_implementation(w):
    w.scheme["roles"]["another"] = {"agent_id": "entry"}
    with pytest.raises(ValueError, match="重复绑定"):
        load(w)


def test_empty_and_disabled(w):
    w.scheme["enabled"] = False
    assert not load(w).agents
    w.service()
    w.config["services"][0]["allowed_tools"] = ["compute"]
    assert load(w).scope == {"agents": ["listener"], "tools": ["compute"]}


def test_api_baseline_and_explicit(w):
    r = load(w)
    assert "api-data-list" in r.api_ids()
    assert "api-data-list" not in r.api_ids("entry")
    w.service()
    w.config["api_permissions"] = {
        "host": ["api-model-get"],
        "services": {"svc": ["api-tool-list"]},
    }
    with pytest.raises(PermissionError):
        load(w)
    w.approve("agent", "listener", "api:api-tool-list")
    r = load(w)
    assert r.api_ids() == ["api-model-get"]
    assert deployment_apis(r.deployment, "listener") == ["api-tool-list"]
    assert not r.api_ids("entry") and not r.api_ids(None, tool=True)
    w.config["api_permissions"]["host"] = ["api-agent-stop"]
    with pytest.raises(ValueError):
        load(w)


@pytest.mark.parametrize("field", ["allowed_http", "allowed_callers", "side_effect"])
def test_declaration_never_grants_approval(w, field):
    if field == "allowed_http":
        w.rows["agent"]["entry"]["governance"][field] = True
    else:
        w.rows["tool"]["compute"]["governance"][field] = (
            ["entry"] if field == "allowed_callers" else "non_idempotent"
        )
    with pytest.raises(PermissionError):
        load(w)


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_typed_approval_scan(w, newline):
    src = "import socket\n" + AGENT
    path = w.add("agent", "entry", src, trust_level="trusted_boundary")
    path.write_text(src, encoding="utf8", newline=newline)
    w.approve("agent", "entry", imports=["socket"])
    w.save()
    meta = {"trust_level": "trusted_boundary"}
    signed = path.read_bytes().decode("utf8")
    assert scan_registered(signed, "entry", meta, resource_kind="agent").ok
    assert not scan_registered(signed, "entry", meta, resource_kind="tool").ok
    other = src if newline == "\r\n" else src.replace("\n", "\r\n")
    assert not scan_registered(other, "entry", meta, resource_kind="agent").ok
    r = load(w)
    assert r.read_code("agent", "entry") == signed
    path.write_bytes(other.encode("utf8"))
    with pytest.raises(PermissionError):
        r.read_code("agent", "entry")
    with pytest.raises(PermissionError):
        load(w)


@pytest.mark.parametrize("side", ["unknown", "non_idempotent"])
def test_no_implicit_retry(side):
    assert (
        ToolGovernanceMeta(side_effect=side, retry_policy="before_dispatch").retry_policy == "never"
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"status": "success", "data": 4}, "succeeded"),
        ({"status": "failed", "code": "APP_ERROR"}, "failed"),
        ({"status": "failed", "code": "TIMEOUT"}, "unknown"),
        ({"status": "success", "dispatch_state": "unknown"}, "unknown"),
        ({}, "unknown"),
    ],
)
def test_transport_outcome(raw, expected):
    ids = {"operation_id": "x", "request_id": "r"}
    assert ToolGateway.normalize(ids, raw).status == expected


async def test_no_direct_execution(w):
    assert (await ToolExecutor.execute("compute", {}))["message"] == "ToolGateway required"
