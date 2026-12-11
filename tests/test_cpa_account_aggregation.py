"""Quota aggregation regressions. Mock HTTP and in-memory SQLite only."""
from __future__ import annotations

import asyncio
import itertools
from dataclasses import replace

import httpx
import pytest

import orchestra.engine as engine
from orchestra.config import AliasSpec, GatewayConfig
from orchestra.engine import Gateway
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager, UNKNOWN_SOURCE
from orchestra.quota.official import OfficialUsageError, parse_cpa_management_payload
from orchestra.router.router import NoProviderAvailable
from orchestra.types import ControlConfig, GatewayRequest, ModelSpec, ProviderSpec, UsageEndpointSpec, WindowSpec

NOW = 1_792_000_000.0


def observation(primary=None, secondary=None, *, observed=NOW, reset=NOW + 3600):
    signals = {}
    for name, value in (("Primary", primary), ("Secondary", secondary)):
        if value is not None:
            signals[f"X-Codex-{name}-Used-Percent"] = str(value)
            signals[f"X-Codex-{name}-Reset-At"] = str(reset)
    return {"observed_at": observed, "signals": signals}


def account(primary=None, secondary=None, **extra):
    return {"provider": "codex", "quota": observation(primary, secondary), **extra}


def spec():
    return ProviderSpec(
        id="review", adapter="openai_compatible", base_url="http://cpa.test",
        api_key_env="UNUSED", cache_domain="review", billing="plan",
        quota_key="review-account-pool", models={"model": ModelSpec("model")},
        windows=(WindowSpec("5h", 18000, 100, "rolling"),
                 WindowSpec("7d", 604800, 100, "rolling")),
        usage=UsageEndpointSpec(
            format="cpa_management", path="/v0/management/auth-files",
            auth_file="/not-a-real-secret/quota-review.key",
            window_map={"primary": "5h", "secondary": "7d"},
        ),
    )


def parse(files):
    return parse_cpa_management_payload({"files": files}, now=NOW)


def test_cross_window_exhaustion_never_invents_a_healthy_account():
    for files in ([account(100, 0), account(0, 100)],
                  [account(0, 100), account(100, 0)]):
        windows = parse(files)
        assert max(window.percent for window in windows.values()) == 100


def test_selects_one_coherent_account_and_preserves_metadata():
    windows = parse([
        account(10, 80),
        {"provider": "codex",
         "quota": observation(60, 20, observed=NOW - 10, reset=NOW + 7200)},
    ])
    assert [windows[name].percent for name in ("primary", "secondary")] == [60, 20]
    assert all(window.observed_at == NOW - 10 for window in windows.values())
    assert all(window.reset_at == NOW + 7200 for window in windows.values())


@pytest.mark.parametrize("extra", [
    {"disabled": True}, {"status": "disabled"}, {"status": " DISABLED "},
    {"provider": "antigravity"},
])
def test_ineligible_account_cannot_make_exhausted_pool_available(extra):
    windows = parse([account(100, 100), account(0, 0, **extra)])
    assert all(window.percent == 100 for window in windows.values())


@pytest.mark.parametrize("newest_is_model", [False, True])
@pytest.mark.parametrize("latest_usage,old_usage", [(100, 0), (0, 100)])
def test_latest_account_observation_wins_over_historical_models(
    newest_is_model, latest_usage, old_usage,
):
    latest = observation(latest_usage, latest_usage)
    old = observation(old_usage, old_usage, observed=NOW - 600)
    file = {"provider": "codex", "quota": old if newest_is_model else latest,
            "model_quotas": {"old-model": latest if newest_is_model else old}}
    windows = parse([file])
    assert all(window.percent == latest_usage for window in windows.values())
    assert all(window.observed_at == NOW for window in windows.values())


def test_latest_partial_snapshot_does_not_resurrect_old_window():
    windows = parse([{
        "provider": "codex", "quota": observation(10),
        "model_quotas": {"old-model": observation(100, 100, observed=NOW - 600)},
    }])
    assert set(windows) == {"primary"}
    assert windows["primary"].percent == 10


