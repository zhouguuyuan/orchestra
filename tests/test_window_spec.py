"""Quota-window numeric integrity; invalid windows cannot enter quota or quantized routing."""

from __future__ import annotations

import math

import pytest
import yaml

from orchestra.config import ConfigError, GatewayConfig
from orchestra.policy import ActivationPolicy
from orchestra.types import ProviderSpec, QuotaSnapshot, WindowSpec


@pytest.mark.parametrize("field", ["limit", "seconds"])
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, 0, -1])
def test_window_requires_finite_positive_values(field, value):
    values = {"name": "5h", "seconds": 18000, "limit": 100}
    values[field] = value
    with pytest.raises(ValueError):
        WindowSpec(**values)


@pytest.mark.parametrize("limit", [math.nan, math.inf, -math.inf])
def test_nonfinite_yaml_window_fails_during_config_load(tmp_path, limit):
    source = tmp_path / "providers.yaml"
    source.write_text(yaml.safe_dump({
        "providers": {"synthetic": {
            "adapter": "anthropic", "base_url": "http://127.0.0.1:1",
            "api_key_env": "WINDOW_TEST_ONLY_KEY", "cache_domain": "synthetic",
            "windows": [{"name": "5h", "seconds": 18000, "limit": limit}],
            "models": {"synthetic-model": {}},
        }},
        "model_aliases": {"synthetic": ["synthetic/synthetic-model"]},
    }), encoding="utf-8")
    with pytest.raises(ConfigError, match="windows"):
        GatewayConfig.load(source)


def test_valid_window_keeps_quantized_capacity():
    window = WindowSpec("5h", 18000, 100)
    spec = ProviderSpec("synthetic", "anthropic", "http://127.0.0.1:1", "TEST", "synthetic",
                        windows=(window,))
    snapshot = QuotaSnapshot("synthetic", "5h", 100, 40, None, "local_ledger", 0.6)
    allocation = ActivationPolicy(default_quantum=0.2).evaluate(spec, [snapshot])
    assert allocation.capacity == pytest.approx(0.6)
    assert allocation.full_blocks == 3
    assert allocation.activatable is True
