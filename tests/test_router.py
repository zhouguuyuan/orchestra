"""Router tests: sticky first, plan first, PAYG fallback, capabilities, breakers and pacing."""
from __future__ import annotations

import time
from dataclasses import replace

import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.quota.collectors import AUTH
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore
from orchestra.router.breaker import Breaker
from orchestra.router.router import QUOTA_BLIND_COOLDOWN_S, NoProviderAvailable, Router
from orchestra.types import (
    GatewayRequest,
    ModelSpec,
    ProviderSpec,
    UsageEndpointSpec,
    WindowSpec,
)

CAPS = frozenset({"tool_calling", "vision"})


def provider(pid, *, billing="plan", domain=None, windows=(), caps=CAPS, model="m",
             priority=0):
    return ProviderSpec(
        id=pid,
        adapter="anthropic",
        base_url="http://x",
        api_key_env="K",
        cache_domain=domain or f"dom_{pid}",
        billing=billing,
        priority=priority,
        models={model: ModelSpec(name=model, capabilities=frozenset(caps), context=200_000)},
        windows=tuple(windows),
    )


def build(tmp_path, providers, targets, ledger=None):
    cfg = GatewayConfig(
        providers={p.id: p for p in providers},
        aliases={"smart": AliasSpec("smart", tuple(targets))},
    )
    led = ledger or Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    for p in providers:
        qm.register(p)
    aff = AffinityStore()
    br = Breaker(failure_threshold=3, cooldown_s=60.0)
    return cfg, Router(cfg, qm, aff, br), led, qm, aff, br


W5H = WindowSpec("5h", 18000, 1000.0, "rolling")


def req(session="s1", alias="smart", caps=frozenset(), est=1.0, hint=None,
        protocol="anthropic"):
    return GatewayRequest(
        model_alias=alias, session_id=session, required_capabilities=caps,
        estimated_usage=est, cache_domain_hint=hint, protocol=protocol,
    )


# --------------------------------------------------------------------------- Affinity

def test_sticky_wins_even_when_another_scores_higher(tmp_path):
    a = provider("a", windows=[W5H])
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])

    d1 = r.select(req("s1"), now=time.time())
    assert d1.provider.id == "a" and not d1.stuck_to_session

    # Make b clearly more attractive: a is 90% used, b is fresh.
    led.record("a", 900.0)
    d2 = r.select(req("s1"), now=time.time())
    assert d2.provider.id == "a", "Do not move an old session; moving incurs a full cache miss"
    assert d2.stuck_to_session and d2.reason.startswith("sticky")


def test_new_session_can_land_elsewhere(tmp_path):
    a = provider("a", windows=[W5H])
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    r.select(req("s1"), now=time.time())
    led.record("a", 950.0)
    d = r.select(req("s2"), now=time.time())
    assert d.provider.id == "b", "Distribute new sessions toward the less-loaded provider"


def test_cache_domain_hint_beats_underuse(tmp_path):
    a = provider("a", domain="dom_x", windows=[W5H])
    b = provider("b", domain="dom_y", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    led.record("a", 800.0)          # a has less headroom, but this request explicitly names dom_x.
    d = r.select(req("s1", hint="dom_x"), now=time.time())
    assert d.provider.id == "a", "Explicit cache-domain preference must outrank remaining headroom"


def test_high_priority_plan_is_selected_before_lower_priority_plan(tmp_path):
    """After GPT Plus regains high priority, new-session cold selection tries it first."""
    gpt = provider("gpt", priority=4000)
    go = provider("go", priority=80)
    cfg, r, led, qm, aff, br = build(
        tmp_path, [gpt, go], [("gpt", "m"), ("go", "m")]
    )
    d = r.select(req("new-session"), now=time.time())
    assert d.provider.id == "gpt", d.reason
    assert d.reason.startswith("plan-select score="), d.reason


# --------------------------------------------------------------------------- Tiers

def test_plan_pool_preferred_over_payg(tmp_path):
    a = provider("a", billing="plan", windows=[W5H])
    p = provider("p", billing="payg", windows=[])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, p], [("a", "m"), ("p", "m")])
    for i in range(5):
        d = r.select(req(f"s{i}"), now=time.time())
        assert d.provider.id == "a", "Never use paid fallback while any plan is usable"


