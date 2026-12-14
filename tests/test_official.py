"""Official quota collection and official-first criteria.

These samples are measured, not fabricated: `MEASURED_*` the two sections are historical 2026-10-09 local responses from
`GET https://opencode.ai/zen/go/v1/usage` alongside simultaneous local-ledger readings.
Their directions differ: official weekly<monthly, local weekly>monthly),
This demonstrates why local dollars cannot reconstruct official percent and motivates this module.
"""
from __future__ import annotations

import time
from copy import deepcopy
from dataclasses import replace

import httpx
import pytest

from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import OFFICIAL_SOURCE, UNKNOWN_SOURCE, QuotaManager
from orchestra.quota.official import (
    OfficialUsageError,
    fetch_cpa_management_usage,
    fetch_usage,
    parse_antigravity_limits,
    parse_cpa_management_payload,
    parse_usage_payload,
)
from orchestra.types import (
    MeterSpec,
    ProviderSpec,
    UsageEndpointSpec,
    WindowSpec,
    parse_moment,
)

# Original three-account measurement: 2026-10-09 20:34 local CST, 12:34Z.
MEASURED_PAYLOAD = {
    "usage": {
        "rolling": {"status": "ok", "percent": 0, "resetsAt": "2026-10-09T17:34:37.498Z"},
        "weekly": {"status": "ok", "percent": 29, "resetsAt": "2026-10-12T00:00:00.000Z"},
        "monthly": {"status": "ok", "percent": 86, "resetsAt": "2026-10-23T07:31:47.000Z"},
    }
}
# Simultaneous local-ledger results for the same windows point opposite to official readings.
MEASURED_LOCAL = {"weekly_percent": 98.6, "monthly_percent": 49.3}

GO_WINDOWS = (
    WindowSpec("5h", 18000, 6.0, "rolling"),
    WindowSpec("7d", 604800, 15.0, "fixed"),
    WindowSpec("30d", 2592000, 30.0, "fixed"),
)
GO_USAGE = UsageEndpointSpec(
    path="/v1/usage",
    auth="bearer",
    window_map={"rolling": "5h", "weekly": "7d", "monthly": "30d"},
)
GO_METER = MeterSpec(input=3.0e-7, output=1.2e-6, cache_read=6.0e-9, cache_write=1.2e-8)


def go_spec(**over):
    base = dict(
        id="go__a", adapter="anthropic", base_url="https://opencode.ai/zen/go",
        api_key_env="GO_KEY", cache_domain="go_a", billing="plan",
        windows=GO_WINDOWS, meter=GO_METER, usage=GO_USAGE, quota_key="a",
    )
    base.update(over)
    return ProviderSpec(**base)


def manager() -> QuotaManager:
    return QuotaManager(Ledger(":memory:"), admit_max_percent=95.0)


def inject(qm: QuotaManager, spec: ProviderSpec, payload: dict, *, now: float | None = None) -> None:
    """Inject official responses through the same `engine.refresh_official_quota` path."""
    now = time.time() if now is None else now
    for up_name, win in parse_usage_payload(payload, now=now).items():
        local = spec.usage.mapped(up_name)
        limit = next(w.limit for w in spec.windows if w.name == local)
        qm.note_official(
            spec.ledger_key, local, limit=limit,
            used=win.used_fraction * limit, reset_at=win.reset_at,
            percent=win.percent, fetched_at=now,
        )


# --------------------------------------------------------------------------- Parsing

CPA_PAYLOAD = {
    "files": [{
        "quota": {
            "observed_at": "2026-10-15T03:16:24+08:00",
            "signals": {
                "X-Codex-Primary-Used-Percent": "1",
                "X-Codex-Primary-Reset-At": "1792023277",
                "X-Codex-Primary-Window-Minutes": "300",
                "X-Codex-Secondary-Used-Percent": "52",
                "X-Codex-Secondary-Reset-At": "1792477188",
                "X-Codex-Secondary-Window-Minutes": "10080",
            },
        },
    }],
}


