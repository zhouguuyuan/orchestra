"""Unknown recent-request usage must not appear as a measured zero cache hit in the statistics API."""
from __future__ import annotations

import asyncio

import pytest

from orchestra.config import GatewayConfig
from orchestra.engine import Gateway
from orchestra.types import GatewayRequest, ProviderSpec, Usage


@pytest.fixture
def gateway(tmp_path):
    gateway = Gateway(GatewayConfig(), tmp_path / "stats.db")
    try:
        yield gateway
    finally:
        asyncio.run(gateway.aclose())
        gateway.events.close()
        gateway.ledger.close()


def _record(gateway, name, usage):
    spec = ProviderSpec(id="p", adapter="anthropic", base_url="http://unused.invalid",
                        api_key_env="UNUSED", cache_domain="synthetic")
    request = GatewayRequest(model_alias="synthetic", session_id=name,
                             protocol="anthropic", request_id=name)
    gateway._log(request, spec, "m", 200, "ok", 0.01, usage, 1, "synthetic")


def test_unknown_usage_is_not_a_measured_zero_cache_ratio(gateway):
    _record(gateway, "unknown", None)
    stats = gateway.stats()
    provider = stats["by_provider"]["p"]
    assert provider["cache_hit_ratio"] is None
    assert provider["usage_known_requests"] == 0
    assert provider["usage_unknown_requests"] == 1
    assert provider["usage_complete"] is False
    assert stats["recent"][0]["usage_known"] is False
    assert gateway.ledger.request_records()[0]["payload"]["usage_known"] is False
    assert gateway.records[-1].usage == {
        "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
    }, "Preserve legacy in-memory counters; disambiguate only through the new marker"


def test_actual_zero_usage_is_known_but_ratio_without_input_is_undefined(gateway):
    _record(gateway, "measured-zero", Usage())
    stats = gateway.stats()
    provider = stats["by_provider"]["p"]
    assert provider["usage_known_requests"] == 1
    assert provider["usage_unknown_requests"] == 0
    assert provider["usage_complete"] is True
    assert provider["cache_hit_ratio"] is None
    assert stats["recent"][0]["usage_known"] is True
    assert gateway.ledger.request_records()[0]["payload"]["usage_known"] is True


def test_mixed_requests_keep_known_subtotal_and_name_incomplete_coverage(gateway):
    _record(gateway, "known", Usage(input_tokens=60, output_tokens=5, cache_read_tokens=40))
    _record(gateway, "unknown", None)
    stats = gateway.stats()
    provider = stats["by_provider"]["p"]
    assert provider["requests"] == 2
    assert provider["usage_known_requests"] == provider["usage_unknown_requests"] == 1
    assert provider["usage_complete"] is False
    assert provider["input_tokens"] == 60 and provider["output_tokens"] == 5
    assert provider["cache_read_tokens"] == 40
    assert provider["cache_hit_ratio"] == 0.4
    assert [row["usage_known"] for row in stats["recent"]] == [True, False]


def test_measured_zero_cache_hits_remain_numeric_zero(gateway):
    _record(gateway, "known-no-hit", Usage(input_tokens=100, output_tokens=2))
    provider = gateway.stats()["by_provider"]["p"]
    assert provider["cache_hit_ratio"] == 0
    assert provider["usage_complete"] is True
    assert provider["usage_known_requests"] == 1 and provider["usage_unknown_requests"] == 0


def test_cache_creation_counts_as_uncached_input(gateway):
    _record(gateway, "first", Usage(cache_write_tokens=60))
    assert gateway.stats()["by_provider"]["p"]["cache_hit_ratio"] == 0
    _record(gateway, "second", Usage(cache_read_tokens=40))
    provider = gateway.stats()["by_provider"]["p"]
    assert provider["cache_write_tokens"] == 60
    assert provider["cache_hit_ratio"] == 0.4
