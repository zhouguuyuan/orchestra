"""Quota tests: window boundaries, reservation/settlement, concurrent reservations and tightest-window admission."""
from __future__ import annotations

import json
import time
from dataclasses import replace

import pytest

from orchestra.quota.collectors import (
    AUTH,
    FATAL_CLIENT,
    INVALID_REQUEST,
    MODEL_UNAVAILABLE,
    NO_COUNT,
    QUOTA_EXHAUSTED,
    RATE_LIMIT,
    REGION_BLOCKED,
    RETRYABLE,
    classify_error,
    header_usage,
    parse_duration,
    parse_rate_limit_headers,
    retry_after_from_text,
)
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.quota.windows import elapsed_fraction, window_bounds
from orchestra.types import MeterSpec, ProviderSpec, Usage, WindowSpec


def make_spec(windows, meter=None):
    return ProviderSpec(
        id="p",
        adapter="anthropic",
        base_url="http://x",
        api_key_env="K",
        cache_domain="d",
        billing="plan",
        windows=tuple(windows),
        **({"meter": meter} if meter is not None else {}),
    )


# --------------------------------------------------------------------------- Windows

def test_rolling_window_has_no_future_reset():
    w = WindowSpec(name="5h", seconds=18000, limit=100, mode="rolling")
    start, reset = window_bounds(w, now=1_000_000.0)
    assert start == 1_000_000.0 - 18000
    assert reset == 1_000_000.0, "Rolling windows have no future reset anchor; derive reset from the ledger"


def test_fixed_weekly_window_starts_monday():
    import datetime

    # 2026-10-06 is Tuesday.
    ts = datetime.datetime(2026, 10, 6, 12, 0).timestamp()
    w = WindowSpec(name="7d", seconds=604800, limit=1000, mode="fixed")
    start, reset = window_bounds(w, now=ts)
    start_dt = datetime.datetime.fromtimestamp(start)
    assert start_dt.weekday() == 0, "Anchor weekly windows on Monday"
    assert start_dt.hour == 0 and start_dt.minute == 0
    assert pytest.approx(reset - start, abs=1) == 604800


def test_rolling_elapsed_is_degenerate_and_excluded_from_pacing():
    w = WindowSpec(name="5h", seconds=18000, limit=100, mode="rolling")
    assert elapsed_fraction(w, now=time.time()) == 1.0, (
        "Rolling elapsed is always 1; including it in pacing makes every Plan appear underused"
    )


# --------------------------------------------------------------------------- Ledger

def test_reserve_blocks_double_spend(tmp_path):
    led = Ledger(tmp_path / "l.db")
    led.reserve("p", 60.0)
    led.reserve("p", 30.0)
    now = time.time()
    used = led.usage("p", now - 10, now + 10, now)
    assert used == 90.0, "Count both reservations as occupied quota to prevent concurrent overselling"

    # Settle one reservation using the actual amount.
    rid = led.reserve("p", 50.0)
    led.settle(rid, 5.0)
    used = led.usage("p", now - 10, now + 10, time.time())
    assert used == 90.0 + 5.0

    # Released reservations no longer consume quota.
    rid2 = led.reserve("p", 100.0)
    led.release(rid2)
    assert led.usage("p", now - 10, now + 10, time.time()) == 95.0


def test_expired_reservation_is_released(tmp_path):
    led = Ledger(tmp_path / "l.db")
    now = time.time()
    led.reserve("p", 100.0, ttl_s=-1.0, now=now)   # Expire immediately.
    assert led.purge_expired(now) == 1
    assert led.usage("p", now - 10, now + 10, now) == 0.0, (
        "Reservations left by crashed requests must expire rather than permanently leak quota"
    )


# --------------------------------------------------------------------------- Multiple windows