def test_parse_cpa_management_reads_five_hour_and_week_quota_signals():
    # ⚠️ `now` Explicit now is required: fixture reset-at timestamps are fixed absolute values, and the parser applies
    # reset-at passed -> zero percent for that window, tested above.
    # Omitting now makes this permanently fail after 2026-10-15 03:34, indistinguishable from a broken parser.
    # A permanently failing assertion gives no signal; 1.792e9 precedes both resets.
    windows = parse_cpa_management_payload(CPA_PAYLOAD, now=1_792_000_000.0)
    assert windows["primary"].percent == 1
    assert windows["secondary"].percent == 52
    assert windows["primary"].reset_at == pytest.approx(1792023277)
    assert windows["secondary"].reset_at == pytest.approx(1792477188)
    from datetime import datetime
    assert windows["primary"].observed_at == pytest.approx(
        datetime.fromisoformat("2026-10-15T03:16:24+08:00").timestamp()
    )


def test_cpa_expired_five_hour_reset_allows_the_next_first_use():
    """After reset-at passes, cached CPA 100% must not block the first call in the new 5h window."""
    payload = {"files": [{"quota": {
        "observed_at": "2026-10-15T03:16:24+08:00",
        "signals": {
            "X-Codex-Primary-Used-Percent": "100",
            "X-Codex-Primary-Reset-At": "1000",
            "X-Codex-Secondary-Used-Percent": "55",
            "X-Codex-Secondary-Reset-At": "2000",
        },
    }}]}
    windows = parse_cpa_management_payload(payload, now=1500)
    assert windows["primary"].percent == 0
    assert windows["primary"].reset_at is None
    assert windows["secondary"].percent == 55
    assert windows["secondary"].reset_at == 2000


def test_cpa_multi_account_weekly_uses_the_account_with_most_headroom():
    """CPA rotates accounts: a full Plus 7d window must not block empty Prolite 7d; exhaustion requires all full."""
    from datetime import datetime

    plus_observed_at = "2026-10-15T03:16:24+08:00"
    prolite_observed_at = "2026-10-15T03:17:24+08:00"

    def auth_file(name: str, observed_at: str, used: int, reset_at: int) -> dict:
        return {
            "name": name,
            "quota": {
                "observed_at": observed_at,
                "signals": {
                    "X-Codex-Secondary-Used-Percent": str(used),
                    "X-Codex-Secondary-Reset-At": str(reset_at),
                },
            },
        }

    # Both reset times are future so legitimate expiry-zeroing cannot alter 100%.
    now = 1_792_000_000.0
    payload = {"files": [
        auth_file("plus", plus_observed_at, 100, 1792023277),
        auth_file("prolite", prolite_observed_at, 0, 1792477188),
    ]}
    available = parse_cpa_management_payload(payload, now=now)["secondary"]
    assert available.percent == 0.0, "Prolite 7d remains empty, so CPA can rotate to it"
    assert available.reset_at == pytest.approx(1792477188), "Retain the selected account’s own reset-at"
    assert available.observed_at == pytest.approx(
        datetime.fromisoformat(prolite_observed_at).timestamp()
    )

    for file in payload["files"]:
        file["quota"]["signals"]["X-Codex-Secondary-Used-Percent"] = "100"
    exhausted = parse_cpa_management_payload(payload, now=now)["secondary"]
    assert exhausted.percent == 100.0, "Still block when every account is full"
    assert exhausted.reset_at is not None


def test_cpa_quota_parser_rejects_cached_data_without_observation_time():
    payload = {"files": [{"quota": {"signals": {
        "X-Codex-Primary-Used-Percent": "1",
    }}}]}
    with pytest.raises(OfficialUsageError, match="observed_at"):
        parse_cpa_management_payload(payload)


