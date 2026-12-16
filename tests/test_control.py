"""Control-plane alerts: when they should fire and when they must remain silent.

Its failure modes differ from routing: misrouting sends requests to the wrong channel, while bad alerts
hide impending failure or produce numbing minute-by-minute noise. Test both:
every positive alert case needs a nearby silence control.

`tick` ’s `now` is explicit, so tests can advance time; EventBus deduplication uses
actual wall time rather than tick’s now, so cooldown tests directly adjust `bus._sent`.
"""
from __future__ import annotations

import time

import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.control import PAYG_REPEAT_S, ControlPlane
from orchestra.events import (
    AUTH_FAILED,
    CRITICAL,
    NOTICE,
    PAYG_COST_HIGH,
    PAYG_ENTERED,
    PLAN_EXPIRED,
    PLAN_EXPIRING,
    POOL_CAPACITY_LOW,
    PROVIDER_RECOVERED,
    QUOTA_LOW,
    WARNING,
    EventBus,
)
from orchestra.lifecycle import Lifecycle
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.breaker import Breaker
from orchestra.types import (
    ControlConfig,
    MeterSpec,
    ModelSpec,
    PaygLimits,
    ProviderSpec,
    WindowSpec,
)

CAPS = frozenset({"tool_calling"})
W5H = WindowSpec("5h", 18000, 1000.0, "rolling")
HOUR = 3600.0
NOW = time.time()


def provider(pid, *, billing="plan", windows=(W5H,), expires_at=None, meter=None,
             quota_key=""):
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
        quota_key=quota_key,
    )


# Companion fallback channel: `last_provider` uses available Plans plus fallback <= 1」,
# A single-Plan fixture necessarily triggers it, obscuring unrelated expiration alerts.
# Add a companion whenever asserting exact event sequences,
# isolating the subject under test. Dedicated last_provider/pool_capacity_low
# cases deliberately omit the companion.
COMPANION = [provider("z_payg", billing="payg", windows=()), provider("z_plan")]


def quiet_control(**kw) -> ControlConfig:
    """Suppress pool-capacity alerts by default; enable them only in their dedicated cases."""
    kw.setdefault("pool_capacity_low", 0)
    return ControlConfig(**kw)


class Bench:
    def __init__(self, tmp_path, providers, control=None):
        providers = list(providers)
        self.cfg = GatewayConfig(
            providers={p.id: p for p in providers},
            aliases={"smart": AliasSpec("smart", tuple((p.id, "m") for p in providers))},
            control=control or quiet_control(),
        )
        self.led = Ledger(tmp_path / "l.db")
        self.qm = QuotaManager(self.led)
        for p in providers:
            self.qm.register(p)
        self.br = Breaker(failure_threshold=3, cooldown_s=30.0)
        self.life = Lifecycle(self.qm, self.br, self.cfg.control)
        self.bus = EventBus([], async_dispatch=False)
        self.ctrl = ControlPlane(self.cfg, self.life, self.bus, self.cfg.control)

    def add(self, spec: ProviderSpec) -> None:
        """Hot insertion: each ControlPlane tick reads cfg.providers and sees new providers next pass."""
        self.cfg.providers[spec.id] = spec
        self.qm.register(spec)

    def drop(self, pid: str) -> None:
        del self.cfg.providers[pid]

    def kinds(self, now) -> list[str]:
        return [e.kind for e in self.ctrl.tick(now)]

    def prompt_for(self, spec, used, limit=1000.0, window="5h") -> None:
        """Set exact headroom through`_min` without changing the official injection interface."""
        self.qm.note_official(spec.id, window, limit=limit, used=used,
                              reset_at=NOW + 90 * 86400)


def mkb(tmp_path, providers, control=None) -> Bench:
    return Bench(tmp_path, providers, control)


# --------------------------------------------------------------------------- Expiration warnings

def test_expiry_warns_once_per_tier(tmp_path):
    """Warn once at T-7d; repeating every tick would turn useful notice into noise."""
    p = provider("a", expires_at=NOW + 7 * 86400 - 60)
    b = mkb(tmp_path, [p, *COMPANION])
    first = b.ctrl.tick(NOW)
    assert [e.kind for e in first] == [PLAN_EXPIRING]
    assert first[0].level == NOTICE, first[0].level
    assert first[0].detail["tier"] == 604800.0
    assert b.ctrl.tick(NOW) == []
    assert b.ctrl.tick(NOW + 10) == []
    # Crossing T-1h warns again and escalates to CRITICAL.
    later = NOW + 7 * 86400 - 1800
    again = b.ctrl.tick(later)
    assert [e.kind for e in again] == [PLAN_EXPIRING]
    assert again[0].level == CRITICAL, again[0].level
    assert again[0].detail["tier"] == 3600.0