def test_admission_requires_every_window(tmp_path):
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    now = time.time()
    spec = make_spec([
        WindowSpec("5h", 18000, 1000.0, "rolling"),
        WindowSpec("7d", 604800, 100.0, "fixed"),
    ])
    qm.register(spec)
    led.record("p", 95.0, now=now)     # Only 5 units remain in the weekly quota.

    ok, why = qm.can_reserve(spec, 50.0, now)
    assert not ok and "7d" in why, (
        "The tightest window controls admission even with ample five-hour capacity"
    )
    ok, why = qm.can_reserve(spec, 1.0, now)
    assert ok, why


def test_headroom_is_min_over_windows(tmp_path):
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    now = time.time()
    spec = make_spec([
        WindowSpec("5h", 18000, 1000.0, "rolling"),
        WindowSpec("7d", 604800, 100.0, "fixed"),
    ])
    qm.register(spec)
    led.record("p", 90.0, now=now)
    hr = qm.headroom(spec, now)
    assert pytest.approx(hr, abs=1e-6) == 0.10


def test_settle_uses_actual_usage_not_estimate(tmp_path):
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    spec = make_spec([WindowSpec("5h", 18000, 1000.0, "rolling")])
    qm.register(spec)
    rid = qm.reserve(spec, 500.0)
    amount = qm.settle(rid, spec, Usage(input_tokens=100, output_tokens=50), 500.0)
    assert amount == 150.0, "Settle actual usage; estimates are for reservation only"
    now = time.time()
    assert led.usage("p", now - 10, now + 10, now) == 150.0


def test_metered_provider_is_not_permanently_inadmissible(tmp_path):
    """Routes with per-token prices and dollar windows must actually be selectable.

    Observed failure on 2026-10-06 with a real Go subscription: settlement used `meter.amount()` in dollars,
    while admission compared the engine’s `estimated_usage`, a token count, directly against window limits.
    With prices below one, hundreds of tokens always exceeded single-digit dollar limits,
    silently excluding the route and diverting requests to paid fallback.
    Assert admission when capacity suffices, not merely rejection:
    a blanket-reject implementation would also pass the latter before the fix.
    """
    meter = MeterSpec(input=1.4e-6, output=4.4e-6, cache_read=2.6e-7)
    spec = make_spec([WindowSpec("5h", 18000, 3.0, "rolling")], meter=meter)
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    now = time.time()
    qm.register(spec)

    # A typical 200-token estimate costs 8.8e-4 dollars at peak prices, well below 3.0.
    ok, why = qm.can_reserve(spec, 200.0, now)
    assert ok, f"Rejected despite sufficient quota; units are inconsistent again:{why}"

    # Reservations must use window units too, avoiding a false token-sized charge in a dollar ledger.
    # Read `usage()` rather than the reservation table; this is the quantity consumed by windows, so other reads bypass the tested path.
    rid = qm.reserve(spec, 200.0)
    assert led.stats()["open_reservations"] == 1
    reserved = led.usage("p", now - 60, now + 60, now)
    assert pytest.approx(reserved, rel=1e-9) == 200.0 * 4.4e-6, (
        f"Reservation must use window units, dollars; got {reserved!r}"
    )

    # Fallback settlement without usage must also use dollars; recording 200.0 would immediately exhaust the window.
    amount = qm.settle(rid, spec, None, 200.0)
    assert pytest.approx(amount, rel=1e-9) == 200.0 * 4.4e-6, (
        f"Fallback settlement without usage used raw token count; got {amount!r}"
    )
    assert qm.can_reserve(spec, 200.0, now)[0], "One small charge must not exhaust the window"


def test_default_meter_keeps_old_behavior_bit_for_bit(tmp_path):
    """Preserve configurations without prices: the default meter conversion is identity.
    This negative control prevents an arbitrary quote multiplier from satisfying the preceding test."""
    spec = make_spec([WindowSpec("5h", 18000, 1000.0, "rolling")])
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    qm.register(spec)
    ok, why = qm.can_reserve(spec, 500.0, time.time())
    assert ok, why
    ok, _ = qm.can_reserve(spec, 1001.0, time.time())
    assert not ok, "The threshold must remain exactly at the limit"
    now = time.time()
    qm.reserve(spec, 500.0)
    assert led.usage("p", now - 60, now + 60, now) == 500.0