def test_payg_only_when_all_plans_unavailable(tmp_path):
    a = provider("a", windows=[WindowSpec("5h", 18000, 10.0, "rolling")])
    b = provider("b", windows=[WindowSpec("5h", 18000, 10.0, "rolling")])
    p = provider("p", billing="payg", windows=[])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b, p],
                                     [("a", "m"), ("b", "m"), ("p", "m")])
    led.record("a", 100.0)
    led.record("b", 100.0)
    d = r.select(req("s1", est=5.0), now=time.time())
    assert d.provider.id == "p" and "payg-fallback" in d.reason


def test_no_provider_raises_with_reasons(tmp_path):
    a = provider("a", windows=[WindowSpec("5h", 18000, 1.0, "rolling")])
    cfg, r, led, qm, aff, br = build(tmp_path, [a], [("a", "m")])
    led.record("a", 100.0)
    with pytest.raises(NoProviderAvailable) as ei:
        r.select(req("s1", est=5.0), now=time.time())
    assert "a" in " ".join(ei.value.reasons)


# --------------------------------------------------------------------------- Capabilities

def test_capability_filter_blocks_silent_downgrade(tmp_path):
    weak = provider("weak", caps={"tool_calling"}, windows=[W5H])
    strong = provider("strong", caps={"tool_calling", "vision"}, windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [weak, strong],
                                     [("weak", "m"), ("strong", "m")])
    d = r.select(req("s1", caps=frozenset({"vision"})), now=time.time())
    assert d.provider.id == "strong", (
        "Models lacking required capabilities must not accept requests that succeed with silently changed behavior"
    )


def test_model_without_declared_caps_is_not_treated_as_universal(tmp_path):
    bare = provider("bare", caps=set(), windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [bare], [("bare", "m")])
    with pytest.raises(NoProviderAvailable):
        r.select(req("s1", caps=frozenset({"vision"})), now=time.time())


# --------------------------------------------------------------------------- Breakers

def test_breaker_skips_provider_and_recovers(tmp_path):
    a = provider("a", windows=[W5H])
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    now = time.time()
    for _ in range(3):
        br.record_failure("a", "server_error", now)
    assert br.state("a", now) == "open"
    d = r.select(req("s1"), now=now)
    assert d.provider.id == "b"

    # After cooldown, half-open; successful probe closes the breaker.
    later = now + 61
    assert br.allow("a", later) is True
    br.record_success("a", 0.1, later)
    assert br.state("a", later) == "closed"


def test_thinking_only_answer_does_not_count_as_a_provider_failure(tmp_path):
    """Thinking-only output without visible text is not a channel failure and must not open the breaker.

    Historical 2026-10-24: small client requests made every leg return thinking-only;
    The former Gateway classified it as server_error, cooling all four legs and yielding sticky-session
    `503 deepseek_anthropic: invalid sticky binding, status=cooldown.`.
    Check both directions: the same number of actual channel failures must still open the breaker.
    """
    a = provider("a", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a], [("a", "m")])
    now = time.time()
    for _ in range(3):
        r.on_error(a, "empty_text", None, now)
    assert br.state("a", now) == "closed", "Thinking-only output was misclassified as channel failure"

    for _ in range(3):
        r.on_error(a, "server_error", None, now)
    assert br.state("a", now) == "open", "Actual channel errors stopped counting"