def test_cpa_management_fetch_uses_management_bearer_and_only_gets_cached_state():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"] = req.method
        seen["path"] = req.url.path
        seen["authorization"] = req.headers.get("authorization")
        return httpx.Response(200, json=CPA_PAYLOAD)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    import asyncio

    # ⚠️ `now` Explicit now is required for the same reason: reset-at values are fixed absolute fixture timestamps
    # (secondary = 2026-10-20 14:19); reading expired windows as zero is correct.
    # Without now this permanently fails after 2026-10-20, indistinguishable from parser failure.
    read = asyncio.run(fetch_cpa_management_usage(
        client, base_url="http://cpa", api_key="management-test-key",
        path="/v0/management/auth-files", now=1_792_000_000.0,
    ))
    assert seen == {
        "method": "GET",
        "path": "/v0/management/auth-files",
        "authorization": "Bearer management-test-key",
    }
    assert read.windows["secondary"].percent == 52
    assert read.windows["secondary"].observed_at is not None

def test_parse_reads_the_measured_shape():
    w = parse_usage_payload(MEASURED_PAYLOAD)
    assert set(w) == {"rolling", "weekly", "monthly"}
    assert (w["rolling"].percent, w["weekly"].percent, w["monthly"].percent) == (0, 29, 86)
    assert w["weekly"].status == "ok"
    assert w["weekly"].headroom == pytest.approx(0.71)


def test_zero_percent_drops_the_projected_reset():
    """`percent=0` resetsAt is a projection, not an anchor: two measured responses were
    `17:34:12.748Z` / `17:34:18.186Z`(each shifts with request time: now + 5h).
    Storing it as an anchor would move the dashboard window on every refresh."""
    import datetime

    w = parse_usage_payload(MEASURED_PAYLOAD)
    assert w["rolling"].reset_at is None
    # Derive expected epoch from the sample ISO literal; do not handwrite it, as a prior typo showed.
    assert w["weekly"].reset_at == pytest.approx(
        datetime.datetime.fromisoformat("2026-10-12T00:00:00+00:00").timestamp()
    )
    assert w["monthly"].reset_at == pytest.approx(
        datetime.datetime.fromisoformat("2026-10-23T07:31:47+00:00").timestamp()
    )


def test_parse_tolerates_shape_aliases():
    """Upstream changed its wrapper shape once, including or omitting `usage`、`percent` the alias; accept compatible inputs and emit strict output."""
    plain = parse_usage_payload({"weekly": {"utilization": "12.5%", "reset_at": 1791734400}})
    assert plain["weekly"].percent == 12.5
    assert plain["weekly"].reset_at == pytest.approx(1791734400.0)


def test_parse_rejects_a_payload_with_no_windows():
    with pytest.raises(OfficialUsageError) as e:
        parse_usage_payload({"usage": {"note": "hello"}})
    assert e.value.kind == "shape"


def test_cloudflare_403_is_not_mistaken_for_no_subscription():
    """Two HTTP 403 cases need opposite remedies: missing UA changes our headers; no subscription changes accounts.
    Merging them misdirects diagnosis, like the earlier region_blocked classification incident."""

    def handler(req: httpx.Request) -> httpx.Response:
        if "user-agent" not in {k.lower() for k in req.headers}:
            return httpx.Response(403, text="error code: 1010")
        return httpx.Response(403, json={"error": "no subscription"})

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    import asyncio

    with pytest.raises(OfficialUsageError) as e:
        asyncio.run(fetch_usage(c, base_url="https://x/zen/go", api_key="k",
                                headers={}, timeout_s=1))
    # DEFAULT_UA is always sent, so a remaining 403 means no subscription, not missing UA.
    assert e.value.kind == "no_subscription"


# --------------------------------------------------------------------------- Criteria

