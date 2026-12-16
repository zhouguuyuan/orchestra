"""Per-provider circuit breaker.

Count only errors for which switching can help:
  400 invalid request -> not counted; another provider would receive the same bad request
  PLAN quota exhaustion -> not counted; QuotaManager owns it, avoiding double penalties
  401/403 invalid credentials -> counted with longer cooldown
  429 rate limits / 5xx / timeouts -> counted

Half-open probes are single-use tickets acquired only when a route is actually selected:

  `allow()` acquires the single half-open probe; `can_probe()` reads without acquiring.

  Evaluate candidates with `can_probe()`, then acquire with `allow()` only for
  the selected request. Mixing these operations can freeze a route forever.

  Observed on 2026-10-15: `_admissible` called `allow()` on every candidate,
  although only one candidate would run. Three Go routes acquired tickets;
  only one ran, leaving the other two tickets held indefinitely. Subsequent
  `allow()` calls returned False. The dashboard reported `half_open`, not `open`,
  obscuring the fault. Consequences included repeated paid fallback spending
  and intermittent 503 `no_provider_available` responses.

  Return tickets through `record_success` or `record_failure` for every error
  category, including uncounted errors. Use `probe_ttl_s` to reclaim orphaned
  tickets. Keep all three paths; omitting one can permanently disable a route.
"""
from __future__ import annotations

import time
from collections import deque

from ..quota.collectors import (
    AUTH,
    NO_COUNT,
    REGION_BLOCKED,
    RETRYABLE,
)

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"
# Count only failures that might improve by switching provider.
RETRY_CLASSES = RETRYABLE


