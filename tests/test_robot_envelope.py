"""Adapter 底座单测：报文构造与校验、错误码映射。

不依赖网关、不依赖真机；只验证纯函数。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import envelope, errors  # noqa: E402


def test_build_produces_valid_envelope():
    env = envelope.build("ptz_position", {"channel": 2, "p": 30})
    assert env["version"] == "1.1"
    assert env["action"] == "ptz_position"
    assert env["params"] == {"channel": 2, "p": 30}
    assert 1 <= env["ttl_ms"] <= 5000
    assert len(env["id"]) <= 64
    assert envelope.validate(env, now=env["ts"]) == []


def test_build_rejects_smuggled_business_keys():
    for key in ("id", "ts", "ttl_ms", "mission_id", "step_id", "alert_id", "version"):
        try:
            envelope.build("ptz_position", {"channel": 2, key: "x"})
        except ValueError as exc:
            assert key in str(exc)
        else:
            raise AssertionError(f"应当拒绝夹带 {key}")


def test_build_rejects_bad_ttl():
    for ttl in (0, 5001, -1):
        try:
            envelope.build("ptz_position", {}, ttl_ms=ttl)
        except ValueError:
            pass
        else:
            raise AssertionError(f"应当拒绝 ttl={ttl}")


def test_validate_rejects_numeric_version():
    env = envelope.build("ptz_position", {})
    env["version"] = 1.1
    problems = envelope.validate(env, now=env["ts"])
    assert any("version" in p for p in problems)


def test_validate_rejects_long_id():
    env = envelope.build("ptz_position", {}, request_id="a" * 65)
    problems = envelope.validate(env, now=env["ts"])
    assert any("id" in p for p in problems)


def test_validate_rejects_future_ts():
    env = envelope.build("ptz_position", {})
    problems = envelope.validate(env, now=env["ts"] - 5000)
    assert any("ts" in p for p in problems)


def test_validate_rejects_bad_ttl_type():
    env = envelope.build("ptz_position", {})
    env["ttl_ms"] = "5000"
    problems = envelope.validate(env, now=env["ts"])
    assert any("ttl" in p for p in problems)


def test_map_http_codes():
    assert errors.map_http(429) == ("RATE_LIMITED", True)
    assert errors.map_http(504) == ("TIMEOUT", False)
    assert errors.map_http(403) == ("PRECONDITION_FAILED", False)
    assert errors.map_http(400) == ("INVALID_PARAMS", False)


def test_retryable_semantics():
    assert errors.is_retryable("RATE_LIMITED") is True
    assert errors.is_retryable("TIMEOUT") is True
    assert errors.is_retryable("TIMEOUT", dangerous=True) is False
    assert errors.is_retryable("ACTION_UNSUPPORTED") is False


def test_normalize_unknown_code():
    assert errors.normalize("OK") == "INTERNAL_ERROR"
    assert errors.normalize("RATE_LIMITED") == "RATE_LIMITED"
    assert errors.normalize(None) == "INTERNAL_ERROR"


def test_validate_rejects_smuggled_business_keys():
    env = envelope.build("ptz_position", {"channel": 2})
    env["params"]["mission_id"] = "M-1"
    problems = envelope.validate(env, now=env["ts"])
    assert any("不得夹带" in p and "mission_id" in p for p in problems)


def test_build_rejects_bool_ttl():
    try:
        envelope.build("ptz_position", {}, ttl_ms=True)
    except ValueError:
        pass
    else:
        raise AssertionError("bool ttl 应当拒绝")
