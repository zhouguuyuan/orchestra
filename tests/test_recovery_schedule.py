"""Ordered role-pool dwell and periodic recovery:

verify two-hour boundary, five-minute check interval, zero interval, intermediate recovery, dwell reset,
immediate failure exit, session isolation, clock rollback, admission gates and observable fields.
"""
from dataclasses import replace
import socket
import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore, scope_key
from orchestra.router.breaker import Breaker
from orchestra.router.router import Router
from test_model_pools import provider, request

ALIAS = "agentos-superior"
START = 1_000_000.0


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    """Ensure no real network socket calls occur during recovery schedule tests."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def blocked_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError("Real network access forbidden in recovery schedule tests")
        return original_connect(sock, address)

    def blocked_connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError("Real network access forbidden in recovery schedule tests")
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", blocked_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked_connect_ex)


def build_schedule_router(
    tmp_path,
    providers,
    aliases,
    recovery_min_dwell_s: float = 7200.0,
    recovery_check_interval_s: float = 300.0,
):
    cfg = GatewayConfig(
        providers={p.id: p for p in providers},
        aliases={
            name: AliasSpec(name, tuple(members))
            for name, members in aliases.items()
        },
        control=replace(
            GatewayConfig().control,
            recovery_min_dwell_s=recovery_min_dwell_s,
            recovery_check_interval_s=recovery_check_interval_s,
        ),
    )
    ledger = Ledger(tmp_path / "router.db")
    quota = QuotaManager(ledger)
    for p in providers:
        quota.register(p)
    affinity = AffinityStore()
    breaker = Breaker(failure_threshold=3, cooldown_s=60.0)
    return cfg, Router(cfg, quota, affinity, breaker), ledger


def test_dwell_7199_7200_boundary(tmp_path):
    """At 7199s dwell is not satisfied; at 7200s dwell is satisfied and recovers."""
    p_first, p_second = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p_first, p_second],
        {ALIAS: [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=7200.0,
        recovery_check_interval_s=300.0,
    )
    # First disabled at start -> degrades and binds second at START
    ledger.set_provider_disabled("first", True)
    assert router.select(request(ALIAS), now=START).provider.id == "second"

    # Preferred first recovers early during dwell
    ledger.set_provider_disabled("first", False)

    # At START + 7199.0s (1 second before 2 hours): stays on second
    res_7199 = router.select(request(ALIAS), now=START + 7199.0)
    assert res_7199.provider.id == "second"
    assert res_7199.stuck_to_session
    assert "recovery-dwell remaining=1.0s" in res_7199.reason

    binding = router.affinity.get(scope_key("s1", ALIAS), now=START + 7199.0)
    assert binding.last_recovery_check_at is None

    # At START + 7200.0s (exact 2 hours): dwell satisfied, recovers to first
    res_7200 = router.select(request(ALIAS), now=START + 7200.0)
    assert res_7200.provider.id == "first"
    assert not res_7200.stuck_to_session
    assert "rebind-from:second" in res_7200.reason


def test_recovery_check_failure_7499_skipped_7500_recovered(tmp_path, monkeypatch):
    """Check at 7200s fails; 7499s is throttled (interval 300s); 7500s checks and recovers."""
    p_first, p_second = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p_first, p_second],
        {ALIAS: [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=7200.0,
        recovery_check_interval_s=300.0,
    )
    ledger.set_provider_disabled("first", True)
    assert router.select(request(ALIAS), now=START).provider.id == "second"

    calls = []
    original_preferred = router._preferred_ordered_plan

    def counted_preferred(*args, **kwargs):
        calls.append(args[3])  # track timestamp
        return original_preferred(*args, **kwargs)

    monkeypatch.setattr(router, "_preferred_ordered_plan", counted_preferred)

    # At 7200s, first is still disabled. Recovery check executes and fails.
    res_7200 = router.select(request(ALIAS), now=START + 7200.0)
    assert calls == [START + 7200.0]
    assert res_7200.provider.id == "second"
    assert res_7200.stuck_to_session

    binding = router.affinity.get(scope_key("s1", ALIAS), now=START + 7200.0)
    assert binding.last_recovery_check_at == START + 7200.0

    # First becomes healthy shortly after the 7200s check
    ledger.set_provider_disabled("first", False)

    # Continuous sticky requests do not reset bound_at or last_recovery_check_at
    router.select(request(ALIAS), now=START + 7210.0)
    binding = router.affinity.get(scope_key("s1", ALIAS), now=START + 7210.0)
    assert binding.bound_at == START
    assert binding.last_recovery_check_at == START + 7200.0

    # At START + 7499.0s (299s since last check, interval is 300s): throttled / skipped!
    res_7499 = router.select(request(ALIAS), now=START + 7499.0)
    assert len(calls) == 1  # No new call to _preferred_ordered_plan
    assert res_7499.provider.id == "second"
    assert res_7499.stuck_to_session
    assert "recovery-interval remaining=1.0s" in res_7499.reason

    # At START + 7500.0s (300s since last check): interval satisfied, check executes and recovers
    res_7500 = router.select(request(ALIAS), now=START + 7500.0)
    assert len(calls) == 2
    assert calls[1] == START + 7500.0
    assert res_7500.provider.id == "first"
    assert not res_7500.stuck_to_session
    assert "rebind-from:second" in res_7500.reason


def test_zero_interval_checks_every_request_after_dwell(tmp_path, monkeypatch):
    """When recovery_check_interval_s is 0, checks are allowed on every request once dwell is met."""
    p_first, p_second = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p_first, p_second],
        {ALIAS: [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=7200.0,
        recovery_check_interval_s=0.0,
    )
    ledger.set_provider_disabled("first", True)
    assert router.select(request(ALIAS), now=START).provider.id == "second"

    calls = []
    original_preferred = router._preferred_ordered_plan

    def counted_preferred(*args, **kwargs):
        calls.append(args[3])
        return original_preferred(*args, **kwargs)

    monkeypatch.setattr(router, "_preferred_ordered_plan", counted_preferred)

    # At 7200s, check fails
    assert router.select(request(ALIAS), now=START + 7200.0).provider.id == "second"
    assert len(calls) == 1

    # First re-enabled at 7201s
    ledger.set_provider_disabled("first", False)

    # Next request at 7201s checks immediately because interval is 0
    res_7201 = router.select(request(ALIAS), now=START + 7201.0)
    assert len(calls) == 2
    assert res_7201.provider.id == "first"


def test_checks_all_earlier_levels_including_intermediate(tmp_path):
    """Recovery checks all earlier levels: recovers from 3rd to 2nd, then 2nd dwells, then to 1st."""
    p1, p2, p3 = provider("first"), provider("second"), provider("third")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p1, p2, p3],
        {ALIAS: [("first", "m"), ("second", "m"), ("third", "m")]},
        recovery_min_dwell_s=7200.0,
        recovery_check_interval_s=300.0,
    )
    # Both first and second disabled -> binds third
    ledger.set_provider_disabled("first", True)
    ledger.set_provider_disabled("second", True)
    assert router.select(request(ALIAS), now=START).provider.id == "third"

    # At START + 7200s: first is still down, but intermediate level second is restored
    ledger.set_provider_disabled("second", False)
    res_rec_second = router.select(request(ALIAS), now=START + 7200.0)
    assert res_rec_second.provider.id == "second"
    assert "rebind-from:third" in res_rec_second.reason

    # Second is now bound at START + 7200.0s. It is still degraded relative to first.
    b_second = router.affinity.get(scope_key("s1", ALIAS), now=START + 7200.0)
    assert b_second.degraded
    assert b_second.bound_at == START + 7200.0
    assert b_second.last_recovery_check_at is None

    # First is restored shortly after
    ledger.set_provider_disabled("first", False)

    # Second must now dwell for its own 7200s before recovering to first
    res_dwell_second = router.select(request(ALIAS), now=START + 7200.0 + 7199.0)
    assert res_dwell_second.provider.id == "second"
    assert res_dwell_second.stuck_to_session
    assert "recovery-dwell remaining=1.0s" in res_dwell_second.reason

    # After second dwells 7200s (at START + 14400.0s), it recovers to first
    res_rec_first = router.select(request(ALIAS), now=START + 7200.0 + 7200.0)
    assert res_rec_first.provider.id == "first"
    assert "rebind-from:second" in res_rec_first.reason

    b_first = router.affinity.get(scope_key("s1", ALIAS), now=START + 14400.0)
    assert not b_first.degraded
    assert b_first.degraded_since is None
    assert b_first.last_recovery_check_at is None


def test_provider_model_switch_resets_current_dwell(tmp_path):
    """Switching to another provider/model in the chain resets current dwell clock (bound_at)."""
    p1, p2, p3 = provider("first"), provider("second"), provider("third")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p1, p2, p3],
        {ALIAS: [("first", "m"), ("second", "m"), ("third", "m")]},
        recovery_min_dwell_s=7200.0,
        recovery_check_interval_s=300.0,
    )
    ledger.set_provider_disabled("first", True)
    assert router.select(request(ALIAS), now=START).provider.id == "second"

    # Second fails at START + 1000s -> switches to third
    ledger.set_provider_disabled("second", True)
    res_third = router.select(request(ALIAS), now=START + 1000.0)
    assert res_third.provider.id == "third"

    b_third = router.affinity.get(scope_key("s1", ALIAS), now=START + 1000.0)
    assert b_third.bound_at == START + 1000.0
    assert b_third.degraded_since == START  # chain audit retained

    # First recovers
    ledger.set_provider_disabled("first", False)

    # At START + 7200s (7200s from initial degradation, but only 6200s on third):
    # Third must NOT recover yet because its current dwell is calculated from bound_at.
    res_6200 = router.select(request(ALIAS), now=START + 7200.0)
    assert res_6200.provider.id == "third"
    assert res_6200.stuck_to_session
    assert "recovery-dwell remaining=1000.0s" in res_6200.reason

    # At START + 1000.0 + 7200.0 = START + 8200s: dwell for third completes, recovers to first
    res_8200 = router.select(request(ALIAS), now=START + 8200.0)
    assert res_8200.provider.id == "first"


def test_current_failure_breaks_dwell_early(tmp_path):
    """Failure of current provider departs sticky immediately, unconstrained by dwell."""
    p1, p2 = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p1, p2],
        {ALIAS: [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=7200.0,
    )
    ledger.set_provider_disabled("first", True)
    assert router.select(request(ALIAS), now=START).provider.id == "second"

    # First is restored, but second suddenly fails (e.g. disabled) at START + 50s
    ledger.set_provider_disabled("first", False)
    ledger.set_provider_disabled("second", True)

    # Immediately departs second for first, ignoring 7150s remaining dwell
    res = router.select(request(ALIAS), now=START + 50.0)
    assert res.provider.id == "first"


def test_new_session_unaffected_by_old_session_dwell(tmp_path):
    """A new session always picks the preferred healthy provider without waiting for dwell."""
    p1, p2 = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p1, p2],
        {ALIAS: [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=7200.0,
    )
    ledger.set_provider_disabled("first", True)
    assert router.select(request(ALIAS, "s1"), now=START).provider.id == "second"

    ledger.set_provider_disabled("first", False)

    # s1 is bound and dwelling on second
    assert router.select(request(ALIAS, "s1"), now=START + 100.0).provider.id == "second"

    # s2 is a brand new session, selects first immediately
    assert router.select(request(ALIAS, "s2"), now=START + 100.0).provider.id == "first"


def test_clock_rollback_does_not_trigger_early_recovery_or_check(tmp_path):
    """Clock rollback does not cause negative elapsed time or early recovery."""
    p1, p2 = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p1, p2],
        {ALIAS: [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=7200.0,
        recovery_check_interval_s=300.0,
    )
    ledger.set_provider_disabled("first", True)
    assert router.select(request(ALIAS), now=START).provider.id == "second"
    ledger.set_provider_disabled("first", False)

    # Clock rolled back before bound_at
    res_rollback_dwell = router.select(request(ALIAS), now=START - 100.0)
    assert res_rollback_dwell.provider.id == "second"
    assert "recovery-dwell remaining=7200.0s" in res_rollback_dwell.reason

    # Dwell expires at 7300, check fails because first is re-disabled
    ledger.set_provider_disabled("first", True)
    assert router.select(request(ALIAS), now=START + 7300.0).provider.id == "second"
    binding = router.affinity.get(scope_key("s1", ALIAS), now=START + 7300.0)
    assert binding.last_recovery_check_at == START + 7300.0

    # Clock rolls back to 7250 (still > 7200 dwell, but before last_recovery_check_at)
    ledger.set_provider_disabled("first", False)
    res_rollback_interval = router.select(request(ALIAS), now=START + 7250.0)
    assert res_rollback_interval.provider.id == "second"
    assert "recovery-interval remaining=300.0s" in res_rollback_interval.reason


@pytest.mark.parametrize("block", ["disabled", "quota", "breaker"])
def test_recovery_does_not_bypass_disabled_quota_or_breaker(tmp_path, block):
    """When dwell expires, recovery check still enforces disabled, quota, and breaker gates."""
    p1, p2 = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p1, p2],
        {ALIAS: [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=7200.0,
        recovery_check_interval_s=300.0,
    )
    ledger.set_provider_disabled("first", True)
    assert router.select(request(ALIAS), now=START).provider.id == "second"

    if block != "disabled":
        ledger.set_provider_disabled("first", False)

    if block == "quota":
        ledger.record("first", 1001, now=START)
    elif block == "breaker":
        router.breaker.open_for("first", 600, START + 7200.0)

    # At 7200s, recovery check runs but first is blocked by the gate
    res = router.select(request(ALIAS), now=START + 7200.0)
    assert res.provider.id == "second"
    assert res.stuck_to_session


def test_affinity_snapshot_contains_dwell_age_and_last_check(tmp_path):
    """Affinity snapshot reports dwell_age_s and last_recovery_check_at."""
    p1, p2 = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path,
        [p1, p2],
        {ALIAS: [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=7200.0,
        recovery_check_interval_s=300.0,
    )
    ledger.set_provider_disabled("first", True)
    router.select(request(ALIAS), now=START)

    snap1 = router.affinity.snapshot(now=START + 50.0)
    assert len(snap1) == 1
    assert snap1[0]["provider"] == "second"
    assert snap1[0]["age_s"] == 50.0
    assert snap1[0]["dwell_age_s"] == 50.0
    assert snap1[0]["last_recovery_check_at"] is None
    assert snap1[0]["last_recovery_check_age_s"] is None

    # Check at 7200s fails
    router.select(request(ALIAS), now=START + 7200.0)
    snap2 = router.affinity.snapshot(now=START + 7250.0)
    assert len(snap2) == 1
    assert snap2[0]["dwell_age_s"] == 7250.0
    assert snap2[0]["last_recovery_check_at"] == START + 7200.0
    assert snap2[0]["last_recovery_check_age_s"] == 50.0