def test_dashboard_does_not_round_small_amounts_to_zero(tmp_path):
    """Dashboard readings must retain small but real consumption.

    Observed failure on 2026-10-06: `dashboard()` formatted limit/used/remaining with
    `round(x, 3)`, although priced channels measure windows in dollars;
    one call cost 2.58e-05, causing used to print as `0.0` and remaining as full capacity.
    The dashboard consequently displayed 100% all day before suddenly dropping.
    This false stability is more dangerous than an explicit error,
    because it is mistaken for evidence of ample quota.
    """
    spec = make_spec(
        [WindowSpec("5h", 18000, 3.0, "rolling")],
        meter=MeterSpec(input=1.4e-6, output=4.4e-6),
    )
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    qm.register(spec)
    rid = qm.reserve(spec, 200.0)
    qm.settle(rid, spec, Usage(input_tokens=100, output_tokens=50), 200.0)
    # Actual cost = 100*1.4e-6 + 50*4.4e-6 = 3.6e-4; round(...,3) would print 0.0.
    w = qm.dashboard()["p"]["windows"][0]
    assert w["used"] > 0, f"Machine reading was rounded to zero:{w!r}"
    assert w["remaining"] < w["limit"], f"Remaining capacity must actually decrease:{w!r}"
    assert pytest.approx(w["used"], rel=1e-9) == 100 * 1.4e-6 + 50 * 4.4e-6


def test_exhausted_note_blocks_admission(tmp_path):
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    now = time.time()
    spec = make_spec([WindowSpec("5h", 18000, 1000.0, "rolling")])
    qm.register(spec)
    qm.note_exhausted("p", "5h", until_ts=now + 600)
    ok, why = qm.can_reserve(spec, 1.0, now)
    assert not ok
    snap = qm.snapshots(spec, now)[0]
    assert snap.source == "error_inference" and snap.confidence < 1.0


# --------------------------------------------------------------------------- Collection

def test_classify_splits_two_kinds_of_429():
    rpm = classify_error(429, {"error": {"type": "rate_limit_error"}}, "")
    quota = classify_error(429, {"error": {"type": "insufficient_quota"}}, "")
    assert rpm == RATE_LIMIT
    assert quota == QUOTA_EXHAUSTED
    assert rpm != quota, "Rate limits are temporary; exhausted quota waits for reset. Confusing them causes repeated retries"


def test_region_block_is_not_auth():
    """Separate region blocks from invalid credentials: both may be 403, but remediation differs.

    Observed locally on 2026-10-06: openai_official returned this body through the proxy.
    Classifying it as AUTH tells operators to inspect keys or balances,
    when the actual remedy is changing the egress region.
    """
    body = {
        "error": {
            "code": "unsupported_country_region_territory",
            "message": "Country, region, or territory not supported",
            "param": None,
            "type": "request_forbidden",
        }
    }
    got = classify_error(403, body, "")
    assert got == REGION_BLOCKED, f"Region block was classified as {got}"
    assert got != AUTH


def test_antigravity_quota_exhausted_400_is_retryable_not_fatal():
    """Google wraps exhausted quota in 400 with RESOURCE_EXHAUSTED.

    Observed on 2026-10-24 through the local Antigravity proxy; preserve the response shape.
        400 RESOURCE_EXHAUSTED: You have exhausted your capacity on gemini-3.
        Quota will reset after 1h59m59s.

    Classifying it as nonretryable INVALID_REQUEST previously
    returned 400 directly without attempting tier 3 or tier 4.
    """
    body = {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": "400 RESOURCE_EXHAUSTED: You have exhausted your capacity on "
                   "gemini-3. Quota will reset after 1h59m59s.",
    }}
    got = classify_error(400, body, "")
    assert got == QUOTA_EXHAUSTED, f"Exhausted quota was classified as {got}"
    assert got not in FATAL_CLIENT, "Nonretryable classification prevents subsequent fallback tiers"
    assert retry_after_from_text(json.dumps(body)) == 7199.0


