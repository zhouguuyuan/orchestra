"""Lifecycle: state machine, two predicates, hysteresis, expiration, spending gates and forecasts.

Use real Ledger, QuotaManager and Breaker instances: the subject is
how recorded ledger usage determines state. Mocked expected values would replace that subject.

Two time-control methods follow existing production paths:
  · `ledger.record(..., now=t)` — writes the same charges table as settlement,
    using the same accounting basis (`usage()` reads it);
  · `quota.note_official(...)`  — injects official values to position headroom precisely
    anywhere in the interval; a monotonically increasing ledger cannot place every intermediate value.
"""
from __future__ import annotations

import time

import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.lifecycle import (
    ACTIVE,
    COOLDOWN,
    DRAINING,
    EXHAUSTED,
    EXPIRED,
    EXPIRING_SOON,
    Lifecycle,
    day_start,
)
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore
from orchestra.router.breaker import Breaker
from orchestra.router.router import Router
from orchestra.types import (
    ControlConfig,
    GatewayRequest,
    MeterSpec,
    ModelSpec,
    PaygLimits,
    ProviderSpec,
    Usage,
    WindowSpec,
)

CAPS = frozenset({"tool_calling"})
W5H = WindowSpec("5h", 18000, 1000.0, "rolling")
NOW = time.time()


def provider(pid, *, billing="plan", windows=(W5H,), expires_at=None, meter=None):
    return ProviderSpec(
        id=pid,
        adapter="anthropic",
        base_url="http://x",
        api_key_env="K",
        cache_domain=f"dom_{pid}",
        billing=billing,
        models={"m": ModelSpec(name="m", capabilities=CAPS, context=200_000)},
        windows=tuple(windows),
        meter=meter or MeterSpec(input=1.0, output=1.0),
        expires_at=expires_at,
    )


def build(tmp_path, providers, control=None):
    cfg = GatewayConfig(
        providers={p.id: p for p in providers},
        aliases={"smart": AliasSpec("smart", tuple((p.id, "m") for p in providers))},
        control=control or ControlConfig(),
    )
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    for p in providers:
        qm.register(p)
    br = Breaker(failure_threshold=3, cooldown_s=30.0)
    life = Lifecycle(qm, br, cfg.control)
    router = Router(cfg, qm, AffinityStore(), br, life)
    return cfg, led, qm, br, life, router


def spend(led, spec, amount, when=None):
    """Record settled consumption in quota units, using the same `Ledger.settle` charges table as settlement."""
    led.record(spec.id, amount, now=NOW if when is None else when)


def t() -> float:
    """Query time must be current time.

    Never query new charges with an import-time frozen `NOW` value: charge timestamps use the recording-time
    wall clock, a few microseconds later than `NOW` while the query `usage()` interval is `ts <= now` so that charge falls
    outside the window and appears unspent. A real failure printed ACTIVE with
    headroom=1.0, misleadingly normal.
    """
    return time.time()


def spend_real(qm, spec, tokens):
    """Record through the real reserve-to-settle path, including meter conversion."""
    rid = qm.reserve(spec, tokens, ttl_s=10_000_000)
    return qm.settle(rid, spec, Usage(input_tokens=int(tokens)), tokens)


def drive(qm, spec, used, limit=1000.0, window="5h"):
    """Set exact window usage through official override: headroom = 1 - used/limit."""
    qm.note_official(spec.id, window, limit=limit, used=used, reset_at=NOW + 9000)


# --------------------------------------------------------------------------- Two predicates

def test_drain_blocks_new_but_not_existing(tmp_path):
    """Below drain, stop new sessions while retaining existing ones and their caches."""
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    spend_real(qm, p, 950.0)                 # headroom = 5% < 10%
    now = t()
    st = life.state(p, now)
    assert st.status == DRAINING, st
    assert st.headroom == pytest.approx(0.05, abs=1e-6)
    assert life.can_accept_new_session(p, now)[0] is False
    assert life.can_continue_existing_session(p, now)[0] is True


def test_full_health_is_active(tmp_path):
    """Positive control: identical path and predicate must yield ACTIVE with sufficient quota."""
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    st = life.state(p, NOW)
    assert st.status == ACTIVE and st.headroom == 1.0
    assert life.can_accept_new_session(p, NOW)[0] is True