def test_latest_empty_snapshot_does_not_resurrect_old_model():
    with pytest.raises(OfficialUsageError) as caught:
        parse([{"provider": "codex", "quota": observation(),
                "model_quotas": {"old-model": observation(0, 0, observed=NOW - 600)}}])
    assert caught.value.kind == "no_observation"


def test_invalid_numeric_observation_is_not_reported_as_quota():
    with pytest.raises(OfficialUsageError) as caught:
        parse([account(float("nan"), float("inf"))])
    assert caught.value.kind == "no_observation"


def test_all_disabled_and_empty_inventory_are_explicit():
    for files in ([], [account(0, 0, disabled=True)]):
        with pytest.raises(OfficialUsageError) as caught:
            parse(files)
        assert caught.value.kind == "no_accounts"


def test_625_two_account_combinations_match_real_admission():
    provider = spec()
    ledger = Ledger(":memory:")
    quota = QuotaManager(ledger, admit_max_percent=95)
    quota.register(provider)
    try:
        for ap, aw, bp, bw in itertools.product((0, 10, 94, 95, 100), repeat=4):
            windows = parse([account(ap, aw), account(bp, bw)])
            quota.clear_official(provider.ledger_key)
            for name, window in windows.items():
                quota.note_official(
                    provider.ledger_key, provider.usage.mapped(name),
                    limit=100, used=window.percent, percent=window.percent,
                    reset_at=window.reset_at, fetched_at=window.observed_at,
                )
            allowed, _ = quota.can_reserve(provider, 1, now=NOW)
            assert allowed == (max(ap, aw) < 95 or max(bp, bw) < 95)
    finally:
        ledger.close()


class FakeSecretPath:
    def __init__(self, path):
        assert path == "/not-a-real-secret/quota-review.key"

    def expanduser(self):
        return self

    def read_text(self, **kwargs):
        return "fake-management-key"


def make_gateway(monkeypatch, replies, *, admit_max_percent=100.0):
    provider = spec()
    queue = list(replies)

    def handler(request):
        assert request.method == "GET"
        assert request.url.path == "/v0/management/auth-files"
        assert request.headers["authorization"] == "Bearer fake-management-key"
        response = queue.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, int):
            return httpx.Response(response, json={"error": "synthetic test failure"})
        return httpx.Response(200, json=response)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = GatewayConfig(providers={provider.id: provider}, settings={"trust_env": False},
                        control=ControlConfig(admit_max_percent=admit_max_percent),
                        aliases={"smart": AliasSpec("smart", ((provider.id, "model"),))})
    gateway = Gateway(cfg, ":memory:", client=client)
    # Stub only the engine's management-key reader. No real secret is read.
    monkeypatch.setattr(engine, "Path", FakeSecretPath)
    return gateway, client, provider, queue