def test_headroom_is_one_minus_official_percent_and_ignores_limit_and_meter():
    """Core invariant and negative control:

    `headroom` must equal `1 - percent` and must not change when limit or meter changes.
    Before the fix, headroom=1-local dollars/configured limit changed with limits
    or pricing. This negative control makes official-first behavior observable rather than a comment.
    """
    now = time.time()
    for limit, meter in ((15.0, GO_METER), (999.0, GO_METER),
                         (15.0, MeterSpec(input=9.9, output=9.9))):
        spec = go_spec(windows=(
            WindowSpec("5h", 18000, limit / 2.5, "rolling"),
            WindowSpec("7d", 604800, limit, "fixed"),
            WindowSpec("30d", 2592000, limit * 2, "fixed"),
        ), meter=meter)
        qm = manager()
        inject(qm, spec, MEASURED_PAYLOAD, now=now)
        snaps = {s.window: s for s in qm.snapshots(spec, now)}
        assert snaps["7d"].headroom == pytest.approx(0.71), (limit, meter)
        assert snaps["30d"].headroom == pytest.approx(0.14), (limit, meter)
        assert snaps["7d"].official_percent == 29
        assert snaps["7d"].source == OFFICIAL_SOURCE


def test_local_ledger_cannot_reproduce_official_percent():
    """Simultaneous measured local weekly/monthly usage was 98.6%/49.3%,
    versus official 29%/86%, opposite directions; no single price/limit adjustment can fit both.
    This test makes the non-tuning nature of the mismatch reproducible."""
    assert MEASURED_LOCAL["weekly_percent"] > MEASURED_LOCAL["monthly_percent"]
    w = parse_usage_payload(MEASURED_PAYLOAD)
    assert w["weekly"].percent < w["monthly"].percent


def test_missing_official_reading_falls_back_to_neither_side():
    """Declared `usage:` without a current reading means `official_unavailable` and no constraint.

    Never fall back to the local ledger. Fill its weekly window first, which formerly forced draining,
    then require headroom=1.0; adding local fallback makes this fail immediately.
    """
    now = time.time()
    spec = go_spec()
    qm = manager()
    qm.ledger.record(spec.ledger_key, 14.99, now=now)     # Local weekly ledger nearly full.
    snap = {s.window: s for s in qm.snapshots(spec, now)}["7d"]
    assert snap.source == UNKNOWN_SOURCE
    assert snap.official_percent is None
    assert snap.headroom == 1.0, "Missing official readings must not make the local ledger an admission gate"
    ok, why = qm.can_reserve(spec, 100_000.0, now)
    assert ok, why


def test_admission_uses_percent_not_the_dollar_estimate():
    """Official-percent admission rejects 96% at a 95% threshold and allows 50% regardless of the local estimate.

    The second half is the negative control: the old `need` meter-derived dollars matched the scale of limit,
    so a large estimate could wrongly reject a 50%-used account when pricing was misconfigured.
    """
    now = time.time()
    spec = go_spec()
    qm = manager()

    inject(qm, spec, {"usage": {"weekly": {"status": "ok", "percent": 96,
                                           "resetsAt": "2026-10-12T00:00:00.000Z"}}}, now=now)
    ok, why = qm.can_reserve(spec, 1.0, now)
    assert not ok and "96%" in why, why

    inject(qm, spec, {"usage": {"weekly": {"status": "ok", "percent": 50,
                                           "resetsAt": "2026-10-12T00:00:00.000Z"}}}, now=now)
    ok, why = qm.can_reserve(spec, 10_000_000.0, now)
    assert ok, why


def test_legacy_channels_keep_the_old_ledger_gate_bit_for_bit():
    """Channels without `usage:` retain exact historical behavior, as with activation_quantum."""
    now = time.time()
    spec = replace(go_spec(), usage=None)
    qm = manager()
    qm.ledger.record(spec.ledger_key, 14.99, now=now)
    snap = {s.window: s for s in qm.snapshots(spec, now)}["7d"]
    assert snap.source == "local_ledger"
    assert snap.headroom < 0.01
    assert qm.can_reserve(spec, 1000.0, now)[0] is False


