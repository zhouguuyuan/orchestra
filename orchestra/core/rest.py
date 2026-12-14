"""Upstream failure to Rest: deadline, reason and scope.

Following magpie, failures are expiring states rather than booleans:
an account stays out of candidates until usable again. This is the Python counterpart.

Error classification belongs exclusively to `quota.collectors.classify_error`, the existing implementation;
this module only converts classification, headers and body into cooldown duration and scope.
Duplicate classifiers would interpret the same429 differently based on subtle keyword differences.

Scope determines what enters cooldown:
  provider -- this route/key, for authentication, exhausted quota or rate limits
  model -- only the named model, for retirement or renaming
  request -- an invalid request independent of provider; no cooldown
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from ..quota.collectors import (
    AUTH,
    CAPACITY_SHED,
    INVALID_REQUEST,
    MODEL_UNAVAILABLE,
    QUOTA_EXHAUSTED,
    RATE_LIMIT,
    REGION_BLOCKED,
    SERVER_ERROR,
    TIMEOUT,
    classify_error,
    parse_duration,
    retry_after_from_text,
)

Scope = Literal["provider", "model", "request"]

# Keep fallback cooldown short without upstream readings: another request often starts the next quota window,
# so longer blocking delays recovery. See router.QUOTA_BLIND_COOLDOWN_S for the same rationale.
DEFAULT_COOLDOWN_S: dict[str, float] = {
    RATE_LIMIT: 60.0,
    CAPACITY_SHED: 1.0,
    QUOTA_EXHAUSTED: 600.0,
    SERVER_ERROR: 30.0,
    TIMEOUT: 30.0,
    AUTH: 3600.0,
    REGION_BLOCKED: 3600.0,
    MODEL_UNAVAILABLE: 3600.0,
}

# These classes must not enter cooldown. Another route may still handle the invalid request,
# as explained in collectors.FATAL_CLIENT, but penalizing this route is incorrect.
_NO_REST = frozenset({INVALID_REQUEST})


@dataclass(frozen=True)
class Rest:
    kind: str
    until: float
    why: str
    scope: Scope = "provider"
    # Authoritative upstream reset epoch; None means locally estimated duration.
    reset_at: float | None = None

    def expired(self, now: float | None = None) -> bool:
        return (time.time() if now is None else now) >= self.until

    def remaining(self, now: float | None = None) -> float:
        return max(0.0, self.until - (time.time() if now is None else now))


def retry_after_seconds(headers: Mapping[str, str] | Any, now: float | None = None) -> float | None:
    """Read retry delay from standard headers, then vendor-specific headers."""
    now = time.time() if now is None else now
    for name in (
        "retry-after",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
        "anthropic-ratelimit-requests-reset",
        "anthropic-ratelimit-tokens-reset",
    ):
        try:
            raw = headers.get(name)
        except AttributeError:
            return None
        if not raw:
            continue
        secs = parse_duration(str(raw))
        if secs is None:
            # parse_duration cannot parse HTTP-date Retry-After values, RFC7231.
            try:
                from email.utils import parsedate_to_datetime

                dt = parsedate_to_datetime(str(raw))
                secs = max(0.0, dt.timestamp() - now)
            except (TypeError, ValueError):
                secs = None
        if secs is not None and math.isfinite(secs):
            return max(0.0, secs)
    return None


def rest_for(
    status: int,
    *,
    headers: Mapping[str, str] | Any = (),
    body: Any = None,
    text: str = "",
    now: float | None = None,
    scope: Scope = "provider",
) -> Rest | None:
    """Convert a failure into `Rest`; return None when cooldown is inappropriate."""
    now = time.time() if now is None else now
    kind = classify_error(status, body, text)
    if kind in _NO_REST:
        return None

    # Prefer upstream reset countdowns in response bodies over local estimates.
    secs = retry_after_seconds(headers, now)
    if secs is None:
        secs = retry_after_from_text(text)
    if secs is not None and not math.isfinite(secs):
        secs = None
    reset_at = None if secs is None else now + secs
    if secs is None:
        secs = DEFAULT_COOLDOWN_S.get(kind, 30.0)

    if kind == MODEL_UNAVAILABLE:
        scope = "model"

    return Rest(
        kind=kind,
        until=now + secs,
        why=f"{status} {kind}",
        scope=scope,
        reset_at=reset_at,
    )
