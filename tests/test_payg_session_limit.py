"""Actual routing affinity cannot bypass explicit PAYG hard limits; no network requests."""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from orchestra.engine import Gateway, GatewayError

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.lifecycle import Lifecycle, day_start
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore
from orchestra.router.breaker import Breaker
from orchestra.router.router import NoProviderAvailable, Router
from orchestra.types import ControlConfig, GatewayRequest, ModelSpec, PaygLimits, ProviderSpec


@pytest.fixture
def build(tmp_path, monkeypatch):
    ledgers = []
    monkeypatch.setenv("GW_SESSION_LIMIT_TEST_KEY", "synthetic-not-a-credential")

    def factory(limits, *, billing="payg"):
        spec = ProviderSpec(id="p", adapter="anthropic", base_url="http://unused.invalid",
                            api_key_env="GW_SESSION_LIMIT_TEST_KEY", cache_domain="synthetic",
                            billing=billing, models={"m": ModelSpec(name="m")})
        cfg = GatewayConfig(providers={"p": spec},
                            aliases={"test": AliasSpec("test", (("p", "m"),))},
                            control=ControlConfig(payg=limits))
        ledger = Ledger(tmp_path / f"ledger-{len(ledgers)}.db")
        ledgers.append(ledger)
        quota = QuotaManager(ledger)
        quota.register(spec)
        breaker = Breaker()
        life = Lifecycle(quota, breaker, cfg.control)
        router = Router(cfg, quota, AffinityStore(), breaker, life)
        return spec, ledger, life, router

    yield factory
    for ledger in ledgers:
        ledger.close()


def _now():
    return day_start(time.time()) + 12 * 3600  # Local midday avoids day boundaries.


@pytest.mark.parametrize("hard,spent", [(0, 0), (1, 1), (1, 2)])
def test_existing_payg_obeys_same_hard_limit_as_new_session(build, hard, spent):
    spec, ledger, life, _ = build(PaygLimits(mode="cost_first", daily_hard_limit_usd=hard))
    now = _now()
    ledger.record(spec.ledger_key, spent, now=now)
    assert life.can_accept_new_session(spec, now)[0] is False
    allowed, why = life.can_continue_existing_session(spec, now)
    assert allowed is False, "Existing sessions cannot bypass the explicitly configured daily hard limit"
    assert "hard limit" in why


@pytest.mark.parametrize("spent", [1, 2])
def test_real_sticky_router_stops_new_requests_at_hard_limit(build, spent):
    spec, ledger, _, router = build(PaygLimits(mode="cost_first", daily_hard_limit_usd=1))
    now = _now()
    request = GatewayRequest(model_alias="test", session_id="existing", protocol="anthropic")
    assert router.select(request, now).provider.id == spec.id
    assert router.select(request, now).stuck_to_session is True
    ledger.record(spec.ledger_key, spent, now=now)
    ledger.reserve(spec.ledger_key, 0.2, now=now)  # Admission must not release in-flight reservations.
    before = ledger.stats()
    with pytest.raises(NoProviderAvailable, match="hard limit"):
        router.select(request, now)
    assert ledger.stats() == before
    assert ledger.usage(spec.ledger_key, day_start(now), now, now) == spent + 0.2


@pytest.mark.parametrize("limits,spent,billing", [
    (PaygLimits(mode="availability_first", daily_hard_limit_usd=1), 10, "payg"),
    (PaygLimits(mode="cost_first"), 10, "payg"),
    (PaygLimits(mode="cost_first", daily_soft_limit_usd=1), 10, "payg"),
    (PaygLimits(mode="cost_first", daily_hard_limit_usd=1), 0.5, "payg"),
    (PaygLimits(mode="cost_first", daily_hard_limit_usd=0), 10, "free"),
])
def test_nonblocking_policies_keep_existing_session(build, limits, spent, billing):
    spec, ledger, life, router = build(limits, billing=billing)
    now = _now()
    request = GatewayRequest(model_alias="test", session_id="existing", protocol="anthropic")
    assert router.select(request, now).provider.id == spec.id
    ledger.record(spec.ledger_key, spent, now=now)
    assert life.can_accept_new_session(spec, now)[0] is True
    assert life.can_continue_existing_session(spec, now)[0] is True
    decision = router.select(request, now)
    assert decision.provider.id == spec.id and decision.stuck_to_session is True


@pytest.mark.parametrize("mode,hard,blocked", [
    ("cost_first", 0.5, True), ("cost_first", 1, True),
    ("availability_first", 1, False), ("cost_first", None, False),
])
def test_thinking_only_retry_rechecks_limit_after_real_settlement(build, tmp_path, mode, hard, blocked):
    _, _, _, router = build(PaygLimits(mode=mode, daily_hard_limit_usd=hard))
    calls = []

    def handler(request):
        calls.append(request)
        thinking = len(calls) == 1
        return httpx.Response(200, json={
            "id": "synthetic", "type": "message", "role": "assistant", "model": "m",
            "content": [{"type": "thinking", "thinking": "synthetic", "signature": ""}]
                       if thinking else [{"type": "text", "text": "hello"}],
            "stop_reason": "max_tokens" if thinking else "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 0 if thinking else 1},
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(router.cfg, tmp_path / "retry.db", client=client, max_attempts=1)
            try:
                body = {"model": "test", "max_tokens": 16,
                        "messages": [{"role": "user", "content": "hi"}]}
                if blocked:
                    with pytest.raises(GatewayError) as error:
                        await gateway.handle("anthropic", body, {})
                    assert error.value.status == 429
                    assert error.value.code == "payg_hard_limit"
                    assert "hard limit" in error.value.message
                else:
                    assert (await gateway.handle("anthropic", body, {})).status == 200
                assert len(calls) == (1 if blocked else 2)
                assert gateway.ledger.stats() == {
                    "charges": 1 if blocked else 2, "open_reservations": 0,
                }
                assert gateway.ledger.usage("p", 0, time.time() + 1) == (1 if blocked else 3)
            finally:
                await gateway.aclose()
                gateway.events.close()
                gateway.ledger.close()

    asyncio.run(run())