def test_official_reading_flips_draining_to_active():
    """Outcome criterion: same local ledger/time, only the measurement source changes.

    Historical go2 local usage $14.13 was 94.2% of configured weekly limit, headroom 5.8%,
    `DRAINING` rejecting new sessions, while official weekly/monthly usage was 28%/14%. Before repair all three Go legs were
    `draining` and new sessions selected only CPA, falling into DeepSeek PAYG on CPA jitter.
    """
    from orchestra.lifecycle import Lifecycle
    from orchestra.router.breaker import Breaker
    from orchestra.types import ControlConfig

    # Fix time to local Thursday so spending two days earlier stays in the Monday-start 7d window.
    # Using time.time() on Monday/Tuesday moves it into the prior week and accidentally makes old behavior ACTIVE.
    from datetime import datetime
    now = datetime.fromisoformat("2026-10-15T12:00:00").timestamp()
    payload = {"usage": {"weekly": {"status": "ok", "percent": 28},
                         "monthly": {"status": "ok", "percent": 14}}}
    # Spread the measured $14.13 over time; never record it at `now` because one entry fills the 5h rolling limit of 6,
    # directly yielding `exhausted` rather than the observed `draining`. A two-day offset places this entry
    # only in 7d/30d windows, matching the historical shape.
    spent_at = now - 2 * 86400

    # 1. Old local-only interpretation: DRAINING, rejecting new sessions.
    legacy = replace(go_spec(), usage=None)
    qm_old = manager()
    qm_old.ledger.record(legacy.ledger_key, 14.13, now=spent_at)
    st_old = Lifecycle(qm_old, Breaker(), ControlConfig()).state(legacy, now)
    assert st_old.status == "draining" and not st_old.accepts_new_session

    # 2. Same ledger plus official readings: ACTIVE, accepting new sessions.
    qm_new = manager()
    qm_new.ledger.record(legacy.ledger_key, 14.13, now=spent_at)  # The same local spending remains recorded.
    spec = go_spec()
    inject(qm_new, spec, payload, now=now)
    st_new = Lifecycle(qm_new, Breaker(), ControlConfig()).state(spec, now)
    assert st_new.status == "active" and st_new.accepts_new_session, st_new


def test_unmetered_plan_is_labelled_not_printed_as_full_quota():
    """CPA/Plus message-based plans without per-token pricing cannot construct windows,
    `windows: []` leaving headroom constantly 1.0, indistinguishable from ample quota.
    Require metered=False plus a readable explanation so
    missing data cannot be misread as plentiful quota, as in the original incident.
    """
    from orchestra.lifecycle import Lifecycle
    from orchestra.router.breaker import Breaker
    from orchestra.types import ControlConfig

    spec = ProviderSpec(
        id="cliproxy_codex_anthropic", adapter="anthropic", base_url="http://127.0.0.1:8317",
        api_key_env="CPA_KEY", cache_domain="cliproxy_codex_anthropic", billing="plan",
        windows=(),   # This is the relevant condition.
    )
    qm = manager()
    qm.register(spec)
    row = qm.dashboard()[spec.id]
    assert row["metered"] is False and row["headroom"] == 1.0
    assert "does not protect its quota" in (row["note"] or "")

    life = Lifecycle(qm, Breaker(), ControlConfig())
    snap = next(r for r in life.snapshot([spec]) if r["provider"] == spec.id)
    assert snap["metered"] is False


def test_unknown_source_word_is_the_same_literal_in_both_modules():
    """`lifecycle` Do not import at runtime `manager` because config/router form a cycle; the source term is
    duplicated exactly. A check must keep both copies aligned or one side silently stops matching."""
    from orchestra.lifecycle import _UNKNOWN_SOURCE
    from orchestra.quota.manager import UNKNOWN_SOURCE

    assert _UNKNOWN_SOURCE == UNKNOWN_SOURCE


