"""Real Router/SQLite free-candidate and paid-safety-net combination, without upstream requests."""
from dataclasses import replace

import pytest

from orchestra.router.router import NoProviderAvailable
from orchestra.types import UsageEndpointSpec, WindowSpec
from test_router import build, provider, req


@pytest.mark.parametrize("free_state", ["missing-capability", "disabled", "cooldown"])
def test_unusable_free_candidate_cannot_unlock_paid_during_plan_shed(tmp_path, free_state):
    plan = replace(provider("plan", windows=[WindowSpec("quota", 1800, 100.0, "rolling")]),
                   usage=UsageEndpointSpec(path="/account-limits", format="antigravity_limits",
                                           auth="webui-password", auth_env="SYNTHETIC_UNUSED",
                                           live_readout=True, window_map={"quota": "quota"}))
    free = provider("free", billing="free", caps=frozenset() if free_state == "missing-capability" else frozenset({"vision"}))
    paid = replace(provider("paid", billing="payg"), last_resort=True)
    _, router, ledger, quota, _, breaker = build(tmp_path, [plan, free, paid],
                                                [(p.id, "m") for p in (plan, free, paid)])
    try:
        now = 1_000_000.0
        quota.note_official(plan.ledger_key, "quota", limit=100.0, used=0.0,
                            reset_at=now + 7200, percent=0.0, fetched_at=now)
        if free_state == "disabled":
            ledger.set_provider_disabled(free.id, True)
        elif free_state == "cooldown":
            breaker.open_for(free.id, 60, now)
        router.on_error(plan, "quota_exhausted", 7200, now=now)
        assert breaker.transiently_open(plan.id, now)
        with pytest.raises(NoProviderAvailable):
            router.select(req(caps=frozenset({"vision"})), now=now)
        # Recover original plan after transient shedding; do not introduce lasting bans or reorder normal candidates.
        assert router.select(req(caps=frozenset({"vision"})), now=now + 1.5).provider.id == plan.id
    finally:
        ledger.close()


def test_explicit_paid_last_resort_remains_eligible_when_plan_is_truly_exhausted(tmp_path):
    plan = replace(provider("plan", windows=[WindowSpec("quota", 1800, 100.0, "rolling")]),
                   usage=UsageEndpointSpec(path="/account-limits", format="antigravity_limits",
                                           auth="webui-password", auth_env="SYNTHETIC_UNUSED",
                                           live_readout=True, window_map={"quota": "quota"}))
    free = provider("free", billing="free")
    paid = replace(provider("paid", billing="payg"), last_resort=True)
    _, router, ledger, quota, _, _ = build(tmp_path, [plan, free, paid],
                                          [(p.id, "m") for p in (plan, free, paid)])
    try:
        now = 1_000_000.0
        quota.note_official(plan.ledger_key, "quota", limit=100.0, used=100.0,
                            reset_at=now + 7200, percent=100.0, fetched_at=now)
        ledger.set_provider_disabled(free.id, True)
        router.on_error(plan, "quota_exhausted", 7200, now=now)
        result = router.select(req(), now=now)
        assert result.provider.id == paid.id and result.reason == "last-resort"
    finally:
        ledger.close()


def test_healthy_free_candidate_remains_available_during_plan_shed(tmp_path):
    plan = provider("plan", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    free = provider("free", billing="free")
    paid = replace(provider("paid", billing="payg"), last_resort=True)
    _, router, ledger, _, _, breaker = build(tmp_path, [plan, free, paid],
                                             [(p.id, "m") for p in (plan, free, paid)])
    try:
        now = 1_000_000.0
        breaker.open_for_transient(plan.id, 1, now)
        result = router.select(req(), now=now)
        assert result.provider.id == free.id and result.reason == "free-fallback"
    finally:
        ledger.close()
