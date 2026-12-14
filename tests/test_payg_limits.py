"""Paid spending-limit configuration boundaries; synthetic YAML and pure data only, no requests."""

from __future__ import annotations

import math

import pytest
import yaml

from orchestra.config import ConfigError, GatewayConfig
from orchestra.types import PaygLimits


_FIELDS = ("daily_soft_limit_usd", "daily_hard_limit_usd")
_INVALID = (math.nan, math.inf, -math.inf, -1.0)


@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize("value", _INVALID)
def test_invalid_limit_cannot_enter_money_gate(field, value):
    with pytest.raises(ValueError, match="finite and nonnegative"):
        PaygLimits(mode="cost_first", **{field: value})


@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize("value", _INVALID)
def test_yaml_rejects_invalid_limit_as_config_error(tmp_path, field, value):
    source = tmp_path / "providers.yaml"
    source.write_text(yaml.safe_dump({
        "control": {"payg": {"mode": "cost_first", field: value}},
        "providers": {"synthetic": {
            "adapter": "anthropic", "base_url": "http://127.0.0.1:1",
            "api_key_env": "PAYG_TEST_ONLY_KEY", "cache_domain": "synthetic",
            "billing": "payg", "models": {"synthetic-model": {}},
        }},
        "model_aliases": {"synthetic": ["synthetic/synthetic-model"]},
    }), encoding="utf-8")
    with pytest.raises(ConfigError, match="finite and nonnegative"):
        GatewayConfig.load(source)


@pytest.mark.parametrize("limit", [0.0, 5.0])
def test_cost_first_keeps_exact_hard_limit_boundary(limit):
    limits = PaygLimits(mode="cost_first", daily_hard_limit_usd=limit)
    if limit > 0:
        assert limits.blocks(limit - 0.01) == (False, "ok")
    assert limits.blocks(limit)[0] is True
    assert limits.blocks(limit + 1)[0] is True


def test_existing_default_and_unlimited_contracts_remain():
    assert PaygLimits().blocks(1000) == (False, "ok")
    assert PaygLimits(mode="cost_first").blocks(1000) == (False, "ok")
    assert PaygLimits(daily_hard_limit_usd=5).blocks(1000) == (False, "ok")


def test_finite_nonnegative_soft_limit_does_not_become_hard_limit():
    assert PaygLimits(mode="cost_first", daily_soft_limit_usd=0).blocks(1000) == (False, "ok")