def test_forecast_is_undefined_when_official_reading_missing():
    """Do not extrapolate ETA without official readings: `remaining` is an unconstrained limit; dividing it by burn
    would display a precise-looking but unsupported time-to-exhaustion, about one day in the offline `status` measurement."""
    from orchestra.lifecycle import Lifecycle
    from orchestra.router.breaker import Breaker
    from orchestra.types import ControlConfig

    now = time.time()
    spec = go_spec()
    qm = manager()
    qm.ledger.record(spec.ledger_key, 5.0, now=now - 600)     # A burn rate exists.
    fc = Lifecycle(qm, Breaker(), ControlConfig()).forecast(spec, now)
    assert fc.eta_s is None and "Official reading missing" in (fc.note or ""), fc


def test_stale_official_reading_still_counts_and_is_marked():
    """Age marks stale without changing values/admission; a 30-minute-old official percent is still an official reading,
    but the dashboard must show its age."""
    now = time.time()
    spec = go_spec()
    qm = QuotaManager(Ledger(":memory:"), admit_max_percent=95.0, stale_after_s=60.0)
    inject(qm, spec, {"usage": {"weekly": {"status": "ok", "percent": 96,
                                           "resetsAt": "2026-10-12T00:00:00.000Z"}}},
           now=now - 3600)
    snap = {s.window: s for s in qm.snapshots(spec, now)}["7d"]
    assert snap.stale is True
    assert snap.official_percent == 96
    assert qm.can_reserve(spec, 1.0, now)[0] is False


# --------------------------------------------------------------------------- Antigravity

# Sanitized local 2026-10-28 regression sample: reserved test-domain emails, required structure/numbers retained.
# Key fact: `limits["gemini-3.8-flash-tiered"].remaining == "100%"`、remainingFraction 1,
# Simultaneous inference for the same model returned 429 "You have exhausted your capacity … reset after
# 2h0m0s". Conflicting readings motivate proving whether quota actually remains.
MEASURED_ANTIGRAVITY = {
    "timestamp": "2026/10/28 18:29:38",
    "totalAccounts": 1,
    "models": ["gemini-2.5-flash", "gemini-3.8-flash-tiered"],
    "globalQuotaThreshold": 0,
    "accounts": [{
        "email": "fixture-account@example.invalid",
        "status": "ok",
        "isInvalid": False,
        "modelRateLimits": {"gemini-3.8-flash-tiered": {"isRateLimited": False, "resetTime": None}},
        "subscription": {"tier": "pro", "projectId": "aicode-consumers"},
        "limits": {
            "gemini-2.5-flash": {"remaining": "100%", "remainingFraction": 0.99993336,
                                 "resetTime": "2026-10-28T15:13:58Z"},
            "gemini-3.8-flash-tiered": {"remaining": "100%", "remainingFraction": 1,
                                        "resetTime": "2026-10-28T15:29:36Z"},
        },
    }],
}


def test_antigravity_limits_read_the_models_remaining_fraction():
    """`remainingFraction` is remaining, whereas this repository’s `percent` is used; invert it.

    Reversing direction would treat full remaining quota as 100% used, rejecting admission and doing worse than no reading.
    """
    w = parse_antigravity_limits(MEASURED_ANTIGRAVITY, model="gemini-3.8-flash-tiered")["quota"]
    assert w.percent == 0.0, "remainingFraction=1 means 0% used"
    assert w.headroom == 1.0
    assert w.reset_at == pytest.approx(
        parse_moment("2026-10-28T15:29:36Z"), abs=1
    )


