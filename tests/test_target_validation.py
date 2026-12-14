"""Check four-attribute references and actual protocol capabilities before dispatch; never guess provider names."""
from types import SimpleNamespace

import pytest

from orchestra.external_sub import ExternalSub
from orchestra.targets import TargetError, parse_execution_targets


def native_spec(**changes):
    return {"agent": "claude_code", "gateway": "workbuddy", "model": "hy4-preview-f",
            "account": {"mode": "configured", "ref": "wk"}, "provider": "wk", **changes}


def provider(**changes):
    return SimpleNamespace(adapter="openai_compatible", protocols={}, translate=False,
                           models={"hy4-preview-f": object()}, **changes)


def test_http_target_rejects_unavailable_messages_protocol():
    with pytest.raises(TargetError, match="Anthropic Messages"):
        parse_execution_targets({"wk": native_spec()}, {"wk": provider()}, None)


def test_http_target_accepts_explicit_translation():
    spec = provider()
    spec.translate = True
    target = parse_execution_targets({"wk": native_spec()}, {"wk": spec}, None)["wk"]
    assert target.account == {"mode": "configured", "ref": "wk"}
    assert target.gateway == "workbuddy"


@pytest.mark.parametrize("changes", [
    {"account": {"mode": "auto", "ref": "different-provider"}},
    {"gateway": "seatmux"},
])
def test_http_target_account_must_bind_its_provider(changes):
    with pytest.raises(TargetError, match="account policy"):
        parse_execution_targets({"wk": native_spec(**changes)}, {"wk": provider()}, None)


@pytest.mark.parametrize("gateway,account", [
    ("cpa", {"mode": "auto", "ref": "antigravity"}),
    ("seatmux", {"mode": "configured", "ref": "antigravity"}),
    ("seatmux", {"mode": "auto", "ref": "wk"}),
])
def test_agy_gateway_and_account_strategy_match_actual_adapter(gateway, account):
    spec = {"agent": "agy", "gateway": gateway, "account": account,
            "model": "gemini-4-hydrogen-medium", "provider": None}
    with pytest.raises(TargetError, match="seatmux"):
        parse_execution_targets({"hydrogen4": spec}, {}, ExternalSub("/bin/true", "/tmp/test-state"))