def test_antigravity_region_block_400_is_not_invalid_request():
    """The same proxy also wraps unsupported regions in 400; original observed shape:

        {"code":400,"message":"User location is not supported for the API use.",
         "status":"FAILED_PRECONDITION"}

    INVALID_REQUEST would return directly and misdirect investigation to the request body,
    when the actual remedy concerns egress or account region.
    """
    body = {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": 'invalid_request_error: {\n  "error": {\n    "code": 400,\n'
                   '    "message": "User location is not supported for the API use.",\n'
                   '    "status": "FAILED_PRECONDITION"\n  }\n}\n',
    }}
    got = classify_error(400, body, "")
    assert got == REGION_BLOCKED, f"Region block was classified as {got}"


def test_retired_upstream_model_id_is_retryable_not_fatal():
    """An upstream-retired model is a channel configuration issue; try another channel, not a client error.

    Observed on 2026-10-24 with local OpenCode Zen Go; original response body:
        {"type":"error","error":{"type":"api_error",
         "message":"Upstream request failed: Model is unavailable."}}
    Classifying it as INVALID_REQUEST previously failed on the final `smart-cc` candidate,
    returning 400 to the session with no further fallback.
    """
    body = {"type": "error", "error": {
        "type": "api_error",
        "message": "Upstream request failed: Model is unavailable.",
    }}
    got = classify_error(400, body, "")
    assert got == MODEL_UNAVAILABLE, f"Retired upstream model was classified as {got}"
    assert got in RETRYABLE and got not in FATAL_CLIENT


def test_deprecated_model_410_is_model_unavailable_not_unknown():
    """Renamed or retired upstream models return 410 plus "has been deprecated". Observed locally on 2026-10-28:

        410 {"error":{"type":"api_error",
             "message":"Model deepseek-flash has been deprecated.
                        Use deepseek-v4.1-flash instead."}}

    Classifying it as UNKNOWN was harmful because UNKNOWN belongs to `RETRYABLE` but not to `NO_COUNT`**
    , so each encounter counts as a breaker failure; three encounters open the Go route with exponential backoff.
    Traffic then skips an apparently available tier 3 directly to tier 4 PAYG.
    Correct handling matches model retirement: try another channel rather than cooling down the route.
    """
    body = {"type": "error", "error": {
        "type": "api_error",
        "message": "Model deepseek-flash has been deprecated. "
                   "Use deepseek-v4.1-flash instead.",
    }}
    got = classify_error(410, body, "")
    assert got == MODEL_UNAVAILABLE, f"Retired model was classified as {got}"
    assert got in RETRYABLE and got not in FATAL_CLIENT


def test_unrelated_deprecation_wording_does_not_widen_the_model_hint():
    """`deprecated` Require an explicit model subject; deprecated request parameters must not match model errors.

    Restrict model matching to complete phrases such as "has been deprecated" ;
    ordinary "deprecated" wording remains INVALID_REQUEST, a request issue.
    """
    body = {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": "parameter `temperature` is deprecated for this model",
    }}
    assert classify_error(400, body, "") == INVALID_REQUEST


def test_plain_400_keeps_its_own_class_but_the_chain_may_retry_it():
    """Pin two independent properties:

    1. Classification must not broaden through keywords: ordinary 400 responses without those phrases remain `INVALID_REQUEST`;
    2. Policy is separate: 400 now also permits switching routes because clients depend on this gateway,
        and identical requests have succeeded elsewhere. Therefore `FATAL_CLIENT` is empty.

    Testing classification alone misses fatal-policy regressions; testing policy alone misses overly broad classification.
    """
    assert classify_error(400, {"error": {"message": "messages: field required"}}, "") == INVALID_REQUEST
    assert FATAL_CLIENT == frozenset(), "400 became fatal again; clients would receive 400 rather than another route attempt"