def test_refresh_replaces_whole_snapshot_and_clears_missing_window(monkeypatch):
    async def run():
        gateway, client, provider, queue = make_gateway(monkeypatch, [
            {"files": [account(10, 100)]}, {"files": [account(20)]},
        ])
        try:
            await gateway.refresh_official_quota(now=NOW)
            assert not gateway.quota.can_reserve(provider, 1, NOW)[0]
            await gateway.refresh_official_quota(now=NOW + 1)
            snapshots = {s.window: s for s in gateway.quota.snapshots(provider, NOW + 1)}
            assert snapshots["5h"].official_percent == 20
            assert snapshots["7d"].official_percent is None
            assert snapshots["7d"].source == UNKNOWN_SOURCE
            assert not gateway.quota.can_reserve(provider, 1, NOW + 1)[0]
            with pytest.raises(NoProviderAvailable):
                gateway.router.select(GatewayRequest("smart", "partial"), now=NOW + 1)
            assert not queue
        finally:
            await gateway.aclose()
            await client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("missing,kind", [
    ({"files": []}, "no_accounts"),
    ({"files": [account(0, 0, disabled=True)]}, "no_accounts"),
    ({"files": [account()]}, "no_observation"),
])
def test_refresh_clears_old_readings_when_inventory_has_no_current_quota(
    monkeypatch, missing, kind,
):
    async def run():
        gateway, client, provider, queue = make_gateway(monkeypatch, [
            {"files": [account(10, 100)]}, missing, {"files": [account(20, 30)]},
        ])
        try:
            await gateway.refresh_official_quota(now=NOW)
            status = await gateway.refresh_official_quota(now=NOW + 1)
            assert status[provider.ledger_key].startswith(kind + ":")
            snapshots = gateway.quota.snapshots(provider, NOW + 1)
            assert all(s.source == UNKNOWN_SOURCE for s in snapshots)
            assert all(s.official_percent is None and s.reset_at is None for s in snapshots)
            # Explicit unavailable state blocks admission without inventing quota.
            state = gateway.lifecycle.state(provider, NOW + 1)
            assert state.status == "unavailable"
            assert state.headroom == 0.0
            assert not state.accepts_new_session and not state.continuable
            pool = gateway.lifecycle.pool([provider], NOW + 1)
            assert pool.usable_plans == 0 and pool.continuable_plans == 0
            assert pool.by_status == {"unavailable": 1}
            assert not gateway.quota.can_reserve(provider, 1, NOW + 1)[0]
            with pytest.raises(NoProviderAvailable):
                gateway.router.select(GatewayRequest("smart", "disabled"), now=NOW + 1)
            await gateway.refresh_official_quota(now=NOW + 2)
            assert [s.official_percent for s in gateway.quota.snapshots(provider, NOW + 2)] == [20, 30]
            assert gateway.quota.can_reserve(provider, 1, NOW + 2)[0]
            assert gateway.router.select(GatewayRequest("smart", "recovered"), now=NOW + 2).provider.id == provider.id
            assert not queue
        finally:
            await gateway.aclose()
            await client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("failure", [
    503, {"files": "malformed"}, httpx.ConnectError("synthetic network error"),
])
def test_transient_refresh_failure_preserves_last_real_observation(monkeypatch, failure):
    async def run():
        gateway, client, provider, queue = make_gateway(monkeypatch, [
            {"files": [account(30, 40)]}, failure,
        ])
        try:
            await gateway.refresh_official_quota(now=NOW)
            before = gateway.quota.snapshots(provider, NOW)
            status = await gateway.refresh_official_quota(now=NOW + 1)
            after = gateway.quota.snapshots(provider, NOW)
            assert before == after
            assert not status[provider.ledger_key].startswith("ok(")
            assert not queue
        finally:
            await gateway.aclose()
            await client.aclose()
    asyncio.run(run())


def test_clear_official_does_not_remove_other_account_pool():
    ledger = Ledger(":memory:")
    quota = QuotaManager(ledger)
    a = spec()
    b = replace(a, id="other", quota_key="other-pool", cache_domain="other")
    try:
        for provider in (a, b):
            quota.register(provider)
            quota.note_official(provider.ledger_key, "5h", 100, 20, NOW + 100,
                                percent=20, fetched_at=NOW)
        quota.clear_official(a.ledger_key)
        assert quota.snapshots(a, NOW)[0].source == UNKNOWN_SOURCE
        assert quota.snapshots(b, NOW)[0].official_percent == 20
    finally:
        ledger.close()


def test_failed_refresh_cannot_clear_explicit_unavailable_gate(monkeypatch):
    async def run():
        gateway, client, provider, queue = make_gateway(monkeypatch, [
            {"files": [account(0, 0, disabled=True)]}, 503,
        ])
        try:
            await gateway.refresh_official_quota(now=NOW)
            await gateway.refresh_official_quota(now=NOW + 1)
            assert not gateway.quota.can_reserve(provider, 1, NOW + 1)[0]
            with pytest.raises(NoProviderAvailable):
                gateway.router.select(GatewayRequest("smart", "still-disabled"), now=NOW + 1)
            assert not queue
        finally:
            await gateway.aclose()
            await client.aclose()
    asyncio.run(run())


def test_partial_observation_cannot_hide_a_healthy_complete_account():
    windows = parse([account(0), account(30, 40)])
    assert [windows[name].percent for name in ("primary", "secondary")] == [30, 40]


