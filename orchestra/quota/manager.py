"""Multi-window quota management.

Hard rules:
  1. Every window must have capacity before admitting a request; the tightest constraint determines health.
  2. Reserve before admission, then settle with upstream usage, preventing concurrent overselling.
  3. Every reading carries source/confidence; official readings override local estimates explicitly, never silently.
  4. Ledger accounting follows the quota owner (`ProviderSpec.ledger_key`), never provider ID:
     multiple protocol routes on one account share one upstream quota.
     Separate ledgers would both underestimate usage (see pool.py module documentation).
     Rule 3 uses the same owner keys for reads and writes; otherwise official values and
     error-derived blocks attach to separate routes and become mutually invisible.
"""
from __future__ import annotations

import time

from ..types import (
    ProviderSpec,
    QuotaSnapshot,
    Usage,
    WindowSpec,
)
from .collectors import HeaderReading, parse_rate_limit_headers
from .ledger import Ledger
from .windows import window_bounds

LEDGER_SOURCE = "local_ledger"
OFFICIAL_SOURCE = "official_api"
ERROR_SOURCE = "error_inference"
# Source label for channels declaring `usage:` when official readings are missing or stale.
# Never fall back to local accounting here: observed local dollars/self-configured limit inverted two weekly/monthly windows
# (official weekly 29%/monthly 86% versus local 98.6%/49.3%); using it as an admission gate caused the incident.
# Missing readings do not constrain this channel; upstream 429/402 still handles real exhaustion (see can_reserve).
UNKNOWN_SOURCE = "official_unavailable"


def _unmetered_note(spec: ProviderSpec) -> str | None:
    """Explain absent quota windows on the dashboard; return None when windows exist.

    Plan and PAYG need different explanations: windowless Plan quota is unmeasured locally
    (Plus may count messages without per-token prices); PAYG genuinely has no quota window.
    """
    if spec.windows:
        return None
    if spec.is_plan:
        return (
            "Unmetered: this channel supplies no quota readings, so the gateway does not protect its quota"
            "(headroom=1.0 means no reading, not sufficient quota)"
        )
    if spec.is_free:
        return "Free channel: no quota windows"
    return "Pay-as-you-go: no quota windows, only the control.payg spending gate"


