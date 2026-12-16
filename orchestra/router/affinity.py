"""Session affinity: retain one cache domain for an Agent session when possible.

Unlike request-level balancing,
a long session may cache a 100k-token prefix; changing accounts forces
cache misses. Preserve healthy preferred bindings; ordered-pool fallback may return after preferred recovery.
"""
from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass(slots=True)
class Binding:
    session_id: str
    provider_id: str
    cache_domain: str
    model: str
    bound_at: float
    # Bound to a nonfirst ordered-pool target; allow recovery without rewriting this marker on pool reorder.
    degraded: bool = False
    # Fallback-chain start epoch; clear on preferred recovery, retain across further fallback
    # for chain provenance. Per-tier dwell now uses bound_at.
    degraded_since: float | None = None
    # Last recovery-check epoch; None permits the first check immediately after dwell,
    # then failed checks are throttled by recovery_check_interval_s.
    last_recovery_check_at: float | None = None
    # Actual call failure removes affinity/dwell privilege but retains binding for transition provenance.
    failed: bool = False

    @property
    def routing_state(self) -> str:
        if self.failed:
            return "reselect"
        return "degraded" if self.degraded else "preferred"


_SEP = "\x00"


def scope_key(session_id: str, alias: str | None = None) -> str:
    """Scope bindings by session*entry alias so different pools do not overwrite one another.

    Super/Sub need not share sessions; omitted aliases retain legacy bare keys.
    """
    if not alias:
        return session_id
    return f"{alias}{_SEP}{session_id}"


def _display(key: str) -> str:
    return key.rsplit(_SEP, 1)[-1] if _SEP in key else key


class AffinityStore:
    def __init__(self, ttl_s: float = 6 * 3600.0) -> None:
        self.ttl_s = ttl_s
        self._binds: dict[str, Binding] = {}
        self._next_sweep: float | None = None

    def get(self, session_id: str, now: float | None = None) -> Binding | None:
        now = time.time() if now is None else now
        b = self._binds.get(session_id)
        if b is None:
            return None
        if now - b.bound_at > self.ttl_s:
            self._binds.pop(session_id, None)
            return None
        return b

    def bind(self, session_id: str, provider_id: str, cache_domain: str,
             model: str, now: float | None = None,
             *, degraded: bool = False,
             degraded_since: float | None = None,
             last_recovery_check_at: float | None = None) -> Binding:
        """Bind. `degraded_since` is computed by routing from the fallback chain; preferred bindings pass None."""
        now = time.time() if now is None else now
        # 只产生新会话且无人查看仪表盘时，也要回收过期键。不延长绑定或重置驻留时钟。
        if self._next_sweep is None or now >= self._next_sweep:
            self._purge_expired(now)
            self._next_sweep = now + min(self.ttl_s, 300.0)
        b = Binding(
            session_id=session_id,
            provider_id=provider_id,
            cache_domain=cache_domain,
            model=model,
            bound_at=now,
            degraded=degraded,
            degraded_since=degraded_since if degraded else None,
            last_recovery_check_at=last_recovery_check_at,
        )
        self._binds[session_id] = b
        return b

    def rebind(self, session_id: str, provider_id: str, cache_domain: str,
               model: str, now: float | None = None) -> Binding:
        """Record provider transitions explicitly because they incur cache-miss costs."""
        return self.bind(session_id, provider_id, cache_domain, model, now)

    def invalidate_provider(self, provider_id: str) -> None:
        """Match provider-level failure scope, returning all affected bindings to route selection."""
        for binding in self._binds.values():
            if binding.provider_id == provider_id:
                binding.failed = True

    def _purge_expired(self, now: float) -> None:
        # Reuse selection-query TTL logic; observation neither renews nor discards unexpired failure chains.
        for key in list(self._binds):
            self.get(key, now)

    def active_domains(self, now: float | None = None) -> dict[str, int]:
        now = time.time() if now is None else now
        self._purge_expired(now)
        out: dict[str, int] = {}
        for b in self._binds.values():
            out[b.cache_domain] = out.get(b.cache_domain, 0) + 1
        return out

    def snapshot(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        self._purge_expired(now)
        return [
            {
                # Internal keys contain entry aliases (`<alias>\x00<session>`); public session_id
                # still identifies only the session, with alias separate; never expose internal keys as session IDs.
                "session_id": _display(b.session_id),
                "alias": (
                    b.session_id.rsplit(_SEP, 1)[0]
                    if _SEP in b.session_id else None
                ),
                "provider": b.provider_id,
                "cache_domain": b.cache_domain,
                "model": b.model,
                "age_s": round(now - b.bound_at, 1),
                "dwell_age_s": round(now - b.bound_at, 1),
                "degraded": b.degraded,
                "routing_state": b.routing_state,
                "last_recovery_check_at": b.last_recovery_check_at,
                "last_recovery_check_age_s": (
                    round(now - b.last_recovery_check_at, 1)
                    if b.last_recovery_check_at is not None
                    else None
                ),
            }
            for b in self._binds.values()
        ]
