"""Nonfinite official readings must not become full-quota accounts; synthetic parsing only."""
from __future__ import annotations

import asyncio

import httpx
import pytest
import yaml

from orchestra.config import ConfigError, GatewayConfig
from orchestra.engine import Gateway
from orchestra.quota.official import OfficialUsageError, parse_antigravity_limits, parse_usage_payload
from orchestra.types import ModelSpec, ProviderSpec, UsageEndpointSpec, WindowSpec, parse_moment


_NUMERIC_BAD = [pytest.param(float("nan"), id="nan"), pytest.param(float("inf"), id="inf"),
                pytest.param(float("-inf"), id="minus-inf"), pytest.param(10 ** 400, id="overflow")]
_BAD = [*_NUMERIC_BAD, "NaN", "Infinity", "-Infinity", "1e999"]


def _account(fraction):
    return {"status": "ok", "limits": {"synthetic-model": {"remainingFraction": fraction}}}


@pytest.mark.parametrize("bad", _BAD)
def test_invalid_percent_is_not_an_official_window(bad):
    with pytest.raises(OfficialUsageError) as error:
        parse_usage_payload({"usage": {"weekly": {"percent": bad}}})
    assert error.value.kind == "shape"


@pytest.mark.parametrize("bad", _BAD)
def test_invalid_remaining_fraction_is_unknown_not_full_or_exhausted(bad):
    with pytest.raises(OfficialUsageError) as error:
        parse_antigravity_limits({"accounts": [_account(bad)]}, model="synthetic-model")
    assert error.value.kind == "shape"


@pytest.mark.parametrize("bad", _BAD)
def test_bad_account_cannot_outvote_a_real_low_balance_account(bad):
    result = parse_antigravity_limits({"accounts": [_account(bad), _account(0.2)]},
                                     model="synthetic-model")["quota"]
    assert result.percent == pytest.approx(80)
    assert result.headroom == pytest.approx(0.2)


@pytest.mark.parametrize("bad", _NUMERIC_BAD)
def test_shared_expiration_parser_rejects_nonfinite_epoch(bad):
    with pytest.raises(ValueError, match="finite"):
        parse_moment(bad)


@pytest.mark.parametrize("bad", _NUMERIC_BAD)
def test_invalid_reset_is_absent_not_a_fake_reset_anchor(bad):
    result = parse_usage_payload({"weekly": {"percent": 20, "resetsAt": bad}})["weekly"]
    assert result.percent == 20
    assert result.reset_at is None


@pytest.mark.parametrize("bad", _NUMERIC_BAD)
def test_provider_nonfinite_expiration_is_a_config_error(tmp_path, bad):
    path = tmp_path / "synthetic.yaml"
    raw = {"providers": {"p": {"adapter": "anthropic", "base_url": "http://unused.invalid",
                              "api_key_env": "SYNTHETIC_UNUSED", "cache_domain": "synthetic",
                              "models": {"m": {}}, "expires_at": bad}},
           "model_aliases": {"test": ["p/m"]}}
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ConfigError, match="expires_at"):
        GatewayConfig.load(path)


@pytest.mark.parametrize("raw,expected", [(None, None), (0, 0), (-1, -1),
                                          (1793491200, 1793491200),
                                          ("2026-11-01T00:00:00Z", 1793491200)])
def test_valid_time_and_unset_semantics_remain(raw, expected):
    assert parse_moment(raw) == expected


def test_finite_percent_aliases_zero_and_fraction_fallback_remain():
    result = parse_usage_payload({"weekly": {"utilization": "12.5%"},
                                  "rolling": {"percent": 0, "resetsAt": 9999999999}})
    assert result["weekly"].percent == 12.5
    assert result["rolling"].percent == 0 and result["rolling"].reset_at is None
    account = _account("NaN")
    account["limits"]["synthetic-model"]["remaining"] = "20%"
    assert parse_antigravity_limits({"accounts": [account]}, model="synthetic-model")["quota"].percent == 80


def test_invalid_refresh_cannot_overwrite_or_freshen_the_last_real_observation(tmp_path, monkeypatch):
    monkeypatch.setenv("GW_OFFICIAL_NUMERIC_TEST_KEY", "synthetic-key")
    spec = ProviderSpec(id="p", adapter="anthropic", base_url="http://unused.invalid",
                        api_key_env="GW_OFFICIAL_NUMERIC_TEST_KEY", cache_domain="synthetic",
                        models={"m": ModelSpec(name="m")}, windows=(WindowSpec("week", 604800, 100),),
                        usage=UsageEndpointSpec(window_map={"weekly": "week"}))
    cfg = GatewayConfig(providers={"p": spec})
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == "GET" and request.url.path == "/v1/usage"
        percent = 20 if len(calls) == 1 else "NaN"
        return httpx.Response(200, json={"usage": {"weekly": {"percent": percent, "resetsAt": 5000}}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(cfg, tmp_path / "refresh.db", client=client)
            try:
                assert (await gateway.refresh_official_quota(now=1000))["p"].startswith("ok")
                before = gateway.quota.snapshots(spec, now=1000)[0]
                assert before.source == "official_api" and before.official_percent == 20
                status = await gateway.refresh_official_quota(now=1010)
                assert status["p"].startswith("shape:")
                after = gateway.quota.snapshots(spec, now=1010)[0]
                assert after.official_percent == before.official_percent
                assert after.fetched_at == before.fetched_at == 1000
                assert gateway.ledger.stats() == {"charges": 0, "open_reservations": 0}
                assert len(calls) == 2
            finally:
                await gateway.aclose()
                gateway.events.close()
                gateway.ledger.close()

    asyncio.run(run())
