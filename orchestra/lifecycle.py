"""Plan lifecycle control plane.

The request hot path asks only two questions:

    can_accept_new_session(spec)         — may it accept a new session?
    can_continue_existing_session(spec)  — may an existing session continue?

These predicates deliberately differ. When a Plan nears exhaustion,
stop adding new sessions but retain those already running. Moving one
forces a large prefix cache miss on another account, defeating the goal
of preserving long-lived API affinity.

Hysteresis
------------------
Enter and exit at different thresholds: below `drain_headroom` enters DRAINING; only recovery above
`recover_headroom` returns to ACTIVE. A single threshold would oscillate near the boundary,
repeatedly admitting sessions that soon require moving again.

Expiration
----
EXPIRED blocks requests not yet started, including new requests in existing sessions,
without terminating an in-flight request already accepted upstream.
This is structural: the module holds no in-flight request handles or cancellation API,
so it cannot cut off a connection at expiration (`engine._invoke*` does not re-read state either).

Predicate order
--------
`EXPIRED > COOLDOWN > EXHAUSTED > DRAINING > EXPIRING_SOON > ACTIVE`.
The first three conditions reject both predicates; the last two block only new sessions.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable

from .types import ControlConfig, ProviderSpec, QuotaSnapshot

if TYPE_CHECKING:  # Type annotations only; avoid the config/router runtime import cycle.
    from .quota.manager import QuotaManager
    from .router.breaker import Breaker

ACTIVE = "active"
DRAINING = "draining"
EXPIRING_SOON = "expiring_soon"
# Do not import manager at runtime; see the config/router cycle noted above.
# Repeat this source label verbatim here; both copies must stay identical,
# as checked by the forecast case in test_official.py.
_UNKNOWN_SOURCE = "official_unavailable"
EXPIRED = "expired"
EXHAUSTED = "exhausted"
COOLDOWN = "cooldown"
UNAVAILABLE = "unavailable"

# The sole state that accepts new sessions.
ACCEPTING = frozenset({ACTIVE})
# States allowing existing sessions to continue include DRAINING and EXPIRING_SOON:
# stopping new admissions differs from expelling running sessions.
CONTINUABLE = frozenset({ACTIVE, DRAINING, EXPIRING_SOON})

# Unhealthy states used to detect recovery transitions.
BAD = frozenset({DRAINING, EXPIRING_SOON, EXPIRED, EXHAUSTED, COOLDOWN, UNAVAILABLE})

# Breaker state literals are not imported from router.breaker: `router/__init__`
# that imports router.router -> config -> this module. Before editing these literals, check
# `router/breaker.py` for CLOSED/HALF_OPEN/OPEN.
_BREAKER_OPEN = "open"


@dataclass(frozen=True)
class PlanState:
    """One provider’s lifecycle reading at a given instant."""

    provider: str
    billing: str
    status: str
    headroom: float
    reason: str
    expires_at: float | None = None
    expires_in_s: float | None = None

    @property
    def accepts_new_session(self) -> bool:
        return self.status in ACCEPTING

    @property
    def continuable(self) -> bool:
        return self.status in CONTINUABLE


@dataclass(frozen=True)
class PoolCapacity:
    """Capacity reading for a Plan pool. `usable_plans` Count only providers able to accept new sessions."""

    total_plans: int
    by_status: dict[str, int]
    usable_plans: int
    continuable_plans: int
    payg_usable: int

    @property
    def unusable_plans(self) -> int:
        return self.total_plans - self.usable_plans


@dataclass(frozen=True)
class Forecast:
    """Estimated provider lifetime based on measured consumption rate.

    Never sum across providers with different meter units: Go may use dollar-equivalents
    while Claude may use credits. Adding those remaining values produces
    an undefined number. Pool totals require matching units; see pool_eta.
    """

    provider: str
    remaining: float
    burn_per_s: float
    eta_s: float | None
    lookback_s: float
    note: str = ""


def day_start(now: float) -> float:
    """Local midnight; PAYG daily spending follows the local calendar day."""
    lt = time.localtime(now)
    return time.mktime(
        (lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst)
    )


class Lifecycle:
    """Convert quota and breaker readings into a state and two predicates.

    The only retained state is the previous state word for hysteresis. Never cache quota
    readings here: changing quota would make a cached value stale.
    """

    def __init__(
        self,
        quota: "QuotaManager",
        breaker: "Breaker",
        control: ControlConfig | None = None,
    ) -> None:
        self.quota = quota
        self.breaker = breaker
        self.control = control or ControlConfig()
        self._last: dict[str, str] = {}

    # ------------------------------------------------------------------ Read path

    def state(self, spec: ProviderSpec, now: float | None = None) -> PlanState:
        now = time.time() if now is None else now
        headroom = self.quota.headroom(spec, now)
        expires_at = spec.expires_at
        expires_in = None if expires_at is None else expires_at - now
        prev = self._last.get(spec.id)

        if expires_at is not None and now >= expires_at:
            status, reason = EXPIRED, "Subscription expired"
        elif self.quota.official_unavailable_reason(spec.ledger_key) is not None:
            status = UNAVAILABLE
            reason = self.quota.official_unavailable_reason(spec.ledger_key) or "Official reading unavailable"
            # No usable pool capacity. Raw quota snapshots remain explicitly unknown.
            headroom = 0.0
        elif self._breaker_open(spec, now):
            status, reason = COOLDOWN, "Circuit open (temporary failure cooldown)"
        elif spec.windows and headroom <= 0.0:
            status, reason = EXHAUSTED, "Quota exhausted" + self._reset_hint(spec, now)
        elif self._is_draining(headroom, prev):
            status, reason = DRAINING, (
                f"Low quota headroom={headroom:.4f} "
                f"< drain={self.control.drain_headroom:.4f}"
                + (" (hysteresis: not yet above recover)" if headroom >= self.control.drain_headroom else "")
            )
        elif expires_in is not None and expires_in <= self.control.expiring_soon_s:
            status, reason = EXPIRING_SOON, f"{expires_in / 3600.0:.2f}h until expiration"
        else:
            status, reason = ACTIVE, "ok"

        self._last[spec.id] = status
        return PlanState(
            provider=spec.id,
            billing=spec.billing,
            status=status,
            headroom=headroom,
            reason=reason,
            expires_at=expires_at,
            expires_in_s=expires_in,
        )

    def _reset_hint(self, spec: ProviderSpec, now: float) -> str:
        """Append the observed reset anchor to the exhaustion reason.

        Exhaustion alone is insufficient; callers need the observed wait time,
        and windows already carry `reset_at` from official readings. Without an anchor, append nothing.
        Say observed reset time rather than guaranteed recovery: the anchor is an upstream claim
        that measurement can invalidate. On 2026-10-28 upstream predicted two hours at 19:18,
        but reported `isRateLimited=false` by 19:27.
        Actual recovery is determined by the next `official_refresh_s` refresh, not this message.
        """
        resets = [s.reset_at for s in self.quota.snapshots(spec, now) if s.reset_at]
        if not resets:
            return ""
        return f" (observed reset time {time.strftime('%m-%d %H:%M', time.localtime(min(resets)))})"

    def _is_draining(self, headroom: float, prev: str | None) -> bool:
        if headroom < self.control.drain_headroom:
            return True
        # Hysteresis: DRAINING must recover above the recovery threshold before admission.
        return prev == DRAINING and headroom < self.control.recover_headroom

    def _breaker_open(self, spec: ProviderSpec, now: float) -> bool:
        # Read state() only, never allow(): a half-open allow() consumes
        # the sole probe (half_open_inflight=True). A dashboard/control-plane read
        # must not starve the actual request that should receive it.
        return self.breaker.state(spec.id, now) == _BREAKER_OPEN

    # ------------------------------------------------------------------ Two predicates

    def can_accept_new_session(
        self, spec: ProviderSpec, now: float | None = None
    ) -> tuple[bool, str]:
        now = time.time() if now is None else now
        st = self.state(spec, now)
        if not spec.is_plan:
            if spec.is_free:
                return True, "ok"
            # PAYG has no quota windows, only spending gates; the default tier never rejects (see PaygLimits).
            blocked, why = self.control.payg.blocks(self.payg_spend_today(spec, now))
            return (False, why) if blocked else (True, "ok")
        if not st.accepts_new_session:
            return False, f"status={st.status}({st.reason})"
        return True, "ok"

    def can_continue_existing_session(
        self, spec: ProviderSpec, now: float | None = None
    ) -> tuple[bool, str]:
        now = time.time() if now is None else now
        st = self.state(spec, now)
        if st.status in CONTINUABLE:
            if not spec.is_plan and not spec.is_free:
                # Continuing is still a new request and cannot bypass explicit spending gates through affinity; leave in-flight work alone.
                blocked, why = self.control.payg.blocks(self.payg_spend_today(spec, now))
                if blocked:
                    return False, why
            return True, "ok"
        return False, f"status={st.status}({st.reason}); existing sessions must also move"

    # ------------------------------------------------------------------ Batch reads

    def plan_specs(self, specs: Iterable[ProviderSpec]) -> list[ProviderSpec]:
        return [s for s in specs if s.is_plan]

    def pool(self, specs: Iterable[ProviderSpec], now: float | None = None) -> PoolCapacity:
        now = time.time() if now is None else now
        by_status: dict[str, int] = {}
        plans = usable = continuable = payg_usable = 0
        for spec in specs:
            st = self.state(spec, now)
            if not spec.is_plan:
                if st.status in ACCEPTING:
                    payg_usable += 1
                continue
            plans += 1
            by_status[st.status] = by_status.get(st.status, 0) + 1
            if st.accepts_new_session:
                usable += 1
            if st.continuable:
                continuable += 1
        return PoolCapacity(
            total_plans=plans,
            by_status=by_status,
            usable_plans=usable,
            continuable_plans=continuable,
            payg_usable=payg_usable,
        )

    def snapshot(
        self, specs: Iterable[ProviderSpec], now: float | None = None
    ) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        out = []
        for spec in specs:
            st = self.state(spec, now)
            out.append(
                {
                    "provider": st.provider,
                    "billing": st.billing,
                    "status": st.status,
                    "headroom": st.headroom,
                    "reason": st.reason,
                    # Channels without quota windows (such as CPA/Plus) always have headroom=1.0,
                    # indistinguishable from a full reading unless separately identified.
                    "metered": bool(spec.windows),
                    "expires_in_s": st.expires_in_s,
                    "accepts_new_session": st.accepts_new_session,
                    "continuable": st.continuable,
                }
            )
        return out

    # ------------------------------------------------------------------ Forecasts

    def payg_spend_today(self, spec: ProviderSpec, now: float | None = None) -> float:
        now = time.time() if now is None else now
        # Ledger key, not provider ID: protocol legs for the same account consume the same funds.
        return self.quota.ledger.usage(spec.ledger_key, day_start(now), now, now)

    def forecast(
        self,
        spec: ProviderSpec,
        now: float | None = None,
        lookback_s: float = 86400.0,
    ) -> Forecast:
        """ETA = tightest window’s remaining quota divided by measured burn rate.

        Use the local ledger rate with no network delay, not an upstream query.
        Most channels lack stable usage endpoints; scraping a website
        turns a dictionary lookup into a fragile system.
        """
        now = time.time() if now is None else now
        snaps: list[QuotaSnapshot] = self.quota.snapshots(spec, now)
        if not snaps:
            return Forecast(spec.id, 0.0, 0.0, None, lookback_s, "No quota windows")
        # For a declared official endpoint without a reading, remaining means unconstrained
        # (= limit); dividing it by burn would produce a specific but unsupported ETA.
        # Rare during normal operation with five-minute background refreshes, `status`
        # but reachable offline or during persistent endpoint failures.
        unknown = [s.window for s in snaps if s.source == _UNKNOWN_SOURCE]
        if unknown:
            return Forecast(
                spec.id, 0.0, 0.0, None, lookback_s,
                f"Official reading missing ({'/'.join(unknown)}); extrapolation undefined",
            )
        remaining = min(s.remaining for s in snaps)
        burned = self.quota.ledger.usage(spec.ledger_key, now - lookback_s, now, now)
        burn_per_s = burned / lookback_s if lookback_s > 0 else 0.0
        if burn_per_s <= 0.0:
            return Forecast(
                spec.id, remaining, 0.0, None, lookback_s,
                f"Last {lookback_s / 3600.0:.0f}h without consumption; extrapolation undefined",
            )
        return Forecast(spec.id, remaining, burn_per_s, remaining / burn_per_s, lookback_s)
