"""Configuration types must not accidentally authorize paid fallback; reject errors during loading."""
import pytest
import yaml

from orchestra.config import ConfigError, GatewayConfig, _parse_provider


def provider():
    return {"adapter": "anthropic", "base_url": "http://upstream.invalid", "api_key_env": "SYNTHETIC",
            "cache_domain": "test", "models": {"m": {}}}


@pytest.mark.parametrize("bad", ["false", "true", 0, 1, [], {}])
def test_last_resort_requires_actual_boolean(bad):
    with pytest.raises(ConfigError, match="last_resort"):
        _parse_provider("p", {**provider(), "last_resort": bad})


@pytest.mark.parametrize("bad", ["plna", "PAYG", True, {}, 1])
def test_unknown_billing_cannot_become_implicit_payg(bad):
    with pytest.raises(ConfigError, match="billing"):
        _parse_provider("p", {**provider(), "billing": bad})


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), -1, 0, True, "invalid"])
def test_timeout_must_be_finite_positive_number(bad):
    with pytest.raises(ConfigError, match="timeout_s"):
        _parse_provider("p", {**provider(), "timeout_s": bad})


@pytest.mark.parametrize("field", ["settings", "providers", "model_aliases"])
@pytest.mark.parametrize("bad", [["invalid"], "invalid", True, []])
def test_top_level_sections_require_mapping(tmp_path, field, bad):
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump({"settings": {"env_file": ""}, "providers": {"p": provider()},
                                    "model_aliases": {"test": ["p/m"]}, field: bad}))
    with pytest.raises(ConfigError, match=field):
        GatewayConfig.load(path)


@pytest.mark.parametrize("billing", ["plan", "payg", "free"])
@pytest.mark.parametrize("last_resort", [False, True])
def test_valid_policy_is_unchanged(billing, last_resort):
    spec = _parse_provider("p", {**provider(), "billing": billing, "last_resort": last_resort, "timeout_s": 42.5})
    assert spec.billing == billing and spec.last_resort is last_resort and spec.timeout_s == 42.5
