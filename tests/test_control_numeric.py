"""Reject nonfinite control-plane numbers before starting wait/alert threads."""
from __future__ import annotations

import math

import pytest
import yaml

from orchestra.config import ConfigError, GatewayConfig
from orchestra.types import ControlConfig


_FIELDS = (
    "drain_headroom", "recover_headroom", "expiring_soon_s", "tick_s",
    "forecast_horizon_s", "admit_max_percent", "official_stale_s",
    "official_refresh_s", "recovery_check_interval_s",
)
_BAD = [math.nan, math.inf, -math.inf, pytest.param(10 ** 400, id="overflow"), "not-a-number"]


def _load(tmp_path, control):
    source = tmp_path / "providers.yaml"
    source.write_text(yaml.safe_dump({
        "control": control,
        "providers": {"synthetic": {
            "adapter": "anthropic", "base_url": "http://127.0.0.1:1",
            "api_key_env": "CONTROL_TEST_ONLY_KEY", "cache_domain": "synthetic",
            "billing": "payg", "models": {"synthetic-model": {}},
        }},
        "model_aliases": {"synthetic": ["synthetic/synthetic-model"]},
    }), encoding="utf-8")
    return GatewayConfig.load(source).control


@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize("bad", _BAD)
def test_control_numeric_errors_have_config_field_context(tmp_path, field, bad):
    with pytest.raises(ConfigError, match=rf"control.*{field}"):
        _load(tmp_path, {field: bad})


@pytest.mark.parametrize("bad", _BAD)
def test_expiry_tiers_cannot_contain_nonfinite_or_unparseable_values(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"control.*expiry_warn_s"):
        _load(tmp_path, {"expiry_warn_s": [3600, bad]})


@pytest.mark.parametrize("tick", [0, -1])
def test_tick_must_not_disable_wait_or_spin(tmp_path, tick):
    with pytest.raises(ConfigError, match=r"control.*tick_s"):
        _load(tmp_path, {"tick_s": tick})


def test_defaults_null_and_zero_recovery_contracts_remain(tmp_path):
    defaults = ControlConfig()
    loaded = _load(tmp_path, {field: None for field in _FIELDS})
    for field in _FIELDS:
        assert getattr(loaded, field) == getattr(defaults, field)
    zero = _load(tmp_path, {"recovery_min_dwell_s": 0, "recovery_check_interval_s": 0})
    assert zero.recovery_min_dwell_s == 0 and zero.recovery_check_interval_s == 0


def test_finite_fractional_tick_and_sorted_tiers_remain(tmp_path):
    control = _load(tmp_path, {"tick_s": "0.25", "expiry_warn_s": [7200, "30", 3600]})
    assert control.tick_s == 0.25
    assert control.expiry_warn_s == (30.0, 3600.0, 7200.0)