def test_late_start_warns_once_not_four_times(tmp_path):
    """Startup at T-2d crosses 7d/3d; report only the tightest tier."""
    p = provider("a", expires_at=NOW + 2 * 86400)
    b = mkb(tmp_path, [p, *COMPANION])
    events = b.ctrl.tick(NOW)
    assert [e.kind for e in events] == [PLAN_EXPIRING], events
    assert events[0].detail["tier"] == 259200.0     # Three-day tier.
    # Broader tiers were retired; a second pass must not deliver them later.
    assert b.ctrl.tick(NOW) == []


def test_expired_replaces_the_tier_warning(tmp_path):
    p = provider("a", expires_at=NOW - 1)
    b = mkb(tmp_path, [p, *COMPANION])
    events = b.ctrl.tick(NOW)
    assert [e.kind for e in events] == [PLAN_EXPIRED], events
    assert events[0].level == CRITICAL
    assert b.ctrl.tick(NOW + 60) == [], "Expiration is reported once"


# --------------------------------------------------------------------------- Quota

def test_quota_low_on_draining(tmp_path):
    p = provider("a")
    b = mkb(tmp_path, [p, *COMPANION])
    assert b.ctrl.tick(NOW) == []
    b.prompt_for(p, 950.0)                       # headroom 5% ⇒ DRAINING
    events = b.ctrl.tick(NOW)
    assert [e.kind for e in events] == [QUOTA_LOW]
    assert events[0].level == WARNING
    assert b.ctrl.tick(NOW) == [], "No duplicates within one cooldown"


def test_recovery_clears_the_dedup_so_a_second_exhaustion_still_alerts(tmp_path):
    """Without clearing deduplication on recovery, the next exhaustion would be permanently silent."""
    p = provider("a")
    b = mkb(tmp_path, [p, *COMPANION])
    b.prompt_for(p, 950.0)
    assert [e.kind for e in b.ctrl.tick(NOW)] == [QUOTA_LOW]
    # Recover by lowering the injected official usage.
    b.prompt_for(p, 0.0)
    events = b.ctrl.tick(NOW)
    assert [e.kind for e in events] == [PROVIDER_RECOVERED]
    assert events[0].level == "info"
    # A second low-quota transition must alert again.
    b.prompt_for(p, 950.0)
    assert [e.kind for e in b.ctrl.tick(NOW)] == [QUOTA_LOW]


# --------------------------------------------------------------------------- Pool capacity

def test_pool_capacity_low_fires_on_transition_and_rearms(tmp_path):
    a, b = provider("a"), provider("b")
    # Deliberately use default threshold=2 here; other cases suppress this alert,
    # so this case must independently verify the actual default.
    bench = mkb(tmp_path, [a, b], ControlConfig())
    events = bench.ctrl.tick(NOW)
    assert [e.kind for e in events] == [POOL_CAPACITY_LOW], events
    assert events[0].level == WARNING
    assert bench.ctrl.tick(NOW) == [], "No repeated alert without a change"
    # Hot-add a Plan to leave the alert state.
    bench.add(provider("c"))
    assert [e.kind for e in bench.ctrl.tick(NOW)] == []
    # Remove it again; resetting _pool_low must allow another alert.
    bench.drop("c")
    again = bench.ctrl.tick(NOW)
    assert [e.kind for e in again] == [POOL_CAPACITY_LOW], again


def test_last_provider_is_critical(tmp_path):
    """One usable channel is a single point of failure, more urgent than merely entering fallback."""
    payg = provider("payg", billing="payg", windows=())
    bench = mkb(tmp_path, [payg])
    events = bench.ctrl.tick(NOW)
    solo = [e for e in events if e.kind == "last_provider"]
    assert solo and solo[0].level == CRITICAL
    assert solo[0].detail == {"usable_plans": 0, "payg_usable": 1}


