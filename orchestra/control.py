"""Control plane: turn lifecycle readings into events.

Dependency is one-way: read quota/breaker/lifecycle and produce events only;
never select channels or alter quota. Notification failures cannot misroute requests,
and request-path instability must not create spurious alerts.

Retain only previous state for:
- `_prev[provider]` — recovery and restored-capacity transitions;
- `_tier_done`     — once-per-tier expiration warnings, retiring broader tiers already crossed;
- `_payg_since`    — sustained fallback duration before another reminder.

Deduplicate here rather than EventBus: crossing tiers without delivery (such as starting at T-2d
and retiring T-7d) requires bookkeeping before any event submission; EventBus `once`
has no such semantics.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Iterable

from .events import (
    AUTH_FAILED,
    CRITICAL,
    INFO,
    NOTICE,
    WARNING,
    Event,
    EventBus,
    FORECAST_LOW,
    LAST_PROVIDER,
    PAYG_COST_HIGH,
    PAYG_ENTERED,
    PLAN_EXPIRED,
    PLAN_EXPIRING,
    POOL_CAPACITY_LOW,
    PROVIDER_RECOVERED,
    QUOTA_EXHAUSTED,
    QUOTA_LOW,
)
from .lifecycle import ACTIVE, BAD, DRAINING, EXHAUSTED, EXPIRED, Lifecycle, day_start
from .types import ControlConfig, ProviderSpec

# Remind again after sustained fallback without Plan recovery, not on every request.
PAYG_REPEAT_S = 1800.0
# Low-quota alerts: at most one per provider per hour.
QUOTA_LOW_COOLDOWN_S = 3600.0


class ControlPlane:
    def __init__(
        self,
        cfg: Any,
        lifecycle: Lifecycle,
        bus: EventBus,
        control: ControlConfig | None = None,
    ) -> None:
        self.cfg = cfg
        self.lifecycle = lifecycle
        self.bus = bus
        self.control = control or ControlConfig()
        self._prev: dict[str, str] = {}
        self._tier_done: set[str] = set()
        self._payg_since: float | None = None
        self._payg_repeat_at: float = 0.0
        self._pool_low = False
        self._last_provider = False
        self.ticks = 0

    # ------------------------------------------------------------------ Specifications

    def specs(self) -> list[ProviderSpec]:
        return list(self.cfg.providers.values())

    # ------------------------------------------------------------------ One inspection

    def tick(self, now: float | None = None) -> list[Event]:
        """Run one pass and return only events actually delivered, consumed by tests/dashboard."""
        now = time.time() if now is None else now
        self.ticks += 1
        out: list[Event] = []
        specs = self.specs()
        for spec in specs:
            out.extend(self._tick_provider(spec, now))
        out.extend(self._tick_pool(specs, now))
        out.extend(self._tick_payg(specs, now))
        return out

    def _tick_provider(self, spec: ProviderSpec, now: float) -> list[Event]:
        out: list[Event] = []
        st = self.lifecycle.state(spec, now)
        prev = self._prev.get(spec.id)
        self._prev[spec.id] = st.status

        # Recovery clears deduplication before reporting, or the recovery itself would be silenced.
        if prev is not None and prev in BAD and st.status == ACTIVE:
            self.bus.forget(spec.id)
            self._tier_done = {k for k in self._tier_done if not k.startswith(f"{spec.id}:")}
            ev = self._fire(
                PROVIDER_RECOVERED,
                INFO,
                f"Recovered (previous state {prev}); new sessions reenter the Plan pool;"
                f"existing fallback sessions are not forcibly moved because their caches live there",
                spec.id,
                {"prev": prev, "headroom": st.headroom},
            )
            if ev:
                out.append(ev)

        if st.status == EXPIRED:
            ev = self._fire(
                PLAN_EXPIRED,
                CRITICAL,
                "Subscription expired; removed from new-session pool, requests use the next available channel",
                spec.id,
                {"expires_at": st.expires_at},
                once="expired",
            )
            if ev:
                out.append(ev)
        else:
            ev = self._tick_expiry(spec, st, now)
            if ev:
                out.append(ev)

        if st.status == EXHAUSTED:
            ev = self._fire(
                QUOTA_EXHAUSTED,
                WARNING,
                "Quota exhausted (headroom=0); channel removed",
                spec.id,
                {"headroom": st.headroom},
                once=f"exhausted:{int(day_start(now))}",
            )
            if ev:
                out.append(ev)
        elif st.status == DRAINING:
            ev = self._fire(
                QUOTA_LOW,
                WARNING,
                f"Low quota headroom={st.headroom:.4f} < {self.control.drain_headroom:.4f}, "
                f"; no new sessions, existing sessions continue to preserve cache",
                spec.id,
                {"headroom": st.headroom},
                once="low",
                cooldown_s=QUOTA_LOW_COOLDOWN_S,
            )
            if ev:
                out.append(ev)

        if spec.is_plan and st.status == ACTIVE:
            ev = self._tick_forecast(spec, now)
            if ev:
                out.append(ev)
        return out

    def _tick_expiry(self, spec: ProviderSpec, st: Any, now: float) -> Event | None:
        """Expiration warnings once per tier.

        If startup occurs at T-2d, both T-7d and T-3d were crossed;
        notify only the tightest tier and mark broader tiers retired without delivery.
        """
        if st.expires_in_s is None:
            return None
        hit = [t for t in sorted(self.control.expiry_warn_s) if st.expires_in_s <= t]
        if not hit:
            return None
        tightest = hit[0]
        newly = [t for t in hit if f"{spec.id}:{t}" not in self._tier_done]
        for t in hit:
            self._tier_done.add(f"{spec.id}:{t}")
        if not newly:
            return None
        level = CRITICAL if tightest <= 3600 else (WARNING if tightest <= 86400 else NOTICE)
        span = st.expires_in_s
        human = f"{span / 3600.0:.1f} hours" if span < 86400 else f"{span / 86400.0:.1f} days"
        return self._fire(
            PLAN_EXPIRING,
            level,
            f"Expires in {human} (at{time.strftime('%Y-%m-%d %H:%M', time.localtime(st.expires_at))}); "
            f"); the channel is removed at expiration without stopping the service",
            spec.id,
            {"expires_in_s": st.expires_in_s, "tier": tightest},
            once=f"expiry_{tightest}",
        )

    def _tick_forecast(self, spec: ProviderSpec, now: float) -> Event | None:
        fc = self.lifecycle.forecast(spec, now)
        if fc.eta_s is None or fc.eta_s > self.control.forecast_horizon_s:
            return None
        return self._fire(
            FORECAST_LOW,
            NOTICE,
            f"At the last {fc.lookback_s / 3600.0:.0f}h burn rate ({fc.burn_per_s * 86400:.4g}/day)"
            f"Estimated exhaustion in {fc.eta_s / 86400.0:.1f} days",
            spec.id,
            {"eta_s": fc.eta_s, "burn_per_s": fc.burn_per_s, "remaining": fc.remaining},
            once="eta",
            cooldown_s=43200.0,
        )

    def _tick_pool(self, specs: list[ProviderSpec], now: float) -> list[Event]:
        out: list[Event] = []
        cap = self.lifecycle.pool(specs, now)
        low = cap.total_plans > 0 and cap.usable_plans <= self.control.pool_capacity_low
        if low and not self._pool_low:
            breakdown = "、".join(f"{k} {v}" for k, v in sorted(cap.by_status.items()))
            ev = self._fire(
                POOL_CAPACITY_LOW,
                WARNING,
                f"Plan pool has only {cap.usable_plans}/{cap.total_plans} providers accepting new sessions ({breakdown}). "
                f"Service is healthy now but nearing fallback-only operation; renew or add a Plan",
                None,
                {"usable": cap.usable_plans, "total": cap.total_plans, "by_status": cap.by_status},
            )
            if ev:
                out.append(ev)
        self._pool_low = low

        # One usable channel including fallback is a single point of failure:
        # fallback still offers service, while one more failure with a sole channel stops everything.
        total_usable = cap.usable_plans + cap.payg_usable
        # 没有配置 HTTP 渠道的原生池，不属于这个 HTTP 容量告警的观测范围。
        solo = bool(specs) and total_usable <= 1
        if solo and not self._last_provider:
            ev = self._fire(
                LAST_PROVIDER,
                CRITICAL,
                f"Only {total_usable} usable HTTP channels remain (Plan: {cap.usable_plans}, "
                f"fallback: {cap.payg_usable}); HTTP redundancy is limited or unavailable. Check native targets separately",
                None,
                {"usable_plans": cap.usable_plans, "payg_usable": cap.payg_usable},
            )
            if ev:
                out.append(ev)
        self._last_provider = solo
        return out

    def _tick_payg(self, specs: list[ProviderSpec], now: float) -> list[Event]:
        """Daily fallback spending thresholds: soft limits warn; hard-limit behavior follows mode (see PaygLimits)."""
        out: list[Event] = []
        pl = self.control.payg
        if pl.daily_soft_limit_usd is None and pl.daily_hard_limit_usd is None:
            return out
        day = int(day_start(now))
        for spec in specs:
            if spec.is_plan or spec.is_free:
                continue
            spend = self.lifecycle.payg_spend_today(spec, now)
            if pl.daily_soft_limit_usd is not None and spend >= pl.daily_soft_limit_usd:
                ev = self._fire(
                    PAYG_COST_HIGH,
                    WARNING,
                    f"Daily spend ${spend:.6g} reached soft limit ${pl.daily_soft_limit_usd:.6g}"
                    + ("" if pl.mode == "availability_first" else "(mode=cost_first)"),
                    spec.id,
                    {"spend_today": spend, "limit": pl.daily_soft_limit_usd, "which": "soft"},
                    once=f"payg_soft:{day}",
                )
                if ev:
                    out.append(ev)
            if pl.daily_hard_limit_usd is not None and spend >= pl.daily_hard_limit_usd:
                blocked, _why = pl.blocks(spend)
                ev = self._fire(
                    PAYG_COST_HIGH,
                    CRITICAL,
                    f"Daily spend ${spend:.6g} reached hard limit ${pl.daily_hard_limit_usd:.6g}; "
                    + ("Fallback requests are now rejected (mode=cost_first)" if blocked
                       else "availability_first continues admission with alerts only"),
                    spec.id,
                    {"spend_today": spend, "limit": pl.daily_hard_limit_usd,
                     "which": "hard", "blocking": blocked},
                    once=f"payg_hard:{day}",
                )
                if ev:
                    out.append(ev)
        return out

    # ------------------------------------------------------------------ Request-side entry

    def note_request(
        self,
        spec: ProviderSpec,
        now: float | None = None,
        *,
        is_fallback: bool = True,
        plan_rejections: tuple[str, ...] = (),
    ) -> Event | None:
        """Record fallback after Plan failures, not explicit PAYG aliases.

        Called on the request path: O(1) memory operations/enqueue only, no network or disk.
        (`plan_rejections` is a precomputed routing string, transferred here without I/O.)

        Available Plan N/M describes the pool, not this request’s eligible candidates:
        a pool may be 9/9 while none match capability, prior failures or breaker state.
        Reporting only the pool would misleadingly imply available quota while spending cash,
        so include each candidate’s rejection reason.
        """
        now = time.time() if now is None else now
        if spec.is_plan or spec.is_free:
            self._payg_since = None
            self._payg_repeat_at = 0.0
            return None
        if not is_fallback:
            return None
        if self._payg_since is None:
            self._payg_since = now
            self._payg_repeat_at = now + PAYG_REPEAT_S
            cap = self.lifecycle.pool(self.specs(), now)
            why = "; ".join(plan_rejections) or "(no rejection reasons recorded)"
            return self._fire(
                PAYG_ENTERED,
                CRITICAL,
                f"Entered fallback tier {spec.id}: every token now incurs additional cash cost."
                f"Currently available Plans {cap.usable_plans}/{cap.total_plans}. "
                f"Plan rejection reasons by candidate:{why}. "
                f"Renew an existing Plan or add another",
                spec.id,
                {
                    "usable_plans": cap.usable_plans,
                    "total_plans": cap.total_plans,
                    "plan_rejections": list(plan_rejections),
                },
            )
        if now >= self._payg_repeat_at:
            self._payg_repeat_at = now + PAYG_REPEAT_S
            mins = (now - self._payg_since) / 60.0
            return self._fire(
                PAYG_ENTERED,
                WARNING,
                f"Fallback has run continuously for {mins:.0f} minutes without Plan-pool recovery",
                spec.id,
                {"payg_since": self._payg_since},
            )
        return None

    def note_auth_failure(self, spec: ProviderSpec, detail: str = "") -> Event | None:
        """Classify authentication failures separately: they are not breaker-counted and require configuration repair."""
        return self._fire(
            AUTH_FAILED,
            CRITICAL,
            f"Authentication failed:{detail or 'Upstream rejected this key'}. "
            f"Channel remains skipped until the key is changed; configuration failure, not a transient network issue",
            spec.id,
            {"detail": detail},
            once="auth",
            cooldown_s=3600.0,
        )

    # ------------------------------------------------------------------ Dashboard

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        specs = self.specs()
        cap = self.lifecycle.pool(specs, now)
        return {
            "now": now,
            "ticks": self.ticks,
            "providers": self.lifecycle.snapshot(specs, now),
            "pool": {
                "total_plans": cap.total_plans,
                "usable_plans": cap.usable_plans,
                "continuable_plans": cap.continuable_plans,
                "payg_usable": cap.payg_usable,
                "by_status": cap.by_status,
            },
            "pool_forecast": self._pool_forecast(specs, now),
            "payg": {
                "in_payg_since": self._payg_since,
                "soft_limit_usd": self.control.payg.daily_soft_limit_usd,
                "hard_limit_usd": self.control.payg.daily_hard_limit_usd,
                "mode": self.control.payg.mode,
            },
            "events": self.bus.recent(30),
            "notifier_errors": list(self.bus.errors),
        }

    def _pool_forecast(
        self, specs: list[ProviderSpec], now: float, lookback_s: float = 86400.0
    ) -> dict[str, Any] | None:
        """Pool ETA requires matching units: different meters/windows may use dollar-equivalents
        or credits, whose summed remaining values are undefined.
        Return None with an explanation when incompatible.
        """
        plans = [s for s in specs if s.is_plan and s.windows]

        def sig(s: ProviderSpec) -> tuple:
            return (
                (s.meter.input, s.meter.output, s.meter.cache_read, s.meter.cache_write),
                tuple(sorted((w.name, w.seconds, w.limit, w.mode) for w in s.windows)),
            )

        if not plans:
            return {"eta_s": None, "reason": "Pool contains no Plans with quota windows"}
        if len({sig(s) for s in plans}) > 1:
            return {
                "eta_s": None,
                "reason": "Pool Plan meters/windows differ; quota units cannot be summed and pool ETA is undefined",
            }
        # Deduplicate ledger keys after compatibility checks, exposing incompatible declarations even
        # across protocol legs of the same account. They read the same ledger; counting both
        # doubles usage/burn, underestimates remaining quota
        # and can halve pool ETA incorrectly.
        bodies: dict[str, ProviderSpec] = {}
        for s in plans:
            bodies.setdefault(s.ledger_key, s)
        plans = list(bodies.values())
        burn = sum(
            self.lifecycle.quota.ledger.usage(s.ledger_key, now - lookback_s, now, now)
            for s in plans
        ) / lookback_s
        per_window: dict[str, float] = {}
        for name in {w.name for w in plans[0].windows}:
            limit = used = 0.0
            for s in plans:
                snap = [x for x in self.lifecycle.quota.snapshots(s, now) if x.window == name]
                if snap:
                    limit += snap[0].limit
                    used += snap[0].used
            per_window[name] = max(0.0, limit - used)
        remaining = min(per_window.values()) if per_window else 0.0
        eta = remaining / burn if burn > 0 else None
        return {
            "remaining": remaining,
            "burn_per_s": burn,
            "eta_s": eta,
            "per_window_remaining": per_window,
            "reason": "" if burn > 0 else "No recent consumption; extrapolation undefined",
        }

    # ------------------------------------------------------------------ Internals

    def _fire(
        self,
        kind: str,
        level: str,
        message: str,
        provider: str | None,
        detail: dict[str, Any] | None = None,
        *,
        once: str | None = None,
        cooldown_s: float | None = None,
    ) -> Event | None:
        ev = Event(kind, level, message, provider, detail or {}, time.time())
        # `emit` returns whether an event was actually delivered; deduplicated events return None,
        # preventing callers from counting a silenced event as delivery.
        return ev if self.bus.emit(ev, once=once, cooldown_s=cooldown_s) else None


def run_loop(control: ControlPlane, stop: threading.Event, tick_s: float | None = None) -> None:
    """The control loop runs in a separate thread (app.py). SQLite reads are thread-safe
    with Ledger locking/check_same_thread=False, but should not compete with request handling
    for GIL/disk. Log whole-pass errors rather than letting inspection failures
    stop the service.
    """
    interval = tick_s or control.control.tick_s
    while not stop.is_set():
        try:
            control.tick()
        except Exception as exc:  # noqa: BLE001
            control.bus.errors.append(f"tick failed: {type(exc).__name__}: {exc}")
            del control.bus.errors[:-20]
        stop.wait(interval)


# Stable state ordering shared by /admin/lifecycle and CLI dashboard grouping.
STATUS_ORDER: tuple[str, ...] = (ACTIVE, DRAINING, "expiring_soon", EXHAUSTED, "cooldown", EXPIRED)


def order_states(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    idx = {s: i for i, s in enumerate(STATUS_ORDER)}
    return sorted(rows, key=lambda r: (idx.get(r.get("status", ""), 99), r.get("provider", "")))