class QuotaManager:
    def __init__(
        self,
        ledger: Ledger,
        *,
        admit_max_percent: float = 95.0,
        stale_after_s: float = 1800.0,
    ) -> None:
        self.ledger = ledger
        # New-session admission ceiling in percent when official readings exist; see can_reserve.
        self.admit_max_percent = admit_max_percent
        self.stale_after_s = stale_after_s
        self._specs: dict[str, ProviderSpec] = {}
        # Ledger key -> first claiming spec, used only to enforce compatible accounting (see _claim_ledger)
        self._ledger_specs: dict[str, ProviderSpec] = {}
        # (ledger key, window) -> official-value override
        self._official: dict[tuple[str, str], dict] = {}
        # Explicit CPA inventory/observation failures are not fake quota percentages.
        self._official_unavailable: dict[str, str] = {}
        # (ledger key, window) -> (until_ts, source)
        # Use ledger key, not provider ID: upstream blocks accounts rather than protocol endpoints.
        # A route-local block would leave another route accessing the same exhausted quota.
        self._blocked: dict[tuple[str, str], tuple[float, str]] = {}
        # provider -> Latest response-header rate limit, stored separately from Plan quota
        # This value is per route because it comes from that route HTTP response; never merge it.
        self.rate_limits: dict[str, list[HeaderReading]] = {}

    # ------------------------------------------------------------------ Registration

    def register(self, spec: ProviderSpec) -> None:
        self._specs[spec.id] = spec
        self._claim_ledger(spec)
        for w in spec.windows:
            self._official.setdefault((spec.ledger_key, w.name), {})

    def _claim_ledger(self, spec: ProviderSpec) -> None:
        """Claim a ledger key, enforcing one quota owner and accounting convention per key.

        Multiple protocol routes can share a ledger only for the same quota and units:
          · `meter` differences make values dimensionally incompatible, so addition is meaningless;
          · `windows` differences make routes with fewer windows calculate headroom over only those windows,
            misrepresenting account health.
        Both are silent numeric errors, so reject them at registration.
        """
        key = spec.ledger_key
        prev = self._ledger_specs.get(key)
        if prev is None:
            self._ledger_specs[key] = spec
            return
        if prev.id == spec.id:
            return  # Same provider registered again, e.g. reload; comparing it with itself always passes.
        if prev.meter != spec.meter or prev.windows != spec.windows:
            raise ValueError(
                f"Ledger key {key!r} is shared by {prev.id!r} and {spec.id!r} with incompatible accounting: "
                f"meter {prev.meter} vs {spec.meter}; "
                f"windows {[w.name for w in prev.windows]} vs "
                f"{[w.name for w in spec.windows]}"
            )

    def spec(self, provider_id: str) -> ProviderSpec:
        return self._specs[provider_id]

    # ------------------------------------------------------------------ Reading

    def snapshots(self, spec: ProviderSpec, now: float | None = None) -> list[QuotaSnapshot]:
        now = time.time() if now is None else now
        out: list[QuotaSnapshot] = []
        for w in spec.windows:
            out.append(self._snapshot(spec, w, now))
        return out

    def _snapshot(self, spec: ProviderSpec, w: WindowSpec, now: float) -> QuotaSnapshot:
        if spec.usage is not None:
            # For declared official endpoints, only upstream percent determines this window reading;
            # local accounting no longer participates (see UNKNOWN_SOURCE and official.py).
            return self._official_snapshot(spec, w, now)

        start, reset = window_bounds(w, now)
        # Always read/write the ledger key; protocol routes on one account share quota (rule 4 above).
        key = spec.ledger_key
        used = self.ledger.usage(key, start, max(reset, now), now)
        source, confidence = LEDGER_SOURCE, 0.6

        # Official-value override from Anthropic/OpenAI usage APIs or provider reports
        off = self._official.get((key, w.name)) or {}
        if off and off.get("reset_at", 0) > now:
            used = float(off["used"])
            reset = float(off["reset_at"])
            source, confidence = off.get("source", OFFICIAL_SOURCE), float(
                off.get("confidence", 0.95)
            )

        # Error-derived block
        blocked = self._blocked.get((key, w.name))
        if blocked and blocked[0] > now:
            used = max(used, w.limit)
            reset = max(reset, blocked[0])
            source, confidence = blocked[1], 0.7

        # Rolling windows have no future anchor; derive reset only from the earliest entry still in the window.
        # No entries means no reset time: store None rather than now,
        # which would display reset_in=0.0s and misleadingly imply an imminent reset.
        reset_at: float | None = reset
        if w.mode == "rolling" and source == LEDGER_SOURCE:
            oldest = self.ledger.oldest_charge_ts(key, start, max(reset, now), now)
            reset_at = (oldest + w.seconds) if oldest is not None else None

        return QuotaSnapshot(
            # Reading identity is per route for display, but used/remaining belong to its account.
            # Two routes on one account correctly show identical usage.
            provider=spec.id,
            window=w.name,
            limit=w.limit,
            used=used,
            reset_at=reset_at,
            source=source,
            confidence=confidence,
        )

    def _official_snapshot(
        self, spec: ProviderSpec, w: WindowSpec, now: float
    ) -> QuotaSnapshot:
        """Windows with official readings have three cases:

        · Reading present, fresh or stale → `used = percent/100 × limit`、`source=official_api`;
          mark staleness only on the snapshot `stale=True` without changing values or admission. A 30-minute-old
          official percentage still uses upstream accounting and is more reliable than local estimates; refresh runs every five minutes,
          so staleness requires continuing endpoint failure.
        · Reading absent → `source=official_unavailable`、`used=0`(therefore headroom=1.0, without constraint).
          Never fall back to local accounting: that accounting marked go2/go3 draining despite 86% monthly quota remaining,
          pushing traffic to paid fallback. Real exhaustion remains enforced by upstream 429/402.
        """
        off = self._official.get((spec.ledger_key, w.name))
        # Empty registration placeholders contain no observation and cannot claim official usage is 0%.
        if not off:
            return QuotaSnapshot(
                provider=spec.id, window=w.name, limit=w.limit, used=0.0,
                reset_at=None, source=UNKNOWN_SOURCE, confidence=0.0, stale=True,
            )

        fetched_at = float(off.get("fetched_at") or 0.0)
        limit_s = (
            spec.usage.stale_after_s
            if spec.usage and spec.usage.stale_after_s is not None
            else self.stale_after_s
        )
        pct = max(0.0, min(100.0, float(off.get("percent") or 0.0)))
        reset_at = off.get("reset_at")
        if reset_at is not None and float(reset_at) <= now:
            # A past reset time is no reset anchor; prefer None over zero/negative values
            # that readers would interpret as an imminent reset.
            reset_at = None
        return QuotaSnapshot(
            provider=spec.id,
            window=w.name,
            limit=w.limit,
            used=pct / 100.0 * w.limit,
            reset_at=reset_at,
            source=OFFICIAL_SOURCE,
            confidence=0.95,
            official_percent=pct,
            fetched_at=fetched_at or None,
            stale=(now - fetched_at) > limit_s if fetched_at else True,
        )

    def headroom(self, spec: ProviderSpec, now: float | None = None) -> float:
        """Tightest-window remaining ratio: 80% in 5h but 10% weekly means 10%."""
        snaps = self.snapshots(spec, now)
        if not snaps:
            return 1.0
        return min(s.headroom for s in snaps)

    @staticmethod
    def _units(spec: ProviderSpec, estimate_tokens: float) -> float:
        """Estimated tokens → quota units.

        Convert in this one place only. Reservations, admission and fallback settlement without usage
        must all share window.limit units; duplicated conversion would omit a path,
        silently making a channel unusable (see MeterSpec.quote).
        """
        return spec.meter.quote(estimate_tokens)

    def can_reserve(
        self, spec: ProviderSpec, amount: float, now: float | None = None
    ) -> tuple[bool, str]:
        unavailable = self._official_unavailable.get(spec.ledger_key)
        if unavailable is not None:
            return False, unavailable
        if not spec.windows:
            return True, "no-window-configured"
        now = time.time() if now is None else now
        need = self._units(spec, amount)
        for w in spec.windows:
            snap = self._snapshot(spec, w, now)
            if spec.usage is not None:
                # Official channels use upstream percent, never compare `need` ——
                # `need` because it is a local meter-derived dollar estimate, and comparing it with an official denominator
                # reintroduces pricing-tier errors into admission (one cause of the incident).
                if snap.source == UNKNOWN_SOURCE:
                    continue          # Missing reading means unconstrained; see _official_snapshot.
                if snap.official_percent is not None and (
                    snap.official_percent >= self.admit_max_percent
                ):
                    return False, (
                        f"window {w.name} Official usage {snap.official_percent:.0f}% "
                        f"≥ admission ceiling {self.admit_max_percent:.0f}%"
                        f" (source={snap.source}"
                        + (",stale" if snap.stale else "")
                        + ")"
                    )
                continue
            if snap.remaining < need:
                return False, (
                    f"window {w.name} insufficient: remaining={snap.remaining:.4f} "
                    f"< need={need:.4f}(estimated {amount:.0f} token)"
                    f" (source={snap.source})"
                )
        return True, "ok"

    # ------------------------------------------------------------------ Writing

    def reserve(self, spec: ProviderSpec, amount: float, ttl_s: float | None = None) -> str:
        self.ledger.purge_expired()
        # Reserve under the ledger key; settle reads it from the reservation row (see Ledger.settle),
        # so settlement needs no separate key change.
        return self.ledger.reserve(spec.ledger_key, self._units(spec, amount), ttl_s=ttl_s)

    def settle(
        self, rid: str, spec: ProviderSpec, usage: Usage | None, fallback_amount: float
    ) -> float:
        """Settle with actual usage; use the reservation estimate when usage is unavailable.

        Fallback estimates also pass through `_units` so they use the same quota units as amount();
        raw token counts would otherwise overstate no-usage settlement by a factor of 1e6.
        """
        fallback = self._units(spec, fallback_amount)
        if usage is None or usage.total_tokens() == 0:
            amount = fallback
        else:
            amount = spec.meter.amount(usage)
        self.ledger.settle(rid, amount)
        return amount

    def release(self, rid: str) -> None:
        self.ledger.release(rid)

    # ------------------------------------------------------------------ External readings

    def clear_official(self, ledger_key: str) -> None:
        """Replace a whole successful pool snapshot without retaining omitted windows."""
        for key in list(self._official):
            if key[0] == ledger_key:
                del self._official[key]
        self._official_unavailable.pop(ledger_key, None)

    def official_unavailable_reason(self, ledger_key: str) -> str | None:
        """Expose inventory/data unavailability to routing and pool diagnostics."""
        return self._official_unavailable.get(ledger_key)

    def set_official_unavailable(self, ledger_key: str, reason: str) -> None:
        """Block admission on explicit missing inventory/data, without claiming exhaustion."""
        self._official_unavailable[ledger_key] = reason

    def note_official(
        self,
        ledger_key: str,
        window: str,
        limit: float,
        used: float,
        reset_at: float | None,
        source: str = OFFICIAL_SOURCE,
        confidence: float = 0.95,
        percent: float | None = None,
        fetched_at: float | None = None,
    ) -> None:
        """Inject official values. The first parameter is ledger key (`spec.ledger_key`), not provider ID:
        upstream quota belongs to the account regardless of which route obtained it.

        `percent` is the upstream percentage as reported (Optional Go `/v1/usage` provides only this).
        Channels declaring `usage:` use `_official_snapshot` which accepts only `percent`;
        `limit/used` ; those two parameters are legacy injection for channels without `usage:` and their test fixtures.
        """
        self._official[(ledger_key, window)] = {
            "limit": limit,
            "used": used,
            "reset_at": reset_at,
            "source": source,
            "confidence": confidence,
            "percent": percent,
            "fetched_at": time.time() if fetched_at is None else fetched_at,
        }

    def note_exhausted(
        self, ledger_key: str, window: str, until_ts: float,
        source: str = ERROR_SOURCE,
    ) -> None:
        """Record exhausted windows against the account, not the protocol route."""
        cur = self._blocked.get((ledger_key, window))
        if cur is None or until_ts > cur[0]:
            self._blocked[(ledger_key, window)] = (until_ts, source)

    def clear_block(self, ledger_key: str, window: str) -> None:
        self._blocked.pop((ledger_key, window), None)

    def apply_headers(self, spec: ProviderSpec, headers: dict[str, str]) -> list[HeaderReading]:
        """Record rate-limit readings.

        These are per-minute request/token rate limits, not Plan 5h/weekly/monthly quotas;
        keep them separate in rate_limits instead of writing them into Plan windows.
        """
        reads = parse_rate_limit_headers(headers)
        if reads:
            self.rate_limits[spec.id] = reads
        return reads

    def dashboard(self, now: float | None = None) -> dict:
        """Machine-calculated quota dashboard, the readout endpoint for initial quota detection.

        Never round these monetary fields here. Window units follow the configured meter,
        and real prices yield dollars with per-call costs around 1e-5–1e-3.
        With `round(x, 3)` all values display as `0.0` and remaining quota stays at 100%,
        until it suddenly drops. A dashboard permanently full until a sudden drop
        is not useful. Human-facing CLI formatting may round; machine readings must not.
        """
        now = time.time() if now is None else now
        out: dict[str, dict] = {}
        for pid, spec in sorted(self._specs.items()):
            snaps = self.snapshots(spec, now)
            out[pid] = {
                "billing": spec.billing,
                "cache_domain": spec.cache_domain,
                "headroom": self.headroom(spec, now),
                # ⚠️ `metered=False` must be displayed: windowless channels
                # (typically CPA/Plus, whose upstream counts messages without per-token prices, preventing local
                # quota windows) always have headroom=1.0, numerically identical to sufficient quota.
                # Without this marker, readers would mistake missing readings for available quota.
                "metered": bool(spec.windows),
                "note": _unmetered_note(spec),
                "windows": [
                    {
                        "window": s.window,
                        "limit": s.limit,
                        "used": s.used,
                        "remaining": s.remaining,
                        "headroom": s.headroom,
                        # None means no reset anchor now, e.g. an empty rolling window, never zero.
                        "reset_in_s": (
                            None if s.reset_at is None
                            else round(max(0.0, s.reset_at - now), 1)
                        ),
                        "source": s.source,
                        "confidence": s.confidence,
                        # Upstream percentage verbatim, never a percentage derived from used/limit.
                        # None with source=official_unavailable means no official reading currently exists.
                        "official_percent": s.official_percent,
                        "fetched_at": s.fetched_at,
                        "fetched_age_s": (
                            None if s.fetched_at is None else round(now - s.fetched_at, 1)
                        ),
                        "stale": s.stale,
                    }
                    for s in snaps
                ],
                "rate_limits": [
                    {
                        "bucket": r.bucket,
                        "limit": r.limit,
                        "remaining": r.remaining,
                        "reset_after_s": r.reset_after_s,
                    }
                    for r in self.rate_limits.get(pid, [])
                ],
            }
        return out