def test_exhausted_blocks_both(tmp_path):
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    spend(led, p, 1000.0)
    st = life.state(p, NOW)
    assert st.status == EXHAUSTED and st.headroom == 0.0
    assert life.can_accept_new_session(p, NOW)[0] is False
    assert life.can_continue_existing_session(p, NOW)[0] is False


def test_exhausted_reason_carries_the_official_reset_time(tmp_path):
    """Exhaustion must explain the observed wait; in the 2026-10-28 case, switching to Gemini showed unavailable
    although official readings held a reset anchor. The anchor comes from `snapshots().reset_at`."""
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    drive(qm, p, 1000.0)
    st = life.state(p, NOW)
    assert st.status == EXHAUSTED, st
    assert "observed reset time" in st.reason, st.reason


def test_expired_blocks_both_and_carries_the_reading(tmp_path):
    p = provider("a", expires_at=NOW - 1.0)
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    st = life.state(p, NOW)
    assert st.status == EXPIRED and st.expires_in_s == pytest.approx(-1.0)
    assert life.can_accept_new_session(p, NOW)[0] is False
    assert life.can_continue_existing_session(p, NOW)[0] is False


def test_expiring_soon_blocks_new_but_keeps_existing(tmp_path):
    p = provider("a", expires_at=NOW + 3600.0)
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    st = life.state(p, NOW)
    assert st.status == EXPIRING_SOON, st
    assert life.can_accept_new_session(p, NOW)[0] is False
    assert life.can_continue_existing_session(p, NOW)[0] is True


def test_cooldown_from_breaker_and_recovery(tmp_path):
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    for _ in range(3):
        br.record_failure(p.id, "server_error", NOW)
    assert life.state(p, NOW).status == COOLDOWN
    assert life.can_accept_new_session(p, NOW)[0] is False
    # Recover after cooldown; one transient network failure must not permanently remove the channel.
    assert life.state(p, NOW + 31.0).status == ACTIVE


def test_state_read_does_not_consume_half_open_probe(tmp_path):
    """Reads must not call breaker.allow(), which consumes the sole half-open probe.

    Behavioral criterion: after repeated state reads, allow() must still grant exactly one probe.
    """
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    for _ in range(3):
        br.record_failure(p.id, "server_error", NOW)
    t = NOW + 31.0
    assert br.state(p.id, t) == "half_open"
    for _ in range(5):
        life.state(p, t)                      # Read five times.
    assert br.allow(p.id, t) is True, "State reads consumed the half-open probe"


# --------------------------------------------------------------------------- Hysteresis

def test_hysteresis_holds_draining_until_headroom_recovers(tmp_path):
    """drain=0.10 / recover=0.20: history, not the threshold alone, determines the 15% middle band."""
    p = provider("a")
    control = ControlConfig(drain_headroom=0.10, recover_headroom=0.20)
    cfg, led, qm, br, life, router = build(tmp_path, [p], control)

    drive(qm, p, 950.0)                       # 5% enters DRAINING.
    assert life.state(p, NOW).status == DRAINING
    drive(qm, p, 850.0)                       # 15%:> drain but < recover
    st = life.state(p, NOW)
    assert st.headroom == pytest.approx(0.15, abs=1e-6)
    assert st.status == DRAINING, "With DRAINING history, 15% must still reject new sessions"
    assert "hysteresis" in st.reason, st.reason
    drive(qm, p, 750.0)                       # 25% > recover; recovered
    assert life.state(p, NOW).status == ACTIVE


def test_hysteresis_control_without_history(tmp_path):
    """Positive control: the same 15% without DRAINING history yields ACTIVE.

    Without this control, the previous reading could reflect a constant 15% DRAINING rule
    rather than historical hysteresis, indicating an incorrect drain threshold.
    """
    p = provider("a")
    control = ControlConfig(drain_headroom=0.10, recover_headroom=0.20)
    cfg, led, qm, br, life, router = build(tmp_path, [p], control)
    drive(qm, p, 850.0)
    assert life.state(p, NOW).status == ACTIVE


# --------------------------------------------------------------------------- Spending gates

PAYG_METER = MeterSpec(input=3e-7, output=1.2e-6)