def test_cold_pool_without_observations_is_not_treated_as_healthy(monkeypatch):
    async def run():
        gateway, client, provider, queue = make_gateway(monkeypatch, [{"files": [account()]}])
        try:
            await gateway.refresh_official_quota(now=NOW)
            assert not gateway.quota.can_reserve(provider, 1, NOW)[0]
            with pytest.raises(NoProviderAvailable):
                gateway.router.select(GatewayRequest("smart", "cold-pool"), now=NOW)
            assert not queue
        finally:
            await gateway.aclose()
            await client.aclose()
    asyncio.run(run())


def test_missing_observations_do_not_unlock_ordinary_payg(monkeypatch):
    async def run():
        gateway, client, provider, queue = make_gateway(monkeypatch, [{"files": [account()]}])
        payg = replace(provider, id="payg", billing="payg", usage=None, windows=(),
                       quota_key="payg", cache_domain="payg")
        gateway.cfg.providers[payg.id] = payg
        gateway.cfg.aliases["smart"] = AliasSpec("smart", ((provider.id, "model"), (payg.id, "model")))
        gateway.quota.register(payg)
        try:
            await gateway.refresh_official_quota(now=NOW)
            with pytest.raises(NoProviderAvailable) as caught:
                gateway.router.select(GatewayRequest("smart", "no-paid-leak"), now=NOW)
            assert "PAYG" in str(caught.value)
            assert not queue
        finally:
            await gateway.aclose()
            await client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("unknown", [
    {"provider": "codex", "quota": None},
    account(),
    account(0),
    {"provider": "codex", "quota": {"signals": {"X-Codex-Primary-Used-Percent": "0"}}},
])
@pytest.mark.parametrize("unknown_first", [False, True])
def test_exhausted_known_account_cannot_assign_exhaustion_to_unknown(
    unknown, unknown_first,
):
    files = [account(100, 100), unknown]
    if unknown_first:
        files.reverse()
    with pytest.raises(OfficialUsageError) as caught:
        parse(files)
    assert caught.value.kind == "no_observation"


def test_healthy_known_account_remains_available_beside_unknown_account():
    windows = parse([account(30, 40), {"provider": "codex", "quota": None}])
    assert [windows[name].percent for name in ("primary", "secondary")] == [30, 40]


def test_unknown_pool_inference_uses_the_actual_admission_threshold():
    payload = {"files": [account(97, 97), {"provider": "codex", "quota": None}]}
    with pytest.raises(OfficialUsageError) as caught:
        parse_cpa_management_payload(payload, now=NOW, admit_max_percent=95)
    assert caught.value.kind == "no_observation"
    windows = parse_cpa_management_payload(payload, now=NOW, admit_max_percent=100)
    assert all(window.percent == 97 for window in windows.values())


@pytest.mark.parametrize("known_usage,threshold", [(100, 100), (97, 95)])
def test_new_unknown_account_clears_old_exhaustion_and_cannot_unlock_payg(
    monkeypatch, known_usage, threshold,
):
    async def run():
        gateway, client, provider, queue = make_gateway(monkeypatch, [
            {"files": [account(known_usage, known_usage)]},
            {"files": [account(known_usage, known_usage),
                       {"provider": "codex", "quota": None}]},
        ], admit_max_percent=threshold)
        payg = replace(provider, id="payg", billing="payg", usage=None, windows=(),
                       quota_key="payg", cache_domain="payg")
        gateway.cfg.providers[payg.id] = payg
        gateway.cfg.aliases["smart"] = AliasSpec("smart", ((provider.id, "model"), (payg.id, "model")))
        gateway.quota.register(payg)
        try:
            await gateway.refresh_official_quota(now=NOW)
            assert all(s.official_percent == known_usage
                       for s in gateway.quota.snapshots(provider, NOW))
            status = await gateway.refresh_official_quota(now=NOW + 1)
            assert status[provider.ledger_key].startswith("no_observation:")
            assert all(s.official_percent is None
                       for s in gateway.quota.snapshots(provider, NOW + 1))
            state = gateway.lifecycle.state(provider, NOW + 1)
            assert state.status == "unavailable"
            assert state.status != "exhausted"
            with pytest.raises(NoProviderAvailable) as caught:
                gateway.router.select(GatewayRequest("smart", "new-unknown"), now=NOW + 1)
            assert "PAYG" in str(caught.value)
            assert not queue
        finally:
            await gateway.aclose()
            await client.aclose()
    asyncio.run(run())