@pytest.mark.parametrize("configured", [False, True])
def test_last_provider_distinguishes_absent_http_pool_from_exhausted_pool(tmp_path, configured):
    """纯原生池没有 HTTP provider 不代表故障；已配置但耗尽仍须告警。"""
    p = provider("a")
    bench = mkb(tmp_path, [p] if configured else [])
    if configured:
        bench.prompt_for(p, 1000.0)
    solo = [event for event in bench.ctrl.tick(NOW) if event.kind == "last_provider"]
    assert bool(solo) is configured
    if configured:
        assert solo[0].detail == {"usable_plans": 0, "payg_usable": 0}
        assert "HTTP" in solo[0].message


def test_no_alert_when_pool_is_healthy(tmp_path):
    """Positive control: three healthy Plans plus fallback produce no alerts."""
    control = ControlConfig(pool_capacity_low=1)
    bench = mkb(tmp_path, [provider("a"), provider("b"), provider("c"),
                           provider("payg", billing="payg", windows=())], control)
    assert bench.ctrl.tick(NOW) == []


# --------------------------------------------------------------------------- Fallback tier

def test_payg_entry_alerts_immediately_then_every_30min(tmp_path):
    plans = [provider("a"), provider("b")]
    payg = provider("payg", billing="payg", windows=())
    bench = mkb(tmp_path, plans + [payg])

    first = bench.ctrl.note_request(payg, NOW)
    assert first is not None and first.kind == PAYG_ENTERED and first.level == CRITICAL
    assert "usable_plans" in first.detail
    # The immediately following request must not repeat the alert.
    assert bench.ctrl.note_request(payg, NOW + 1) is None
    assert bench.ctrl.note_request(payg, NOW + PAYG_REPEAT_S - 1) is None
    again = bench.ctrl.note_request(payg, NOW + PAYG_REPEAT_S)
    assert again is not None and again.level == WARNING, again


def test_returning_to_a_plan_resets_the_payg_clock(tmp_path):
    plan = provider("a")
    payg = provider("payg", billing="payg", windows=())
    bench = mkb(tmp_path, [plan, payg])
    assert bench.ctrl.note_request(payg, NOW) is not None
    assert bench.ctrl.note_request(plan, NOW + 10) is None      # Back on Plan.
    again = bench.ctrl.note_request(payg, NOW + 20)
    assert again is not None and again.level == CRITICAL, "Reentering fallback is a new first transition"


def test_explicit_payg_alias_does_not_claim_plan_fallback(tmp_path):
    payg = provider("payg", billing="payg", windows=())
    bench = mkb(tmp_path, [payg])
    assert bench.ctrl.note_request(payg, NOW, is_fallback=False) is None


def test_payg_cost_thresholds_are_daily_and_only_warn_in_availability_mode(tmp_path):
    payg = provider("payg", billing="payg", windows=(), meter=MeterSpec(input=1.0, output=1.0))
    control = quiet_control(
        payg=PaygLimits(daily_soft_limit_usd=1.0, daily_hard_limit_usd=20.0)
    )
    bench = mkb(tmp_path, [payg, *COMPANION], control)
    now = time.time()
    bench.led.record(payg.id, 5.0, now=now - 1.0)      # Above soft limit, below hard limit.
    events = bench.ctrl.tick(now)
    assert [e.kind for e in events] == [PAYG_COST_HIGH]
    assert events[0].detail["which"] == "soft" and events[0].level == WARNING
    assert bench.ctrl.tick(now) == [], "Report each tier only once per day"

    bench.led.record(payg.id, 20.0, now=now - 0.5)     # Cumulative 25. > hard limit
    events2 = bench.ctrl.tick(now)
    assert [e.kind for e in events2] == [PAYG_COST_HIGH]
    assert events2[0].detail["which"] == "hard"
    assert events2[0].level == CRITICAL
    # availability_first warns without blocking.
    assert events2[0].detail["blocking"] is False


# --------------------------------------------------------------------------- Authentication

def test_auth_failure_has_its_own_event_and_is_throttled(tmp_path):
    p = provider("a")
    bench = mkb(tmp_path, [p, *COMPANION])
    ev = bench.ctrl.note_auth_failure(p, "401 invalid key")
    assert ev is not None and ev.kind == AUTH_FAILED and ev.level == CRITICAL
    assert "401" in ev.message
    assert bench.ctrl.note_auth_failure(p, "401 invalid key") is None