def test_half_open_leg_does_not_take_new_sessions_while_a_healthy_one_exists(tmp_path):
    """Half-open legs reject new sessions unless a probe is due.

    Historical 2026-10-16 CPA outbound failure left a half-open breaker while its `priority=4000` caused it to
    `_by_score` outrank healthy Go in `W_ERROR × error_rate` with +40 points versus
    20-point maximum, imposing a timeout before every new-session fallback.

    Check both directions; deleting a entirely must not satisfy this test:
      1. Half-open before probe time selects healthy b despite a’s higher priority.
      2. Once due, the same leg must be probeable because only a successful probe
         closes the breaker; never selecting it prevents recovery forever.
    """
    a = provider("a", windows=[W5H], priority=4000)     # Normally the highest-priority leg.
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    now = time.time()
    for _ in range(3):
        br.record_failure("a", "server_error", now)
    assert br.state("a", now) == "open"

    half = now + 61.0                                   # cooldown_s=60 has elapsed: half-open.
    assert br.state("a", half) == "half_open"
    d1 = r.select(req("s1"), now=half)
    assert d1.provider.id == "b", (
        f"A half-open leg must not accept new sessions while a healthy leg exists; observed {d1.provider.id}(reason={d1.reason})"
    )

    # Probe is due: return the leg to the pool or it can never obtain a probe and close.
    due = half + 61.0
    assert br.probe_due("a", due) is True
    d2 = r.select(req("s2"), now=due)
    assert d2.provider.id == "a", (
        f"A due probe must be admitted; observed {d2.provider.id}(reason={d2.reason})"
    )


def test_all_plans_half_open_still_picks_one_so_it_can_recover(tmp_path):
    """Negative control: without healthy legs, half-open remains selectable; probing is its only recovery path."""
    a = provider("a", windows=[W5H])
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    now = time.time()
    for pid in ("a", "b"):
        for _ in range(3):
            br.record_failure(pid, "server_error", now)
    later = now + 61.0
    d = r.select(req("s1"), now=later)
    assert d.provider.id in ("a", "b"), d.reason
    assert br.state(d.provider.id, later) == "half_open"


def test_invalid_request_does_not_trip_breaker(tmp_path):
    a = provider("a", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a], [("a", "m")])
    now = time.time()
    for _ in range(10):
        br.record_failure("a", "invalid_request", now)
    assert br.state("a", now) == "closed", "400 means invalid input; switching does not repair it"


def test_quota_exhausted_does_not_trip_breaker(tmp_path):
    a = provider("a", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a], [("a", "m")])
    now = time.time()
    for _ in range(10):
        br.record_failure("a", "quota_exhausted", now)
    assert br.state("a", now) == "closed", "QuotaManager owns exhaustion; do not penalize it twice"


def test_payg_quota_exhaustion_trips_breaker(tmp_path):
    payg = provider("payg", billing="payg", windows=[])
    cfg, r, led, qm, aff, br = build(tmp_path, [payg], [("payg", "m")])
    now = time.time()
    for _ in range(3):
        r.on_error(payg, "quota_exhausted", now=now)
    assert br.state("payg", now) == "open", "Windowless PAYG has no QuotaManager ban point and must cool down"


@pytest.mark.parametrize("retry_after,delay", [(None, QUOTA_BLIND_COOLDOWN_S), (42.0, 42.0)])
def test_exhausted_last_resort_waits_then_allows_one_probe(tmp_path, retry_after, delay):
    plan = provider("plan")
    paid = replace(provider("paid", billing="payg"), last_resort=True)
    _, router, ledger, _, _, breaker = build(tmp_path, [plan, paid], [("plan", "m"), ("paid", "m")])
    now = 1_000_000.0
    try:
        breaker.open_for(plan.id, delay + 100, now)
        assert router.select(req(), now=now).provider.id == paid.id
        router.on_error(paid, "quota_exhausted", retry_after, now=now)

        with pytest.raises(NoProviderAvailable) as same_request:
            router.select(replace(req(), exclude=frozenset({paid.id})), now=now)
        assert same_request.value.reasons.count("paid: already failed within this request") == 1

        with pytest.raises(NoProviderAvailable) as new_request:
            router.select(req("new"), now=now + delay - 1)
        assert new_request.value.reasons.count("paid: Quota exhausted (1s until next probe)") == 1

        assert router.select(req("probe"), now=now + delay).provider.id == paid.id
        with pytest.raises(NoProviderAvailable):
            router.select(req("parallel"), now=now + delay)
        router.on_success(paid, 0.1)
        assert router.select(req("after-probe"), now=now + delay + 1).provider.id == paid.id
    finally:
        ledger.close()


def test_half_open_failure_backs_off_exponentially(tmp_path):
    a = provider("a", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a], [("a", "m")])
    now = time.time()
    for _ in range(3):
        br.record_failure("a", "server_error", now)
    first = br._st["a"]["cooldown"]
    t = now + first + 1
    assert br.allow("a", t) is True          # Enter half-open.
    br.record_failure("a", "server_error", t)
    assert br._st["a"]["cooldown"] == min(first * 2, br.max_cooldown_s)


