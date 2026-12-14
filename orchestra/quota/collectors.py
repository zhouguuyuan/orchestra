"""Quota reading collection and error classification.

Priority (high -> low):
    official quota API  >  response headers  >  local ledger  >  inferred from 429/errors
Confidence drops in that order, and **every reading must carry source and confidence**, otherwise downstream
treats a "local estimate" as an "official exact value".
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from math import isfinite
from typing import Any, Mapping

# --------------------------------------------------------------------------- error classification

OK = "ok"
INVALID_REQUEST = "invalid_request"      # 400 the request itself is wrong -> do not switch
AUTH = "auth"                            # 401/403 -> bad credentials -> disable + alert
REGION_BLOCKED = "region_blocked"        # 403 egress region unsupported -> changing keys does not help, the egress must change
RATE_LIMIT = "rate_limit"                # 429 RPM/TPM -> cooldown -> can switch
CAPACITY_SHED = "capacity_shed"          # live quota has headroom but upstream sheds load -> yield briefly, do not re-hit within this request
QUOTA_EXHAUSTED = "quota_exhausted"      # 429/402 plan quota exhausted -> wait for reset
SERVER_ERROR = "server_error"            # 5xx -> retry/switch
MODEL_UNAVAILABLE = "model_unavailable"  # 400 "model does not exist/unavailable" -> this channel is misconfigured, switch to the next
# 200 but max_tokens was entirely eaten by thinking, with no visible text. **Not a channel fault**:
# a different max_tokens produces output, and counting it toward the breaker would let small-token requests push a healthy leg into cooldown.
EMPTY_TEXT = "empty_text"
TIMEOUT = "timeout"
UNKNOWN = "unknown"

# By default there is **no** fatal class: the upstream model/protocol is chosen by the **gateway itself**, so a request
# rejected by one provider and accepted by another is normal (measured 2026-10-24: DeepSeek official returned
# 400 for one Claude Code request while the same request via Google returned 200). If classified fatal, the client gets the 400 directly and the later candidates
# are never called, which for a client that **depends on this gateway** means an immediate outage.
# => a 400 also switches legs first; when every leg returns 400 the client still gets that one upstream message verbatim, just after a few more round trips.
# Protocol mismatch (`_Fatal` is raised directly, without classification) remains fatal: no one else would do better.
FATAL_CLIENT: frozenset[str] = frozenset()
# Switching provider may fix it => exclude it for this request and try the next one
RETRYABLE = frozenset({
    SERVER_ERROR, TIMEOUT, RATE_LIMIT, CAPACITY_SHED, QUOTA_EXHAUSTED, AUTH, REGION_BLOCKED,
    MODEL_UNAVAILABLE, UNKNOWN,
})
# What the circuit breaker must not count: a wrong request itself, and quota exhaustion (the latter is handled by QuotaManager; counting twice would double-penalize)
NO_COUNT = frozenset({INVALID_REQUEST, QUOTA_EXHAUSTED, EMPTY_TEXT})

_QUOTA_HINTS = (
    "insufficient_quota",
    "quota exceeded",
    "quota_exceeded",
    "credit balance is too low",
    "exceeded your current quota",
    "billing",
    "spend limit",
    "usage limit",
    "plan limit",
    # Google's quota exhaustion uses **a different phrase**, and is often wrapped in a 400:
    #   measured (2026-10-24, local Antigravity proxy):
    #   {"error":{"type":"invalid_request_error","message":
    #     "400 RESOURCE_EXHAUSTED: You have exhausted your capacity on gemini-3.
    #      Quota will reset after 1h59m59s."}}
    # Not recognizing it => classified INVALID_REQUEST (non-retryable) => **the whole fallback chain breaks on the spot**,
    # and the request goes back to the client with the upstream 400 instead of sinking to the next tier.
    "resource_exhausted",
    "exhausted your capacity",
    "quota will reset",
    # Google's **explicit quota-exhausted statement** in a 429 (not RPM jitter):
    #   measured (2026-11-08 21:04, production antigravity_opus):
    #   429 {"error":{"message":"Resource has been exhausted (e.g. check quota)."}}
    # Not recognizing it would classify it as RATE_LIMIT => treated only as transient load shedding, so this exhausted leg is never blocked.
    # For `live_readout` channels on_error already caps the block at 600s, so there is no long-term false blocking.
    "resource has been exhausted",
    "check quota",
    # Antigravity's **personal quota** exhaustion wording (with an explicit reset countdown):
    #   measured (2026-11-08 21:21, production antigravity_opus):
    #   429 "Individual quota reached. Please upgrade your subscription to increase
    #        your limits. Resets in 2h29m36s."
    # Not recognizing it => RATE_LIMIT => treated as transient jitter, and this exhausted leg is hit again every minute.
    "individual quota",
    "quota reached",
)

# Signature strings for "this channel does not have this model". Criterion: the model name was chosen by the **gateway config** from the candidate set,
# and the client never wrote it => this kind of 400 is not a wrong client request but a channel config problem / upstream removal.
_MODEL_HINTS = (
    "model is unavailable",
    "requested model is unavailable",
    "model is not available",
    "model not found",
    "model_not_found",
    "does not support this protocol",
    # Wording the upstream uses when a model is **taken offline/renamed** (not "this channel does not have this model", but
    # "this name no longer means this"). Measured 2026-10-28, local OpenCode Go:
    #   410 {"error":{"type":"api_error","message":"Model deepseek-flash has been
    #        deprecated. Use deepseek-v4.1-flash instead."}}
    # The cost of classifying as UNKNOWN has been measured: UNKNOWN is in RETRYABLE but not in NO_COUNT =>
    # **every hit records a breaker failure**; after three, the whole Go leg enters cooldown 30s -> doubling,
    # so "tier 3 still has quota yet is never actually used", and traffic drops straight to tier 4's PAYG.
    # Its handling is exactly the same as "model removed": switch to the next channel, never a cooldown.
    # Only recognize the subject "model": a bare `deprecated` would also swallow **request-side** 400s such as "parameter X is deprecated",
    #    so a healthy leg would be counted as "model removed" and penalized one by one.
    "has been deprecated",
    "has been retired",
    "model has been decommissioned",
)

# **Signature strings** for region blocks. They must be recognized separately: it is a 403 like "bad credentials", yet the handling is the exact opposite --
# changing keys, checking balance and retrying are **all useless**; the only switch is the **egress region**.
# Measured (2026-10-06, local) openai_official via proxy returned:
#   {"error":{"code":"unsupported_country_region_territory",
#             "message":"Country, region, or territory not supported",
#             "type":"request_forbidden"}}
# The cost of classifying as AUTH has been measured: the signal operators read becomes "check the key / check the balance",
# the troubleshooting direction is entirely reversed -- and the two readings **impersonate each other** (the same 403).
_REGION_HINTS = (
    "unsupported_country_region_territory",
    "country, region, or territory not supported",
    "unsupported_country",
    # Google likewise wraps "region not supported" in a **400** (not a 403):
    #   measured (2026-10-24, local Antigravity proxy, gemini-* models):
    #   {"code":400,"message":"User location is not supported for the API use.",
    #    "status":"FAILED_PRECONDITION"}
    # Not recognizing it => INVALID_REQUEST => returned straight to the client, and the troubleshooting direction becomes "check the request body".
    "user location is not supported",
    "location is not supported for the api use",
)


def classify_error(status: int, body: Any = None, message: str = "") -> str:
    """Classify an upstream error into one class.

    WARNING: 429 must be split into two kinds: RPM/TPM throttling is **temporary**, while plan quota exhaustion **must wait for reset**.
    Conflating them makes the gateway retry frantically when quota is exhausted.
    """
    text = (message or "").lower()
    if isinstance(body, Mapping):
        err = body.get("error")
        if isinstance(err, Mapping):
            text += " " + str(err.get("type", "")).lower()
            text += " " + str(err.get("code", "")).lower()
            text += " " + str(err.get("message", "")).lower()
        text += " " + str(body.get("status", "")).lower()

    if status == 200:
        return OK
    if status == 403 and any(h in text for h in _REGION_HINTS):
        # Placed before AUTH: also a 403, but "changing keys" cannot rescue a region block
        return REGION_BLOCKED
    if status in (401, 403):
        return AUTH
    # 410 Gone = the upstream **permanently removed** this resource. This repo only sees it in this position (model removal),
    # so it takes the same branch as 400/404/422: split by keyword, and it must not fall through to the final UNKNOWN --
    # UNKNOWN is counted by the breaker and turns "wrong model name in config" into "this leg is broken".
    if status in (400, 404, 410, 422):
        # A 400 may also mean "insufficient balance", "region block" or "channel model misconfigured"; a keyword layer covers it.
        # The region check must come first: its handling is "switch channel", for the same reason as the 403 branch.
        if any(h in text for h in _REGION_HINTS):
            return REGION_BLOCKED
        if any(h in text for h in _QUOTA_HINTS):
            return QUOTA_EXHAUSTED
        if any(h in text for h in _MODEL_HINTS):
            # The upstream model name is **chosen by this repo's config**, not by the client => "model unavailable" is
            # a channel-side config/removal problem, and the next channel may work.
            # The cost of classifying as INVALID_REQUEST (non-retryable) has been measured (2026-10-24):
            #    after Go's fallback leg `deepseekv4.1flashfree` went offline, the whole session directly received
            #    400 "Upstream request failed: Model is unavailable.".
            return MODEL_UNAVAILABLE
        return INVALID_REQUEST
    if status == 402:
        return QUOTA_EXHAUSTED
    if status == 429:
        if any(h in text for h in _QUOTA_HINTS):
            return QUOTA_EXHAUSTED
        return RATE_LIMIT
    if 500 <= status < 600:
        return SERVER_ERROR
    return UNKNOWN


# --------------------------------------------------------------------------- header parsing

_DUR_RE = re.compile(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?$")


def parse_duration(value: str | None) -> float | None:
    """Parse '1s' / '6m0s' / '1h2m3s' / '120' / ISO8601 into seconds."""
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None
    try:
        seconds = float(v)
    except ValueError:
        pass
    else:
        return seconds if isfinite(seconds) else None
    if v.endswith("Z") or "T" in v:  # ISO8601
        from datetime import datetime

        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            seconds = dt.timestamp() - __import__("time").time()
            return max(0.0, seconds) if isfinite(seconds) else None
        except (ValueError, OverflowError, OSError):
            return None
    m = _DUR_RE.match(v)
    if m and any(m.groups()):
        h, mi, s = (float(g) if g else 0.0 for g in m.groups())
        seconds = h * 3600 + mi * 60 + s
        return seconds if isfinite(seconds) else None
    return None


_RESET_RE = re.compile(r"reset\s+(?:after|in)\s+((?:\d+(?:\.\d+)?[hms])+)", re.IGNORECASE)


def retry_after_from_text(text: str) -> float | None:
    """Extract "how long until reset" from an error body.

    Some upstreams write the reset time only in the message, **without a Retry-After header**
    (measured 2026-10-24: 'Quota will reset after 1h59m59s.').
    Without it we can only use the 1-hour fallback cooldown, shorter than the real window => the same 400 is hit needlessly every hour.
    """
    if not text:
        return None
    m = _RESET_RE.search(text)
    return parse_duration(m.group(1)) if m else None


@dataclass(frozen=True)
class HeaderReading:
    """A group of rate-limit readings from one response (generic shape; both vendors fit into it)."""

    bucket: str          # requests | tokens | input_tokens | output_tokens
    limit: float
    remaining: float
    reset_after_s: float | None
    source: str = "response_header"
    confidence: float = 1.0


_PREFIXES = ("x-ratelimit", "anthropic-ratelimit")


def parse_rate_limit_headers(headers: Mapping[str, str]) -> list[HeaderReading]:
    """Parse both vendors' official rate-limit response headers.

    Shaped like:
        x-ratelimit-limit-tokens / -remaining-tokens / -reset-tokens
        anthropic-ratelimit-tokens-limit / -remaining / -reset
    WARNING: these are **rate limits**, not the plan's 5h/weekly/monthly quota; the two must not impersonate each other.
    """
    low = {k.lower(): v for k, v in headers.items()}
    found: dict[str, dict[str, Any]] = {}

    for key, value in low.items():
        base = None
        for p in _PREFIXES:
            if key.startswith(p + "-"):
                base = key[len(p) + 1:]
                break
        if base is None:
            continue
        # Two word orders: tokens-limit / limit-tokens
        m = re.match(r"^(.*?)-(limit|remaining|reset)$", base)
        if m:
            bucket, field = m.group(1), m.group(2)
        else:
            m = re.match(r"^(limit|remaining|reset)-(.*)$", base)
            if not m:
                continue
            field, bucket = m.group(1), m.group(2)
        found.setdefault(bucket, {})[field] = value

    out: list[HeaderReading] = []
    for bucket, fields in sorted(found.items()):
        if "limit" not in fields or "remaining" not in fields:
            continue
        try:
            limit = float(fields["limit"])
            remaining = float(fields["remaining"])
        except (TypeError, ValueError, OverflowError):
            continue
        if not isfinite(limit) or not isfinite(remaining):
            continue
        out.append(
            HeaderReading(
                bucket=bucket,
                limit=limit,
                remaining=remaining,
                reset_after_s=parse_duration(fields.get("reset")),
            )
        )
    return out


def header_usage(headers: Mapping[str, str]) -> dict[str, int]:
    """Take the **actual consumption of this request** from the response (used for settle).

    The two vendors use different field names; normalize them here.
    """
    low = {k.lower(): v for k, v in headers.items()}
    out: dict[str, int] = {}

    def pick(*names: str) -> int | None:
        for n in names:
            if n in low:
                try:
                    return int(float(low[n]))
                except (TypeError, ValueError, OverflowError):
                    pass
        return None

    for slot, names in (
        ("input_tokens", ("anthropic-input-tokens", "x-input-tokens")),
        ("output_tokens", ("anthropic-output-tokens", "x-output-tokens")),
        ("cache_read_tokens", ("anthropic-cache-read-input-tokens",)),
        ("cache_write_tokens", ("anthropic-cache-creation-input-tokens",)),
    ):
        v = pick(*names)
        if v is not None:
            out[slot] = v
    return out