def test_payg_availability_first_never_blocks(tmp_path):
    """Default fallback never rejects: preserve service when all Plans are unavailable."""
    p = provider("payg", billing="payg", windows=(), meter=PAYG_METER)
    control = ControlConfig(
        payg=PaygLimits(daily_soft_limit_usd=0.01, daily_hard_limit_usd=0.02)
    )
    cfg, led, qm, br, life, router = build(tmp_path, [p], control)
    spend_real(qm, p, 1_000_000.0)            # 1e6 × 3e-7 = $0.3
    now = time.time()
    today = life.payg_spend_today(p, now)
    assert today > 0.02, today
    assert life.can_accept_new_session(p, now)[0] is True
    blocked, _ = control.payg.blocks(today)
    assert blocked is False


def test_payg_cost_first_blocks_over_hard_limit(tmp_path):
    p = provider("payg", billing="payg", windows=(), meter=PAYG_METER)
    control = ControlConfig(
        payg=PaygLimits(daily_soft_limit_usd=0.01, daily_hard_limit_usd=0.02,
                        mode="cost_first")
    )
    cfg, led, qm, br, life, router = build(tmp_path, [p], control)
    spend_real(qm, p, 1_000_000.0)
    now = time.time()
    ok, why = life.can_accept_new_session(p, now)
    assert ok is False
    # Format money with .6g; fixed-point formatting can print real 1e-5 spending as zero.
    assert "hard limit" in why, why
    assert "0.3" in why, why


def test_day_start_is_local_midnight():
    lt = time.localtime(NOW)
    assert time.localtime(day_start(NOW))[:3] == (lt.tm_year, lt.tm_mon, lt.tm_mday)
    assert time.localtime(day_start(NOW)).tm_hour == 0


# --------------------------------------------------------------------------- Pool capacity

def test_pool_counts_use_the_strict_predicate(tmp_path):
    a = provider("a")
    b = provider("b")
    c = provider("c", expires_at=NOW - 1.0)
    cfg, led, qm, br, life, router = build(tmp_path, [a, b, c])
    spend(led, a, 950.0)                      # a: DRAINING, continuable but not accepting new sessions.
    cap = life.pool([a, b, c], t())
    assert cap.total_plans == 3
    assert cap.usable_plans == 1, cap          # Only b.
    assert cap.continuable_plans == 2, cap     # b + a
    assert cap.by_status == {DRAINING: 1, ACTIVE: 1, EXPIRED: 1}, cap.by_status
    assert cap.unusable_plans == 2


def test_router_drains_plan_pool_but_keeps_sticky(tmp_path):
    """End-to-end routing: constrained Plans receive no new sessions but retain existing affinity."""
    a = provider("a")
    b = provider("b")
    cfg, led, qm, br, life, router = build(tmp_path, [a, b])
    d0 = router.select(GatewayRequest(model_alias="smart", session_id="s1",
                                      protocol="anthropic"), t())
    stuck = d0.provider.id
    spend(led, a, 950.0)
    assert life.state(a, t()).status == DRAINING
    d1 = router.select(GatewayRequest(model_alias="smart", session_id="s1",
                                      protocol="anthropic"), t())
    assert d1.stuck_to_session is True and d1.provider.id == stuck
    # New sessions must never land on a.
    for i in range(3):
        d2 = router.select(GatewayRequest(model_alias="smart", session_id=f"s2-{i}",
                                          protocol="anthropic"), t())
        assert d2.provider.id != "a", d2.reason


# --------------------------------------------------------------------------- Forecasts

def test_forecast_is_undefined_without_burn(tmp_path):
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    fc = life.forecast(p, NOW, lookback_s=3600.0)
    assert fc.eta_s is None
    assert "without consumption" in fc.note, fc


def test_forecast_eta_from_real_burn(tmp_path):
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    spend(led, p, 100.0, when=NOW - 1800.0)   # Burned 100 half an hour ago; 900 remain.
    fc = life.forecast(p, NOW, lookback_s=3600.0)
    assert fc.burn_per_s == pytest.approx(100.0 / 3600.0)
    assert fc.eta_s == pytest.approx(9 * 3600.0, rel=1e-6)   # 900 ÷ (100/3600)


def test_forecast_no_window_is_named_not_zero(tmp_path):
    p = provider("payg", billing="payg", windows=())
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    fc = life.forecast(p, NOW)
    assert fc.eta_s is None and fc.note == "No quota windows"