def test_considering_a_candidate_does_not_burn_its_probe_slot(tmp_path):
    """Inspecting candidates must not consume probe tickets: regression for the 2026-10-15 defect.

    Selection inspects every candidate but uses one. If inspection calls
    `allow()`and consumes tickets, unselected legs never return them, leaving `allow()` permanently False,
    so those legs remain half_open forever without an obvious dashboard anomaly: half_open is not
    open. Requests then fall into cash PAYG or intermittent 503.
    """
    a = provider("a", windows=[W5H])
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    now = time.time()
    for pid in ("a", "b"):
        for _ in range(3):
            br.record_failure(pid, "server_error", now)

    t = now + 61                     # Both cooldowns elapsed; both legs are probeable half-open.
    d = r.select(req("s1"), now=t)
    other = "b" if d.provider.id == "a" else "a"

    # Selected leg must consume its ticket because its probe is in flight; do not remove acquisition entirely.
    assert br.allow(d.provider.id, t) is False, "Selected leg did not acquire its ticket, allowing two half-open probes"
    # Merely inspected leg retains its ticket; old behavior returned False here.
    assert br.allow(other, t) is True, "Inspection consumed the unselected leg’s probe ticket"


def test_select_skips_a_leg_whose_probe_slot_is_taken(tmp_path):
    """Replace a candidate that cannot acquire its ticket rather than sending to a newly open breaker.

    This specifies `select()` the blocked reselect branch. can_probe/allow currently share criteria
    and selection is synchronous without await, so monkeypatch the otherwise unreachable branch
    to permit inspection but fail acquisition, keeping it exercised.
    """
    a = provider("a", windows=[W5H])
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    now = time.time()
    for pid in ("a", "b"):
        for _ in range(3):
            br.record_failure(pid, "server_error", now)

    real_allow = br.allow
    calls: list[str] = []

    def flaky_allow(pid, now=None, *, owner=None):
        calls.append(pid)
        return False if len(calls) == 1 else real_allow(pid, now, owner=owner)

    br.allow = flaky_allow
    d = r.select(req("s1"), now=now + 61)

    assert calls == ["a", "b"], f"Failed ticket acquisition did not replace the candidate: {calls}"
    assert d.provider.id == "b"


def test_probe_slot_survives_a_non_counting_failure(tmp_path):
    """Uncounted failures such as invalid-request 400 must still return half-open tickets.

    The actual call has returned and used its ticket; failure counting is separate.
    Returning after the counting check would leak tickets for these errors.
    """
    br = Breaker(failure_threshold=3, cooldown_s=30.0)
    now = 1_000_000.0
    for _ in range(3):
        br.record_failure("a", "server_error", now)

    t = now + 31
    assert br.allow("a", t) is True                 # Acquire half-open ticket.
    br.record_failure("a", "invalid_request", t)    # HTTP 400 is not counted.
    assert br.state("a", t) == "half_open", "HTTP 400 must not change breaker state"
    assert br.allow("a", t + 1) is True, "An uncounted failure retained its half-open ticket"


def test_retry_after_sets_the_exact_reopen_time(tmp_path):
    """Use upstream Retry-After to reopen admission rather than guessing with short breaker cooldown.

    Subscription quota uses a rolling 5h window; exhausted 429 includes `Retry-After` = seconds until reset
    (measured 3189). This leg has no windows or quota ban point, so the breaker must enforce it; guessed backoff
    would repeatedly collide with 429 before reset. Retry-After makes the due probe occur
    just after reset, with that first call beginning the new 5h period.
    """
    codex = provider("codex", billing="plan", windows=[])
    cfg, r, led, qm, aff, br = build(tmp_path, [codex], [("codex", "m")])
    now = 1_000_000.0
    r.on_error(codex, "quota_exhausted", 3189.0, now=now)

    assert br.state("codex", now) == "open", "Honor the upstream’s declared recovery time"
    assert br.allow("codex", now + 3188) is False, "Cooldown does not reach the Retry-After deadline"
    assert br.allow("codex", now + 3190) is True, "Admit the single due probe now"