class Breaker:
    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_s: float = 30.0,
        window_s: float = 120.0,
        max_cooldown_s: float = 900.0,
        probe_ttl_s: float = 300.0,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_s = cooldown_s
        self.window_s = window_s
        self.max_cooldown_s = max_cooldown_s
        # Safety TTL for half-open probes; normal success/failure returns them explicitly.
        # Cover orphan paths where acquisition was followed by neither success nor failure, such as timeout followed by
        # an uncounted error. Without TTL, one lost ticket permanently disables the route.
        # Keep TTL at least comparable to upstream timeout so active probes are not prematurely reclaimed.
        self.probe_ttl_s = probe_ttl_s
        self._st: dict[str, dict] = {}

    def _state(self, pid: str) -> dict:
        return self._st.setdefault(
            pid,
            {
                "state": CLOSED,
                "consecutive": 0,
                "opened_until": 0.0,
                "cooldown": self.cooldown_s,
                "transient_until": 0.0,
                "half_open_inflight": False,
                "probe_taken_at": 0.0,   # Probe acquisition time; see probe_ttl_s.
                "events": deque(),   # (ts, ok, latency)
            },
        )

    # ------------------------------------------------------------------ Queries

    def allow(self, pid: str, now: float | None = None, *, owner: object | None = None) -> bool:
        """Acquire a ticket: may this route attempt now? Half-open allows one probe; mutates state."""
        now = time.time() if now is None else now
        s = self._state(pid)
        if s["state"] == OPEN:
            if now >= s["opened_until"]:
                s["state"] = HALF_OPEN
                self._release_probe(s)
            else:
                return False
        if s["state"] == HALF_OPEN:
            if self._probe_held(s, now):
                return False          # One half-open probe unless the existing ticket expired.
            s["half_open_inflight"] = True
            s["probe_taken_at"] = now
            s["probe_owner"] = owner
        return True

    def release_owned_probe(self, pid: str, owner: object) -> None:
        """取消不代表渠道失败；过期请求也不能释放后来的探针。"""
        s = self._state(pid)
        if owner is not None and s.get("probe_owner") is owner:
            self._release_probe(s)

    def can_probe(self, pid: str, now: float | None = None) -> bool:
        """Read without acquiring: is this route worth selecting now?

        Always evaluate candidates here, never with `allow()` because ticket acquisition consumes the sole half-open slot;
        acquiring without execution/release freezes the route, as described above.
        """
        now = time.time() if now is None else now
        s = self._state(pid)
        if s["state"] == OPEN:
            return now >= s["opened_until"]
        if s["state"] == HALF_OPEN:
            return not self._probe_held(s, now)
        return True

    def _probe_held(self, s: dict, now: float) -> bool:
        """A held, unexpired ticket means another caller is probing this route."""
        if not s["half_open_inflight"]:
            return False
        if now - s["probe_taken_at"] >= self.probe_ttl_s:
            self._release_probe(s)     # Reclaim expired orphan tickets instead of freezing the route.
            return False
        return True

    @staticmethod
    def _release_probe(s: dict) -> None:
        s["half_open_inflight"] = False
        s["probe_taken_at"] = 0.0
        s.pop("probe_owner", None)

    def probe_held(self, pid: str, now: float | None = None) -> bool:
        """Diagnostic: whether this route’s half-open ticket is currently held.

        While a ticket is held, `state()` reports `half_open`. Expose the ticket
        reading to distinguish a live probe from an orphaned ticket.
        """
        now = time.time() if now is None else now
        return self._probe_held(self._state(pid), now)

    def error_rate(self, pid: str, now: float | None = None) -> float:
        now = time.time() if now is None else now
        s = self._state(pid)
        self._trim(s, now)
        if not s["events"]:
            return 0.0
        bad = sum(1 for ts, ok, _ in s["events"] if not ok)
        return bad / len(s["events"])

    def latency_penalty(self, pid: str, now: float | None = None) -> float:
        """Normalize to [0, 1]: p50 latency above five seconds receives full penalty."""
        now = time.time() if now is None else now
        s = self._state(pid)
        self._trim(s, now)
        lat = sorted(l for _, ok, l in s["events"] if ok)
        if not lat:
            return 0.0
        p50 = lat[len(lat) // 2]
        return max(0.0, min(1.0, p50 / 5.0))

    def state(self, pid: str, now: float | None = None) -> str:
        now = time.time() if now is None else now
        s = self._state(pid)
        if s["state"] == OPEN and now >= s["opened_until"]:
            return HALF_OPEN
        return s["state"]

    def probe_due(self, pid: str, now: float | None = None,
                  *, every_s: float = 60.0) -> bool:
        """Is a half-open route at least `every_s` past its cooldown deadline?

        Routing prefers healthy routes and rejects new sessions on half-open routes,
        but breakers close only after successful probes (record_success). Without any traffic,
        a recovered upstream would remain excluded forever.
        Therefore pair new-session avoidance with paced probes, readmitting a due route once.

        Use `opened_until` (the cooldown deadline), not last probe time: in half-open
        it measures how long the route has been due for probing, which is the quantity to pace.
        """
        now = time.time() if now is None else now
        s = self._state(pid)
        if s["state"] == CLOSED:
            return False
        if s["state"] == OPEN and now < s["opened_until"]:
            return False          # Cooldown has not elapsed; no probe can be acquired yet (allow).
        # This must match `state()` exactly: internal state changes only when `allow()` is called, from
        # OPEN to HALF_OPEN, while `state()` is read-only and reports half_open as soon as cooldown expires.
        # Checking only internal state would permanently deny probes to never-revisited routes.
        return (now - s["opened_until"]) >= every_s

    # ------------------------------------------------------------------ Recording

    def _trim(self, s: dict, now: float) -> None:
        while s["events"] and now - s["events"][0][0] > self.window_s:
            s["events"].popleft()

    def record_success(self, pid: str, latency_s: float, now: float | None = None) -> None:
        now = time.time() if now is None else now
        s = self._state(pid)
        s["events"].append((now, True, latency_s))
        s["consecutive"] = 0
        s["state"] = CLOSED
        s["cooldown"] = self.cooldown_s
        s["transient_until"] = 0.0
        self._release_probe(s)
        self._trim(s, now)

    # Upstream Retry-After directly states a recovery deadline; reject only pathological values.
    # Eight days covers observed Codex five-hour/seven-day windows with one day of margin.
    MAX_RETRY_AFTER_S = 8 * 24 * 3600.0

    def open_for_transient(
        self, pid: str, seconds: float, now: float | None = None
    ) -> None:
        """Briefly yield without recording failure, for example a realtime channel’s temporary capacity shedding.

        `transient_until` distinguishes this state from ordinary open breakers: when every candidate briefly yields, Engine
        may wait and rescue rather than incorrectly treating a one-second cooldown as terminal 503. Success, actual failure or ordinary
        `open_for` clears the marker.
        """
        now = time.time() if now is None else now
        secs = max(0.05, float(seconds))
        s = self._state(pid)
        s["state"] = OPEN
        s["opened_until"] = now + secs
        s["transient_until"] = s["opened_until"]
        self._release_probe(s)

    def transiently_open(self, pid: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        s = self._state(pid)
        return s.get("transient_until", 0.0) > now

    def open_for(self, pid: str, seconds: float, now: float | None = None) -> None:
        """Open until an authoritative Retry-After/official reset-at deadline exactly, without exponential backoff.

        This does not replace `record_failure` because their semantics differ: `record_failure` is
        an estimated failure cooldown, corrected by later backoff; `open_for` is an explicit upstream statement of
        recovery time. Feeding it into the estimate would discard known information.

        Observed Codex case on 2026-10-15: five-hour rolling-window exhaustion returned 429 with
        `Retry-After: 3189` (seconds until reset). This route had no quota windows or quota-ban anchor,
        so its breaker honored Retry-After and the next due probe landed after reset,
        starting a fresh five-hour timer. Guessing through capped 900-second backoff instead
        would repeatedly waste requests on 429 before the window reset.
        """
        now = time.time() if now is None else now
        secs = max(1.0, min(float(seconds), self.MAX_RETRY_AFTER_S))
        s = self._state(pid)
        s["state"] = OPEN
        s["opened_until"] = now + secs
        s["transient_until"] = 0.0
        # Leave `s["cooldown"]` unchanged: it is the failure-backoff base, not the upstream recovery deadline.
        # Mixing them would make later half-open failure double an unrelated authoritative duration.
        self._release_probe(s)

    def record_failure(self, pid: str, error_class: str,
                       now: float | None = None, cap_s: float | None = None) -> None:
        """Record one failure.

        `cap_s`: maximum cooldown seconds for this failure; only channels with realtime quota readings should supply it.
        Their next reading is the actual gate; breakers prevent immediate retries. In the 2026-10-28 Google case,
        a five-minute window accumulated 900-second backoff, disabling a fully available route for fifteen minutes.
        Invalid credentials/region blocks are not constrained by `cap_s` because they do not recover spontaneously and need longer cooldown.
        """
        now = time.time() if now is None else now
        s = self._state(pid)
        # Release the probe before classifying whether failure counts: a real request returned,
        # including 400/quota NO_COUNT early exits, and consumed that half-open ticket.
        # Releasing afterward would permanently retain tickets for those errors and report only "breaker half_open".
        self._release_probe(s)
        s["transient_until"] = 0.0
        if error_class in NO_COUNT:
            return          # Invalid request/quota exhaustion are outside breaker responsibility.
        if error_class not in RETRY_CLASSES:
            return
        state_before = s["state"]
        s["events"].append((now, False, 0.0))
        s["consecutive"] += 1
        self._trim(s, now)

        if state_before == HALF_OPEN:
            # Failed probes double backoff rather than resetting to base.
            s["cooldown"] = min(s["cooldown"] * 2, self.max_cooldown_s)
            cooldown = s["cooldown"]
        elif s["consecutive"] >= self.failure_threshold:
            s["cooldown"] = self.cooldown_s
            cooldown = self.cooldown_s
        else:
            return

        if error_class == REGION_BLOCKED:
            # Region blocks require a different egress, not time; prioritize the maximum cooldown.
            cooldown = self.max_cooldown_s
            s["cooldown"] = cooldown
        elif error_class == AUTH:
            # Invalid credentials on ordinary routes need long cooldown. Realtime routes separately refresh/verify credentials,
            # so one token 401 must not disable the entire route for fifteen minutes.
            cooldown = min(self.max_cooldown_s, cap_s) if cap_s is not None else self.max_cooldown_s
            s["cooldown"] = cooldown
        elif cap_s is not None:
            cooldown = min(cooldown, cap_s)
            # Cap accumulated backoff too, or the next doubling starts at 900 and defeats the cap.
            s["cooldown"] = min(s["cooldown"], cap_s)

        s["state"] = OPEN
        s["opened_until"] = now + cooldown

    def health(self, now: float | None = None) -> dict[str, dict]:
        now = time.time() if now is None else now
        out = {}
        for pid in self._st:
            out[pid] = {
                "state": self.state(pid, now),
                "error_rate": round(self.error_rate(pid, now), 4),
                "latency_penalty": round(self.latency_penalty(pid, now), 4),
                "reopen_in_s": round(
                    max(0.0, self._st[pid]["opened_until"] - now), 1
                ),
            }
        return out