def test_plain_403_is_still_auth():
    """Negative control: ordinary 403 from invalid keys or missing permissions remains AUTH.

    Without it, treating every 403 as a region block would also pass the previous test,
    misdiagnosing actual key failures as region failures, an equally costly false positive.
    """
    assert classify_error(403, {"error": {"message": "Invalid API key"}}, "") == AUTH
    assert classify_error(401, {"error": {"message": "Unauthorized"}}, "") == AUTH


def test_region_block_is_counted_and_retried_deliberately():
    """Pin both policy decisions and their reasons:

    - Count the error, excluding it from NO_COUNT; otherwise the breaker never opens
      and every request wastes another round trip on the blocked region.
    - Keep it retryable: proxies are configured per channel,`provider.proxy`),
      and another egress can work, so do not abandon the current request immediately.
    """
    assert REGION_BLOCKED not in NO_COUNT
    assert REGION_BLOCKED in RETRYABLE


def test_region_block_gets_max_cooldown_like_auth():
    """Region blocks require maximum cooldown: they need a different egress, not time."""
    from orchestra.router.breaker import Breaker

    br = Breaker(failure_threshold=1, cooldown_s=30.0, max_cooldown_s=900.0)
    br.record_failure("p", REGION_BLOCKED, now=1000.0)
    h = br.health(now=1000.0)["p"]
    assert h["state"] == "open"
    assert h["reopen_in_s"] == 900.0, (
        f"Region block received only {h['reopen_in_s']}seconds of cooldown, wasting repeated round trips:{h!r}"
    )


def test_parse_duration_variants():
    assert parse_duration("1s") == 1.0
    assert parse_duration("6m0s") == 360.0
    assert parse_duration("1h2m3s") == 3723.0
    assert parse_duration("120") == 120.0
    assert parse_duration(None) is None


def test_parse_rate_limit_headers_both_word_orders():
    openai = {
        "x-ratelimit-limit-tokens": "1000",
        "x-ratelimit-remaining-tokens": "250",
        "x-ratelimit-reset-tokens": "6m0s",
    }
    anthropic = {
        "anthropic-ratelimit-requests-limit": "50",
        "anthropic-ratelimit-requests-remaining": "49",
        "anthropic-ratelimit-requests-reset": "1s",
    }
    a = {r.bucket: r for r in parse_rate_limit_headers(openai)}
    b = {r.bucket: r for r in parse_rate_limit_headers(anthropic)}
    assert a["tokens"].remaining == 250 and a["tokens"].reset_after_s == 360.0
    assert b["requests"].remaining == 49
    assert a["tokens"].source == "response_header"


def test_header_usage_reads_anthropic_fields():
    u = header_usage({
        "anthropic-input-tokens": "12",
        "anthropic-output-tokens": "34",
        "anthropic-cache-read-input-tokens": "5",
    })
    assert u == {"input_tokens": 12, "output_tokens": 34, "cache_read_tokens": 5}


def test_empty_rolling_window_reports_no_reset_point(tmp_path):
    """An empty rolling window has no reset anchor.

    Printing zero or now would show reset_in=0.0s, suggesting imminent reset,
    although no quota has been consumed. Keep None rather than a misleading reading.
    """
    w = WindowSpec(name="5h", seconds=18000, limit=100, mode="rolling")
    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    qm.register(make_spec([w]))

    snap = qm.snapshots(qm.spec("p"))[0]
    assert snap.reset_at is None, "No charges in the window means no reset anchor"
    assert qm.dashboard()["p"]["windows"][0]["reset_in_s"] is None

    # Positive control: one actual charge must produce an actual reset anchor,
    # preventing an unimplemented feature from passing the preceding assertion.
    now = time.time()
    qm.ledger.record("p", 10.0, now=now)
    snap2 = qm.snapshots(qm.spec("p"), now=now)[0]
    assert snap2.reset_at is not None
    assert 0 < snap2.reset_at - now <= 18000 + 1