def test_official_quota_exhaustion_uses_retry_after_with_real_windows(tmp_path):
    """Configuring official 5h/weekly windows must not bypass the codex cooldown.

    `Router.on_error` used to branch on `spec.windows`; once official windows were added,
    it would only write a local exhausted marker. `QuotaManager` intentionally ignores local
    markers for official sources, so the next request would hit codex again immediately.
    """
    codex = provider("codex", windows=[
        WindowSpec("5h", 18000, 100.0, "rolling"),
        WindowSpec("7d", 604800, 100.0, "rolling"),
    ])
    codex = replace(codex, usage=UsageEndpointSpec(
        path="/v0/management/auth-files",
        format="cpa_management",
        auth_file="/tmp/management-key",
        window_map={"primary": "5h", "secondary": "7d"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [codex], [("codex", "m")])
    now = 1_000_000.0

    r.on_error(codex, "quota_exhausted", 3189.0, now=now)
    assert br.allow("codex", now + 3188) is False
    assert br.allow("codex", now + 3190) is True


def test_official_quota_without_retry_after_waits_until_cached_five_hour_reset(tmp_path):
    """Without Retry-After, use CPA’s 5h reset-at rather than adding another full window to the 429 time."""
    codex = provider("codex", windows=[
        WindowSpec("5h", 18000, 100.0, "rolling"),
        WindowSpec("7d", 604800, 100.0, "rolling"),
    ])
    codex = replace(codex, usage=UsageEndpointSpec(
        path="/v0/management/auth-files", format="cpa_management",
        auth_file="/tmp/management-key",
        window_map={"primary": "5h", "secondary": "7d"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [codex], [("codex", "m")])
    now = 1_000_000.0
    reset_at = now + 4 * 3600 + 17 * 60
    qm.note_official(
        codex.ledger_key, "5h", limit=100.0, used=14.0,
        reset_at=reset_at, percent=14.0, fetched_at=now,
    )
    qm.note_official(
        codex.ledger_key, "7d", limit=100.0, used=54.0,
        reset_at=now + 5 * 86400, percent=54.0, fetched_at=now,
    )

    r.on_error(codex, "quota_exhausted", None, now=now)
    assert br.allow("codex", reset_at - 1) is False
    assert br.allow("codex", reset_at + 1) is True
    assert br._st["codex"]["opened_until"] == pytest.approx(reset_at)


def test_official_quota_without_retry_after_uses_a_short_fallback(tmp_path):
    """Without upstream Retry-After, use a short fallback and let official 5h/7d readings control longer waits.

    The next 5h timer begins only after a post-reset call; longer bans delay
    that timer and recovery itself. Fallback therefore bans only 600s; subsequent
    waiting follows CPA official 5h/weekly percentages, without recording 600s as a long quota ban.
    """
    codex = provider("codex", windows=[
        WindowSpec("5h", 18000, 100.0, "rolling"),
        WindowSpec("7d", 604800, 100.0, "rolling"),
    ])
    codex = replace(codex, usage=UsageEndpointSpec(
        path="/v0/management/auth-files", format="cpa_management",
        auth_file="/tmp/management-key",
        window_map={"primary": "5h", "secondary": "7d"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [codex], [("codex", "m")])
    now = 1_000_000.0
    r.on_error(codex, "quota_exhausted", None, now=now)

    assert br.state("codex", now) == "open", "Exhaustion must ban immediately"
    assert br.allow("codex", now + 599) is False
    assert br.allow("codex", now + 601) is True, "Missing Retry-After must not delay fallback for 5h"


def test_live_readout_overrides_the_upstream_quota_sentence(tmp_path):
    """Historical 2026-10-28 local Antigravity sample had contradictory simultaneous readings.

        Inference 429 -> "You have exhausted your capacity on gemini-3.8-flash-tiered.
                    Quota will reset after 2h0m0s."
        `/account-limits` → gemini-3.8-flash-tiered remaining=100%,
                            modelRateLimits.isRateLimited=false

    Google’s message described server capacity overload, translated by the proxy as quota exhaustion.
    Blindly banning for two hours disables a full-quota leg locally, appearing as tier one exhausted while
    tier two has quota but is never used.

    Criterion: for channels declaring `live_readout` with fresh actual remaining quota, reduce the ban
    to transient short cooldown, never the upstream’s two-hour deadline.
    """
    gem = provider("gem", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    gem = replace(gem, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        live_readout=True, window_map={"quota": "quota"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [gem], [("gem", "m")])
    now = 1_000_000.0
    qm.note_official(gem.ledger_key, "quota", limit=100.0, used=0.0,
                     reset_at=now + 2 * 3600, percent=0.0, fetched_at=now)

    r.on_error(gem, "quota_exhausted", 7200.0, now=now)

    # Retry-After=7200s but fresh readings show quota, so yield only one second,
    # without provider breaker failure that could disable the whole tier under concurrent requests.
    from orchestra.router.router import CAPACITY_SHED_COOLDOWN_S

    assert br.state("gem", now) == "open"
    assert br._st["gem"]["opened_until"] == pytest.approx(now + CAPACITY_SHED_COOLDOWN_S)

    # Repeated shedding stays one second, not exponential growth to 900s; rereads/requests revalidate.
    for _ in range(5):
        r.on_error(gem, "quota_exhausted", 7200.0, now=now)
    assert br._st["gem"]["opened_until"] == pytest.approx(now + CAPACITY_SHED_COOLDOWN_S)
    assert br.allow("gem", now + 2) is True, "Allow another probe after the one-second capacity yield"


def test_live_readout_flag_absent_keeps_the_upstream_sentence(tmp_path):
    """Negative criterion: channels without `live_readout` retain exact previous behavior.

    Otherwise this change would loosen every channel relying on precise Retry-After bans,
    which are essential for Codex 5h windows; see test_retry_after_sets_the_exact above.
    """
    codex = provider("codex", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    codex = replace(codex, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        window_map={"quota": "quota"},          # No live_readout.
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [codex], [("codex", "m")])
    now = 1_000_000.0
    qm.note_official(codex.ledger_key, "quota", limit=100.0, used=0.0,
                     reset_at=now + 2 * 3600, percent=0.0, fetched_at=now)

    r.on_error(codex, "quota_exhausted", 7200.0, now=now)
    assert br._st["codex"]["opened_until"] == pytest.approx(now + 7200.0)


def test_transient_plan_failure_blocks_paid_last_resort_during_capacity_shed(tmp_path):
    """Transient one-second capacity shedding never authorizes paid fallback; engine performs bounded rescue."""
    gem = provider("gem", billing="plan", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    gem = replace(gem, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        live_readout=True, window_map={"quota": "quota"},
    ))
    ds = replace(provider("ds", billing="payg", windows=[]), last_resort=True)
    cfg, r, led, qm, aff, br = build(tmp_path, [gem, ds], [("gem", "m"), ("ds", "m")])
    now = 1_000_000.0
    qm.note_official(gem.ledger_key, "quota", limit=100.0, used=0.0,
                     reset_at=now + 2 * 3600, percent=0.0, fetched_at=now)

    # 1. Simulate upstream 429 capacity shedding with actual live remaining quota: one-second cooldown.
    r.on_error(gem, "quota_exhausted", 7200.0, now=now)
    assert br.transiently_open("gem", now) is True

    # 2. Paid last_resort stays blocked; NoProviderAvailable reaches engine rescue.
    with pytest.raises(NoProviderAvailable) as exc:
        r.select(req("s1"), now=now)
    assert "PAYG disabled: Plan exhaustion unconfirmed or transient failures remain" in str(exc.value)

    # 3. After 1.5s, select plan again automatically without cash spending.
    d = r.select(req("s1"), now=now + 1.5)
    assert d.provider.id == "gem"



def test_stale_live_readout_does_not_override_the_upstream(tmp_path):
    """Stale readings cannot override upstream; treating old data as fresh is worse than another ban.

    Not overriding still does not mean copying a two-hour ban: this channel retains `live_readout`,
    and its next refresh, normally 300s, will restore actual state, so cap fallback waiting too.
    """
    gem = provider("gem", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    gem = replace(gem, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        live_readout=True, stale_after_s=60.0, window_map={"quota": "quota"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [gem], [("gem", "m")])
    now = 1_000_000.0
    qm.note_official(gem.ledger_key, "quota", limit=100.0, used=0.0,
                     reset_at=now + 2 * 3600, percent=0.0, fetched_at=now - 3600)

    r.on_error(gem, "quota_exhausted", 7200.0, now=now)
    from orchestra.router.router import QUOTA_BLIND_COOLDOWN_S

    assert br.state("gem", now) == "open", "Old readings do not prove quota remains now; still ban"
    assert br._st["gem"]["opened_until"] == pytest.approx(now + QUOTA_BLIND_COOLDOWN_S)
    assert br._st["gem"]["opened_until"] < now + 7200.0


def test_live_readout_channel_caps_the_upstream_ban(tmp_path):
    """Upstream Retry-After may contradict actual inference; readout channels back off briefly then measure again."""
    from orchestra.router.router import QUOTA_BLIND_COOLDOWN_S

    gem = provider("gem", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    gem = replace(gem, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        live_readout=True, window_map={"quota": "quota"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [gem], [("gem", "m")])
    now = 1_000_000.0
    # Measured shape: while rate-limited, `limits.remainingFraction` remains near 1, while `isRateLimited=true`
    # parsing yields percent=100, the case where readings agree with upstream.
    qm.note_official(gem.ledger_key, "quota", limit=100.0, used=100.0,
                     reset_at=now + 2 * 3600, percent=100.0, fetched_at=now)

    r.on_error(gem, "quota_exhausted", 7200.0, now=now)
    assert br._st["gem"]["opened_until"] == pytest.approx(now + QUOTA_BLIND_COOLDOWN_S)
    assert br._st["gem"]["opened_until"] < now + 7200.0


def test_probe_slot_expires_so_a_leaked_ticket_cannot_freeze_a_leg(tmp_path):
    """Fallback: a consumed ticket with no return` probe_ttl_s` must expire automatically after

    Relying only on record_* to return tickets leaves unreported outcomes permanently blocked;
    this control acquires without returning, yielding permanent False in the old implementation.
    """
    br = Breaker(failure_threshold=3, cooldown_s=30.0, probe_ttl_s=300.0)
    now = 1_000_000.0
    for _ in range(3):
        br.record_failure("a", "server_error", now)

    t = now + 31
    assert br.allow("a", t) is True              # Acquire and never return.
    assert br.allow("a", t + 1) is False, "Ticket remains held; do not admit a second probe"
    assert br.allow("a", t + 301) is True, "Leaked ticket did not expire, permanently disabling this leg"


# --------------------------------------------------------------------------- pacing

def test_pacing_prefers_underused_fixed_window(tmp_path):
    import datetime

    # Fixed weekly window far after Monday: 80% time elapsed, a only 10% used.
    monday = datetime.datetime(2026, 10, 5, 0, 0)
    now = (monday + datetime.timedelta(days=6)).timestamp()
    a = provider("a", windows=[WindowSpec("7d", 604800, 1000.0, "fixed")])
    b = provider("b", windows=[WindowSpec("7d", 604800, 1000.0, "fixed")])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    led.record("a", 100.0, now=now)      # 10%
    led.record("b", 800.0, now=now)      # 80%
    assert r.pacing_debt(a, now) > r.pacing_debt(b, now)
    d = r.select(req("s_new"), now=now)
    assert d.provider.id == "a", "Unused weekly quota expires, so prefer underused plans for new sessions"


def test_rolling_windows_contribute_zero_pacing(tmp_path):
    a = provider("a", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a], [("a", "m")])
    assert r.pacing_debt(a, time.time()) == 0.0


def test_live_readout_channel_never_escalates_past_the_cap(tmp_path):
    """Repeated 5xx must not grow live-readout channel cooldown to 900s.

    Historical 2026-10-28 Google per-model rate limiting used `actualResetMs: 300000`(a five-minute window),
    while exponential breaker 30/60/.../900s disabled a full-quota leg for 15 minutes,
    `./gw.sh gemini` reporting both legs open despite available quota.
    """
    from orchestra.router.router import LIVE_READOUT_COOLDOWN_S

    gem = provider("gem", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    gem = replace(gem, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        live_readout=True, window_map={"quota": "quota"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [gem], [("gem", "m")])
    now = time.time()
    for _ in range(3):
        r.on_error(gem, "server_error", None, now=now)
    t = now
    for _ in range(8):
        t = br._st["gem"]["opened_until"] + 1.0
        assert br.allow("gem", t) is True          # Half-open.
        r.on_error(gem, "server_error", None, now=t)
        assert br._st["gem"]["cooldown"] <= LIVE_READOUT_COOLDOWN_S
        assert br._st["gem"]["opened_until"] == pytest.approx(t + LIVE_READOUT_COOLDOWN_S)


def test_channel_without_live_readout_still_escalates_to_max(tmp_path):
    """Negative control: channels without live readings still grow to `max_cooldown_s`; do not loosen every channel incidentally."""
    plain = provider("plain", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    cfg, r, led, qm, aff, br = build(tmp_path, [plain], [("plain", "m")])
    now = time.time()
    for _ in range(3):
        r.on_error(plain, "server_error", None, now=now)
    t = now
    for _ in range(10):
        t = br._st["plain"]["opened_until"] + 1.0
        assert br.allow("plain", t) is True
        r.on_error(plain, "server_error", None, now=t)
    assert br._st["plain"]["cooldown"] == pytest.approx(br.max_cooldown_s)


def test_capacity_shed_ignores_windows_the_endpoint_does_not_cover(tmp_path):
    """Official 5h readings without 7d coverage must not make capacity-shedding detection permanently false.

    Historical 2026-10-28 E2E had both configured windows while `usage.window_map` Only
    `{quota: 5h}` and old criteria required every window fresh, `capacity_shed()` leaving this permanently False,
    never entering shedding and reverting to HTTP 400 plus long bans.
    """
    gem = provider("gem", windows=[WindowSpec("5h", 18000, 100.0, "rolling"),
                                   WindowSpec("7d", 604800, 1000.0, "fixed")])
    gem = replace(gem, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        live_readout=True, window_map={"quota": "5h"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [gem], [("gem", "m")])
    now = 1_000_000.0
    qm.note_official(gem.ledger_key, "5h", limit=100.0, used=1.0,
                     reset_at=now + 3600, percent=1.0, fetched_at=now)
    assert r.capacity_shed(gem, now) is True

    # Negative control: the covered window is nearly full, so this is not capacity shedding.
    qm.note_official(gem.ledger_key, "5h", limit=100.0, used=99.0,
                     reset_at=now + 3600, percent=99.0, fetched_at=now)
    assert r.capacity_shed(gem, now) is False

    # Negative control: stale readings cannot justify optimism.
    qm.note_official(gem.ledger_key, "5h", limit=100.0, used=1.0,
                     reset_at=now + 3600, percent=1.0, fetched_at=now - 86400)
    assert r.capacity_shed(gem, now) is False


def test_live_readout_auth_breaker_is_capped(tmp_path):
    """Transient upstream auth 401 on a live-readout channel must not impose 900s cooldown.

    Antigravity once returned OAuth token 401 then same-model direct 200; default AUTH
    banned for 900s, and sticky 503 also hid healthy backups. Only live
    readout channels cap this at 120s; static credential errors retain long cooldown.
    """
    gem = provider("gem", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    gem = replace(gem, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        live_readout=True, window_map={"quota": "quota"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [gem], [("gem", "m")])
    now = 1_000_000.0
    for _ in range(3):
        r.on_error(gem, AUTH, None, now=now)
    from orchestra.router.router import LIVE_READOUT_COOLDOWN_S

    assert br.state("gem", now) == "open"
    assert br._st["gem"]["opened_until"] == pytest.approx(now + LIVE_READOUT_COOLDOWN_S)


def test_non_live_readout_auth_breaker_keeps_long_cooldown(tmp_path):
    """Negative control: static credential errors retain max_cooldown; do not broaden scope."""
    plain = provider("plain", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    cfg, r, led, qm, aff, br = build(tmp_path, [plain], [("plain", "m")])
    now = 1_000_000.0
    for _ in range(3):
        r.on_error(plain, AUTH, None, now=now)
    assert br._st["plain"]["opened_until"] == pytest.approx(now + br.max_cooldown_s)