def test_antigravity_limits_keep_pool_available_when_one_account_is_low():
    """One low-quota account must not remove a model while another account retains quota."""
    two = deepcopy(MEASURED_ANTIGRAVITY)
    tight = deepcopy(two["accounts"][0])
    tight["email"] = "other@example.com"
    tight["limits"]["gemini-3.8-flash-tiered"] = {
        "remaining": "20%", "remainingFraction": 0.2, "resetTime": "2026-10-28T15:29:36Z",
    }
    two["accounts"].append(tight)
    w = parse_antigravity_limits(two, model="gemini-3.8-flash-tiered")["quota"]
    assert w.percent == pytest.approx(0.0), "One fully available account remains; keep model admission"
    for account in two["accounts"]:
        account["limits"]["gemini-3.8-flash-tiered"]["remainingFraction"] = 0
    exhausted = parse_antigravity_limits(two, model="gemini-3.8-flash-tiered")["quota"]
    assert exhausted.percent == 100.0, "Remove the model when all accounts are exhausted"
    two["accounts"][1]["limits"]["gemini-3.8-flash-tiered"]["remainingFraction"] = 1
    two["accounts"][1]["enabled"] = False
    disabled = parse_antigravity_limits(two, model="gemini-3.8-flash-tiered")["quota"]
    assert disabled.percent == 100.0, "Disabled accounts must not make an exhausted pool available again"


def test_antigravity_limits_skip_invalid_accounts_and_missing_models():
    """Invalid accounts or missing-model readings mean no data, not zero percent used."""
    payload = deepcopy(MEASURED_ANTIGRAVITY)
    payload["accounts"][0]["isInvalid"] = True
    with pytest.raises(OfficialUsageError) as exc:
        parse_antigravity_limits(payload, model="gemini-3.8-flash-tiered")
    assert exc.value.kind == "shape"


# Sanitized 2026-10-28 19:19 sample: two fields in the same response contradict each other:
# `modelRateLimits[...].isRateLimited = true`(recovery in two hours), while
# `limits[...].remainingFraction = 0.9998646`(appearing to retain 99.99%).
MEASURED_ANTIGRAVITY_RATE_LIMITED = {
    "accounts": [{
        "email": "fixture-account@example.invalid",
        "status": "ok",
        "isInvalid": False,
        "subscription": {"tier": "pro"},
        "modelRateLimits": {
            "gemini-3.8-flash-tiered": {
                "isRateLimited": True, "resetTime": 1793193525343,
                "actualResetMs": 7200000,
            },
        },
        "limits": {
            "gemini-3.8-flash-tiered": {
                "remaining": "100%", "remainingFraction": 0.9998646,
                "resetTime": "2026-10-28T15:13:58Z",
            },
        },
    }],
}


def test_cached_rate_limit_flag_does_not_override_fraction_when_live_inference_succeeds():
    """Proxy-cached `isRateLimited=true` must not override actual inference HTTP 200.

    Historical 2026-10-28 19:57: the same response had true flags for 3.8/2.5 and reset times two hours later,
    but actual requests to both models `/v1/messages` returned 200. Treating cached flags as hard gates would reject users
    although inference works. Remaining quota still reads 99.98%, so admission remains available; actual errors
    use short router cooldown and retry on a later request.
    """
    w = parse_antigravity_limits(
        MEASURED_ANTIGRAVITY_RATE_LIMITED, model="gemini-3.8-flash-tiered"
    )["quota"]
    assert w.percent == pytest.approx((1 - 0.9998646) * 100)
    assert w.headroom > 0.99


def test_not_rate_limited_account_still_reads_the_fraction():
    """Positive control: without a rate-limit flag, continue using remainingFraction."""
    w = parse_antigravity_limits(MEASURED_ANTIGRAVITY, model="gemini-3.8-flash-tiered")["quota"]
    assert w.percent == 0.0
    assert w.headroom == 1.0


def test_cached_rate_limit_flag_does_not_poison_healthier_account():
    """Pool admission uses highest available account quota; cached flags cannot replace actual inference outcomes."""
    payload = deepcopy(MEASURED_ANTIGRAVITY_RATE_LIMITED)
    healthy = deepcopy(MEASURED_ANTIGRAVITY["accounts"][0])
    healthy["email"] = "other@example.com"
    healthy["limits"]["gemini-3.8-flash-tiered"]["remainingFraction"] = 0.5
    payload["accounts"].append(healthy)
    w = parse_antigravity_limits(payload, model="gemini-3.8-flash-tiered")["quota"]
    assert w.percent == pytest.approx((1 - 0.9998646) * 100)