# --------------------------------------------------------------------------- Dashboard

def test_snapshot_has_no_side_effects_on_the_breaker(tmp_path):
    """Repeated snapshot reads must consume no half-open probes or mutate state."""
    p = provider("a")
    bench = mkb(tmp_path, [p, *COMPANION])
    for _ in range(3):
        bench.br.record_failure(p.id, "server_error", NOW)
    t = NOW + 31.0
    for _ in range(5):
        snap = bench.ctrl.snapshot(t)
    assert bench.br.allow(p.id, t) is True
    statuses = {row["provider"]: row["status"] for row in snap["providers"]}
    # Cooldown elapsed: the tested channel must return to ACTIVE. The companion is naturally active,
    # so assert the subject directly and also check peers remain unchanged.
    assert statuses["a"] == "active", statuses
    assert set(statuses) == {"a", "z_payg", "z_plan"}, statuses
    assert snap["pool"]["usable_plans"] == 2        # a + z_plan
    assert snap["payg"]["mode"] == "availability_first"


def test_pool_forecast_refuses_to_sum_incompatible_units(tmp_path):
    """Summing remaining values of different dimensions is undefined and must be rejected."""
    a = provider("a")
    b = provider("b", meter=MeterSpec(input=3e-7, output=1.2e-6))
    bench = mkb(tmp_path, [a, b])
    fc = bench.ctrl.snapshot(NOW)["pool_forecast"]
    assert fc["eta_s"] is None
    assert "cannot be summed" in fc["reason"] or "meters/windows differ" in fc["reason"], fc


def test_pool_forecast_sums_when_units_match(tmp_path):
    a, b = provider("a"), provider("b")
    bench = mkb(tmp_path, [a, b])
    now = time.time()
    bench.led.record(a.id, 100.0, now=now - 3600.0)
    bench.led.record(b.id, 100.0, now=now - 3600.0)
    fc = bench.ctrl.snapshot(now)["pool_forecast"]
    assert fc["reason"] == ""
    # Pool limit 2000 minus 200 used gives 1800; 200 consumed over the 24h lookback
    # means rate=200/86400 and nine days remaining.
    assert fc["remaining"] == pytest.approx(1800.0, abs=1.0)
    assert fc["burn_per_s"] == pytest.approx(200.0 / 86400.0, rel=0.05)
    assert fc["eta_s"] == pytest.approx(9 * 86400.0, rel=0.05)


def test_pool_forecast_does_not_double_count_two_legs_of_one_account(tmp_path):
    """Protocol legs of one account share a ledger; pool ETA must deduplicate accounts.

    Without deduplication, remaining subtracts usage twice, burn adds it twice,
    and limits are inflated per leg (three times 1000
    instead of two accounts times 1000), creating plausible but false extra headroom.
    """
    openai_leg = provider("go__oc1", quota_key="oc1")
    cc_leg = provider("go_cc__oc1", quota_key="oc1")     # Another protocol leg for the same account.
    other = provider("go__oc2", quota_key="oc2")         # Another account.
    bench = mkb(tmp_path, [openai_leg, cc_leg, other])
    now = time.time()
    bench.led.record(openai_leg.ledger_key, 100.0, now=now - 3600.0)
    bench.led.record(other.ledger_key, 30.0, now=now - 3600.0)

    fc = bench.ctrl.snapshot(now)["pool_forecast"]
    assert fc["reason"] == ""
    # Pool five-hour limit counts accounts: 1000*2=2000, not three legs*1000.
    # Used: oc1 100 once + oc2 30 =130; remaining 1870.
    assert fc["remaining"] == pytest.approx(2000.0 - 130.0, abs=1.0)
    assert fc["burn_per_s"] == pytest.approx(130.0 / 86400.0, rel=0.05)


def test_order_states_is_stable(tmp_path):
    from orchestra.control import order_states

    rows = [{"provider": "z", "status": "expired"}, {"provider": "b", "status": "active"},
            {"provider": "a", "status": "active"}, {"provider": "m", "status": "draining"}]
    got = [(r["status"], r["provider"]) for r in order_states(rows)]
    assert got == [("active", "a"), ("active", "b"), ("draining", "m"), ("expired", "z")]
