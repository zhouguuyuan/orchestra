"""Window boundary calculations.

Distinguish two accounting bases or a percentage used is meaningless:
  rolling starts at now-seconds and slides on each request, with no future reset anchor;
             QuotaManager._snapshot derives reset_at from the oldest ledger entry
             or None when the window has no charges.
  fixed aligns to natural local-time boundaries, Monday midnight or month-start midnight.

Rolling elapsed is always 1.0 and excluded from quota pacing, which only makes sense for fixed windows;
otherwise every Plan would appear perpetually underused.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from ..types import WindowSpec


def window_bounds(spec: WindowSpec, now: float) -> tuple[float, float]:
    """Return (start, reset_at).

    Rolling returns (now-seconds, now); end is now and actual reset must come from the ledger.
    """
    if spec.mode == "rolling":
        return now - spec.seconds, now
    return _fixed_bounds(spec, now)


def _fixed_bounds(spec: WindowSpec, now: float) -> tuple[float, float]:
    dt = datetime.fromtimestamp(now)
    if spec.seconds <= 86400:
        # Intraday fixed windows align seconds from local midnight.
        day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        idx = int((dt - day).total_seconds() // spec.seconds)
        start = day + timedelta(seconds=idx * spec.seconds)
    elif spec.seconds <= 7 * 86400 + 1:
        # Weekly windows start Monday.
        day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        start = day - timedelta(days=day.weekday())
    else:
        # Monthly windows start on the first.
        start = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), (start + timedelta(seconds=spec.seconds)).timestamp()


def elapsed_fraction(spec: WindowSpec, now: float) -> float:
    """Elapsed fraction: defined only for fixed windows; rolling always returns 1.0."""
    if spec.mode == "rolling":
        return 1.0
    start, reset = _fixed_bounds(spec, now)
    span = reset - start
    if span <= 0:
        return 1.0
    return max(0.0, min(1.0, (now - start) / span))