# --------------------------------------------------------------------------- Ledger keys

def test_ledger_key_falls_back_to_id():
    """Single-leg routes without quota_key remain unchanged: provider ID is the ledger key.

    This preserves every existing single-leg route’s history; changing it would silently
    lose historical usage and report zero, a dangerous false healthy reading.
    """
    spec = make_spec([WindowSpec(name="5h", seconds=18000, limit=100, mode="rolling")])
    assert spec.ledger_key == spec.id == "p"


def test_shared_ledger_key_requires_the_same_caliber(tmp_path):
    """One ledger key represents one quota with one accounting definition; reject inconsistencies at registration.

    Different meters yield incomparable units that cannot be summed;
    different windows let the route with fewer windows overstate headroom.
    Both are silent accounting errors rather than explicit failures.
    """
    w5h = WindowSpec(name="5h", seconds=18000, limit=3.0, mode="rolling")
    w7d = WindowSpec(name="7d", seconds=604800, limit=9.0, mode="fixed")
    base = ProviderSpec(
        id="go__oc1", adapter="openai_compatible", base_url="http://x",
        api_key_env="K", cache_domain="d1", quota_key="oc1", windows=(w5h,),
    )

    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    # Same key and accounting definition: allow two protocol legs sharing one account.
    qm.register(base)
    qm.register(replace(base, id="go_cc__oc1", cache_domain="d2"))

    # Same key with different meters: reject.
    with pytest.raises(ValueError, match="incompatible accounting"):
        qm.register(replace(base, id="go_cc2__oc1", meter=MeterSpec(input=2.0)))
    # Same key with different window definitions: reject.
    with pytest.raises(ValueError, match="incompatible accounting"):
        qm.register(replace(base, id="go_cc3__oc1", windows=(w7d,)))

    # Positive control: distinct keys must permit different meters/windows,
    # preventing an implementation that rejects every repeated registration from passing.
    qm.register(replace(base, id="go_cc4__oc9", quota_key="oc9", meter=MeterSpec(input=2.0)))
    qm.register(replace(base, id="go_cc5__oc8", quota_key="oc8", windows=(w7d,)))


# --------------------------------------------------------------------------- Ledger maintenance

def test_backup_to_carries_uncheckpointed_wal(tmp_path):
    """Merely `cp ledger.db` loses WAL contents, which contain the most recent writes.

    Migration requires a backup, so verify what the snapshot actually contains.
    """
    src = Ledger(tmp_path / "l.db")
    src.record("p", 3.0)
    dst = src.backup_to(tmp_path / "copy.db")
    assert Ledger(dst).usage("p", 0.0, time.time() + 1, time.time()) == pytest.approx(3.0)


def test_migrate_keys_moves_the_open_reservations_too(tmp_path):
    """Migrate open reservations as well as settled charges.

    Moving only `charges` leaves in-flight reservations on old keys, inventing capacity after migration
    (`usage` includes unexpired open reservations in usage).
    """
    led = Ledger(tmp_path / "l.db")
    led.record("a__x", 2.0)
    led.record("b__x", 5.0)
    led.reserve("a__x", 1.5)
    led.record("other", 7.0)

    now = time.time()
    before = led.usage("a__x", 0.0, now, now) + led.usage("b__x", 0.0, now, now)
    ch, rv = led.migrate_keys({"a__x": "x", "b__x": "x"})
    assert (ch, rv) == (2, 1)
    assert led.usage("x", 0.0, now, now) == pytest.approx(before)
    assert led.usage("other", 0.0, now, now) == pytest.approx(7.0)
    assert sorted(led.providers()) == ["other", "x"]
