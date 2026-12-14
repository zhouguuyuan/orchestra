"""Quota-block policy and Router integration.

Test both sides: selection of A must change when the decisive premise changes.
An A-only assertion would still pass an implementation that always picks the first candidate.

Use mental arithmetic: monthly 60 is normalized 1.0, quantum 0.2 makes a full block $12,
matching five-hour capacity and OpenCode Go’s 20%/50%/100% window shape.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.policy import ActivationPolicy, Allocation, blocks_in
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore, scope_key
from orchestra.router.breaker import Breaker
from orchestra.router.router import NoProviderAvailable, Router
from orchestra.types import (
    ControlConfig,
    GatewayRequest,
    ModelSpec,
    ProviderSpec,
    WindowSpec,
)

NOW = 1_700_000_000.0
Q = 0.2

GO_WINDOWS = (
    WindowSpec("5h", 18000, 12.0, "rolling"),
    WindowSpec("7d", 604800, 30.0, "fixed"),
    WindowSpec("30d", 2592000, 60.0, "fixed"),
)

# Enable quantization and disable lifecycle draining (drain=0) to isolate block accounting;
# mixing DRAINING would introduce another cause for rejection.
QCTRL = ControlConfig(
    drain_headroom=0.0, recover_headroom=0.0, pool_capacity_low=0,
    activation_quantum=Q, fragment_floor=0.5,
)


def go(
    pid: str, *, windows=GO_WINDOWS, quantum=None, floor=None, tier=99,
) -> ProviderSpec:
    return ProviderSpec(
        id=pid, adapter="anthropic", base_url="http://x", api_key_env="K",
        cache_domain=f"dom_{pid}", billing="plan", tier=tier,
        models={"m": ModelSpec(name="m", capabilities=frozenset(), context=1000)},
        windows=tuple(windows),
        activation_quantum=quantum, fragment_floor=floor,
    )


def payg(pid: str = "p") -> ProviderSpec:
    return ProviderSpec(
        id=pid, adapter="anthropic", base_url="http://x", api_key_env="K",
        cache_domain=f"dom_{pid}", billing="payg",
        models={"m": ModelSpec(name="m", capabilities=frozenset(), context=1000)},
    )


def free(pid: str = "f") -> ProviderSpec:
    spec = payg(pid)
    return ProviderSpec(
        id=spec.id, adapter=spec.adapter, base_url=spec.base_url,
        api_key_env=spec.api_key_env, cache_domain=spec.cache_domain,
        billing="free", models=spec.models,
    )


def mk(tmp_path, providers, targets, control=QCTRL):
    cfg = GatewayConfig(
        providers={p.id: p for p in providers},
        aliases={"smart": AliasSpec("smart", tuple(targets))},
        control=control,
    )
    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    for p in providers:
        qm.register(p)
    r = Router(cfg, qm, AffinityStore(), Breaker(failure_threshold=3, cooldown_s=60.0))
    return r, qm


def used(qm: QuotaManager, pid: str, window: str, value: float) -> None:
    """Set window usage through official overrides of the local ledger."""
    limit = next(w.limit for w in qm.spec(pid).windows if w.name == window)
    qm.note_official(pid, window, limit=limit, used=value, reset_at=NOW + 999_999)


def req(session="s1", *, est=1.0):
    return GatewayRequest(
        model_alias="smart", session_id=session, required_capabilities=frozenset(),
        estimated_usage=est, protocol="anthropic",
    )


def alloc_of(r: Router, qm: QuotaManager, pid: str) -> Allocation:
    spec = r.cfg.providers[pid]
    return r.policy.evaluate(spec, qm.snapshots(spec, NOW))


# --------------------------------------------------------------------------- Block accounting

def test_one_block_equals_the_smallest_window_when_windows_are_in_proportion(tmp_path):
    """5h=12 / 7d=30 / 30d=60 with Q=0.2 gives two whole weekly blocks and a 10% fragment.

    This explains why 50% weekly quota is not one schedulable resource: two blocks run,
    but the last 10% cannot fill a block. Reporting 2.5 or three would invalidate that conclusion.
    """
    r, qm = mk(tmp_path, [go("a")], [("a", "m")])
    alloc = alloc_of(r, qm, "a")
    assert alloc.capacity == pytest.approx(0.2, abs=1e-12)
    assert (alloc.full_blocks, alloc.future_blocks) == (1, 2)
    assert alloc.fragment == pytest.approx(0.0, abs=1e-12)
    assert alloc.activatable and alloc.emergency_ok


def test_float_division_does_not_cost_a_whole_block():
    """IEEE754 represents 0.6/0.2 as 2.9999999999999996.

    Floor would return two instead of three; test both boundaries:
    0.59 must still yield two so tolerance cannot shift the whole threshold.
    """
    assert blocks_in(0.6, 0.2) == 3
    assert blocks_in(0.59, 0.2) == 2
    assert blocks_in(0.2, 0.2) == 1, "Exactly one block must count as one, not zero"


def test_fragment_is_the_remainder_not_the_modulo(tmp_path):
    """Fragment = H minus block_count*Q, not H mod Q.

    Floating-point versions differ:`0.6 mod 0.2` = 0.19999999999999998 fabricates
    an entire 0.2 fragment despite no real funds remaining there.
    """
    one = (WindowSpec("m", 2592000, 10.0, "fixed"),)
    r, qm = mk(tmp_path, [go("a", windows=one)], [("a", "m")])
    used(qm, "a", "m", 4.0)                      # Remaining 6/10 gives H=0.6.
    alloc = alloc_of(r, qm, "a")
    assert alloc.full_blocks == 3
    assert alloc.fragment == pytest.approx(0.0, abs=1e-12), (
        f"Fragment incorrectly calculated as {alloc.fragment!r} with no actual funds behind it"
    )


def test_short_window_decides_now_and_long_window_decides_runway(tmp_path):
    """Two scales: short windows determine activation now, long windows determine runway.

    Halving the five-hour window drops full_blocks from one to zero while long-window runway stays unchanged;
    this captures why 8% short-window headroom is not worth activation despite ample longer windows.
    Conversely, changing monthly headroom must change runway, proving it is connected.
    """
    r, qm = mk(tmp_path, [go("a")], [("a", "m")])
    used(qm, "a", "30d", 40.0)                   # Monthly remaining 20/60: one block.
    before = alloc_of(r, qm, "a")
    assert (before.full_blocks, before.future_blocks) == (1, 1), before

    used(qm, "a", "5h", 6.0)                     # Five-hour remaining: half a block.
    after = alloc_of(r, qm, "a")
    assert after.full_blocks == 0, "Empty short window still reports a full block"
    assert after.future_blocks == 1, (
        "Short-window changes incorrectly changed long-window runway"
    )

    used(qm, "a", "30d", 50.0)                   # Consume another monthly block.
    assert alloc_of(r, qm, "a").future_blocks == 0, (
        "Long-window change did not change runway, invalidating the prior stability evidence"
    )


def test_emergency_floor_boundary_is_inclusive(tmp_path):
    """Emergency threshold is inclusive: exactly half qualifies, slightly less does not.

    Test both sides; positive-only tests would pass an always-eligible zero threshold.
    """
    r, qm = mk(tmp_path, [go("a")], [("a", "m")])
    used(qm, "a", "5h", 6.0)                      # Half remains: H=0.1=floor*Q.
    at = alloc_of(r, qm, "a")
    assert (at.capacity, at.min_fragment) == (pytest.approx(0.1), pytest.approx(0.1))
    assert at.emergency_ok and not at.activatable

    used(qm, "a", "5h", 6.6)                      # H=0.09 < 0.1
    below = alloc_of(r, qm, "a")
    assert below.capacity == pytest.approx(0.09)
    assert not below.emergency_ok, f"{below} Slightly insufficient capacity was accepted"


def test_order_key_is_lexicographic_not_a_weighted_sum():
    """Lexicographic order: full block, future blocks, then absolute remaining.

    Fix the shape of this sort key: a weighted sum such as 0.5*blocks+0.01*runway
    would let the second candidate win despite inability to finish one block, which must be rejected.
    """
    def alloc(blocks: int, future: int, cap: float) -> Allocation:
        return Allocation("x", Q, cap, blocks, 0.0, future, 0.5)

    full = alloc(1, 1, 0.20)
    rich_fragment = alloc(0, 9, 0.19)
    assert max([full, rich_fragment], key=lambda a: a.key) is full

    short_runway = alloc(1, 1, 0.20)
    long_runway = alloc(1, 4, 0.20)
    assert max([short_runway, long_runway], key=lambda a: a.key) is long_runway

    lean = alloc(1, 2, 0.20)
    fat = alloc(1, 2, 0.90)
    assert max([lean, fat], key=lambda a: a.key) is fat


def test_zero_quantum_and_no_windows_mean_not_quantized(tmp_path):
    """Two opt-outs: global zero quantum and channels without windows.

    Windowless channels must opt out because block accounting is a function of window limits;
    without windows every computed block number would be invented.
    """
    r, qm = mk(tmp_path, [go("a")], [("a", "m")])
    spec_a = r.cfg.providers["a"]
    assert r.policy.evaluate(spec_a, qm.snapshots(spec_a, NOW)) is not None  # Windows provide accounting evidence.
    # Missing readings also return to score selection: unknown windows are not full,
    # and computing remaining blocks from unknown would invent data.
    assert r.policy.evaluate(spec_a, []) is None
    no_win = go("b", windows=())
    assert r.policy.evaluate(no_win, qm.snapshots(no_win, NOW)) is None
    off = ActivationPolicy(0.0, 0.5)
    spec = go("c")
    assert off.evaluate(spec, qm.snapshots(spec, NOW)) is None


# --------------------------------------------------------------------------- Router wiring

def test_active_plan_keeps_taking_new_sessions_until_it_really_cannot(tmp_path):
    """Stickiness > Load balancing retains a current upstream that can still accept new sessions.

    Three stages: cold-select a, then half a block remains but usable so new sessions
    still use a through affinity; only when a is unusable switch to b.
    The middle stage distinguishes this behavior from recomputing scores every time.
    """
    r, qm = mk(tmp_path, [go("a"), go("b")], [("a", "m"), ("b", "m")])

    d1 = r.select(req("s1"), now=NOW)
    assert d1.provider.id == "a", d1.reason
    assert d1.reason.startswith("plan-activate"), d1.reason

    used(qm, "a", "5h", 6.0)                     # a has half a block: zero complete blocks.
    d2 = r.select(req("s2"), now=NOW)            # New session.
    assert d2.provider.id == "a", "Changed upstream despite its ability to accept new sessions"
    assert d2.reason == "plan-sticky-active", d2.reason

    # Positive control: without affinity, score selects emptier b, proving retention is due to affinity.
    a_spec, b_spec = r.cfg.providers["a"], r.cfg.providers["b"]
    m = a_spec.models["m"]
    assert r.score(b_spec, m, req("s2"), NOW) > r.score(a_spec, m, req("s2"), NOW), (
        "Candidate scores do not differ, so retention does not establish affinity"
    )

    used(qm, "a", "5h", 12.0)                    # a’s five-hour window exhausted.
    d3 = r.select(req("s3"), now=NOW)
    assert d3.provider.id == "b", f"a is unusable but was not replaced:{d3.reason}"
    assert d3.reason.startswith("plan-activate"), d3.reason


def test_cold_path_prefers_the_longer_runway_over_the_fatter_remaining(tmp_path):
    """When both cold-path candidates have full blocks, compare future block runway, not raw remaining.

    Fresh b has two runway blocks; a has 15 weekly remaining and one runway block, while both fill one block.
    This differs from choosing the emptier account by absolute amount;
    the case requires the opposite outcome.
    """
    r, qm = mk(tmp_path, [go("a"), go("b")], [("a", "m"), ("b", "m")])
    used(qm, "a", "7d", 15.0)                    # a weekly remaining15: capacity0.25/runway1.
    a_alloc, b_alloc = alloc_of(r, qm, "a"), alloc_of(r, qm, "b")
    assert (a_alloc.full_blocks, a_alloc.future_blocks) == (1, 1)
    assert (b_alloc.full_blocks, b_alloc.future_blocks) == (1, 2)
    assert a_alloc.capacity == b_alloc.capacity, "Unequal capacities would prevent attributing the selection to runway"

    d = r.select(req("s1"), now=NOW)
    assert d.provider.id == "b", d.reason
    assert d.reason == "plan-activate blocks=1 future=2 cap=0.2000", d.reason


def test_a_below_floor_fragment_does_not_trigger_payg(tmp_path):
    """Below-block capacity below the fragment threshold is not confirmed exhaustion and cannot enable PAYG.

    The positive boundary below still requires exactly half a block to qualify.
    """
    r, qm = mk(tmp_path, [go("a"), payg()], [("a", "m"), ("p", "m")])

    used(qm, "a", "5h", 6.6)                     # H=0.09 < half-block threshold 0.10
    with pytest.raises(NoProviderAvailable, match="PAYG disabled"):
        r.select(req("s1"), now=NOW)

    used(qm, "a", "5h", 6.0)                     # H=0.10, exactly half a block.
    d2 = r.select(req("s2"), now=NOW)
    assert d2.provider.id == "a", f"Half-block fragment was skipped:{d2.reason}"
    assert d2.reason == "plan-fragment cap=0.1000 floor=0.1000", d2.reason


def test_tier_order_precedes_priority_and_falls_through_one_tier_at_a_time(tmp_path):
    first = replace(go("first", tier=1), priority=-5000)
    second = replace(go("second", tier=2), priority=-9000)
    third = replace(go("third", tier=3), priority=5000)
    targets = [(p.id, "m") for p in (first, second, third)]
    r, _ = mk(tmp_path, [first, second, third], targets)

    initial = r.select(req("s1"), now=NOW)
    assert initial.provider.id == "first", initial.reason

    for offset in range(3):
        r.breaker.record_failure("first", "server_error", NOW + offset)
    second_pick = r.select(req("s2"), now=NOW + 3)
    assert second_pick.provider.id == "second", second_pick.reason

    for offset in range(3):
        r.breaker.record_failure("second", "server_error", NOW + 3 + offset)
    third_pick = r.select(req("s3"), now=NOW + 6)
    assert third_pick.provider.id == "third", third_pick.reason


def test_free_fallback_is_available_while_a_plan_is_cooling_down(tmp_path):
    plan, fallback = go("a"), free("f")
    r, qm = mk(
        tmp_path, [plan, fallback], [("a", "m"), ("f", "m")]
    )
    r.breaker.record_failure("a", "server_error", NOW)
    r.breaker.record_failure("a", "server_error", NOW + 1)
    r.breaker.record_failure("a", "server_error", NOW + 2)

    decision = r.select(req("s1"), now=NOW + 3)

    assert decision.provider.id == "f", decision.reason
    assert decision.reason == "free-fallback"

    paid_router, _ = mk(
        tmp_path / "paid", [go("b"), payg("p")], [("b", "m"), ("p", "m")]
    )
    for offset in range(3):
        paid_router.breaker.record_failure(
            "b", "server_error", NOW + offset
        )
    with pytest.raises(NoProviderAvailable, match="PAYG disabled"):
        paid_router.select(req("s2"), now=NOW + 3)


def test_last_resort_paid_leg_may_run_while_a_plan_is_cooling_down(tmp_path):
    """`last_resort: true` paid fallback may cover temporary Plan failures while retaining spending gates.

    Same scenario, different authorization premise: ordinary paid fallback is blocked until
    Plan exhaustion is confirmed (503 above); only explicit last_resort
    permits it, with identifiable reasons rather than masquerading as free fallback.
    """
    plan = go("a")
    paid = replace(payg("p"), last_resort=True)
    r, _ = mk(tmp_path, [plan, paid], [("a", "m"), ("p", "m")])
    for offset in range(3):
        r.breaker.record_failure("a", "server_error", NOW + offset)

    decision = r.select(req("s1"), now=NOW + 3)
    assert decision.provider.id == "p", decision.reason
    assert decision.reason == "last-resort", decision.reason


def test_last_resort_is_forced_when_every_other_candidate_is_cooling(tmp_path):
    """When every other candidate is unavailable, the final tier may bypass its own breaker for this one attempt.

    In the 2026-10-24 incident, all Plans cooled down and fallback had opened from earlier failures,
    so the gateway returned 503 and ended dependent client sessions. One further upstream attempt
    could still succeed; the next negative control ensures healthy Plans are never bypassed.
    """
    plan = go("a")
    paid = replace(payg("p"), last_resort=True)
    r, _ = mk(tmp_path, [plan, paid], [("a", "m"), ("p", "m")])
    for offset in range(3):
        r.breaker.record_failure("a", "server_error", NOW + offset)
    r.breaker.open_for("p", 600.0, NOW)          # Fallback breaker is also open.

    decision = r.select(req("s1"), now=NOW + 3)
    assert decision.provider.id == "p", decision.reason
    assert decision.reason == "last-resort-forced", decision.reason


def test_last_resort_does_not_bypass_a_healthy_plan(tmp_path):
    """Negative control: available Plan quota must prevent paid fallback entirely.

    Without it, indiscriminate last_resort selection could pass the preceding case.
    """
    plan = go("a")
    paid = replace(payg("p"), last_resort=True)
    r, _ = mk(tmp_path, [plan, paid], [("a", "m"), ("p", "m")])

    decision = r.select(req("s1"), now=NOW)
    assert decision.provider.id == "a", decision.reason


def test_a_plan_without_block_accounting_is_not_a_fragment(tmp_path):
    """An unquantized Plan is not a fragment and precedes fragment candidates.

    Test both sides: a has a qualifying half-block fragment while g has no windows;
    select g when present and a when absent, proving a is genuinely eligible.
    """
    targets = [("a", "m"), ("g", "m")]
    r, qm = mk(tmp_path, [go("a"), go("g", windows=())], targets)
    used(qm, "a", "5h", 6.0)
    d = r.select(req("s1"), now=NOW)
    assert d.provider.id == "g", f"Unused whole-capacity channel ranked behind a fragment:{d.reason}"

    r2, qm2 = mk(tmp_path, [go("a")], [("a", "m")])
    used(qm2, "a", "5h", 6.0)
    d2 = r2.select(req("s1"), now=NOW)
    assert d2.provider.id == "a" and d2.reason.startswith("plan-fragment"), d2.reason


def test_hot_path_skips_block_accounting_and_scoring(tmp_path, monkeypatch):
    """Pointer hits recompute neither block accounting nor scores.

    Scope matters: admission still reads the ledger for expiration/draining/breakers
    when allocating new sessions, as required by the updated 8313 criterion.
    This is correctness, not a zero-I/O hot-path claim. Only second-candidate block accounting
    and all scores are skipped when the pointer hits.

    Conversely, a’s exhaustion must restart evaluation;
    a constant evaluate implementation must not pass.
    """
    r, qm = mk(tmp_path, [go("a"), go("b")], [("a", "m"), ("b", "m")])
    evals: list[str] = []
    scores: list[str] = []
    real_eval, real_score = r.policy.evaluate, r.score

    monkeypatch.setattr(
        r.policy, "evaluate",
        lambda spec, snaps: (evals.append(spec.id), real_eval(spec, snaps))[1],
    )
    monkeypatch.setattr(
        r, "score",
        lambda spec, model, req_, now=None: (
            scores.append(spec.id), real_score(spec, model, req_, now)
        )[1],
    )

    r.select(req("s1"), now=NOW)                 # Cold path.
    assert evals == ["a", "b"], f"Cold path must evaluate each quantized candidate:{evals}"
    assert scores == [], "Full-block choices must not fall back to score"

    evals.clear()
    d = r.select(req("s2"), now=NOW)             # Hot path.
    assert d.reason == "plan-sticky-active"
    assert (evals, scores) == ([], []), f"Hot path still evaluated: evals={evals} scores={scores}"

    used(qm, "a", "5h", 12.0)
    evals.clear()
    r.select(req("s3"), now=NOW)
    assert evals, "a became unusable without cold-path reevaluation; active pointer would be hardcoded"


def test_default_control_config_keeps_the_old_score_behaviour(tmp_path):
    """Default zero quantum preserves prior score-only behavior without an active pointer.

    This is the compatibility criterion: changing the default to > 0 would silently change every existing deployment’s selection
    overnight without any error.
    """
    r, qm = mk(tmp_path, [go("a"), go("b")], [("a", "m"), ("b", "m")], control=ControlConfig())
    assert r.policy.default_quantum == 0.0
    used(qm, "a", "5h", 6.0)
    d = r.select(req("s1"), now=NOW)
    assert d.reason.startswith("plan-select score="), d.reason
    assert d.provider.id == "b", "Changing quota changed score behavior"
    assert r._active_plan is None, "Disabled quantization must not retain an active pointer"


def test_sticky_session_installs_the_active_pointer(tmp_path):
    """Existing-session affinity sets the active pointer, avoiding unnecessary new-session cold evaluation.

    Without the pointer, the new session must use the cold path rather than plan-sticky-active,
    so the following assertion actually tests pointer initialization.
    """
    r, qm = mk(tmp_path, [go("a"), go("b")], [("a", "m"), ("b", "m")])
    # Affinity keys are session*entry alias (affinity.scope_key); super/sub maintain separate
    # bindings for one session without overwriting each other.
    r.affinity.bind(scope_key("s-old", "smart"), "b", "dom_b", "m", NOW)
    d = r.select(req("s-old"), now=NOW)
    assert d.provider.id == "b" and d.reason.startswith("sticky"), d.reason
    assert r._active_plan == "b"

    d2 = r.select(req("s-new"), now=NOW)
    assert (d2.provider.id, d2.reason) == ("b", "plan-sticky-active"), d2.reason


def test_source_worked_example_go1_to_go4_picks_the_longest_runway(tmp_path):
    """Reproduce the four-Go example from source 9594 §13/§14 as a conformance criterion.

    Source remaining quotas: monthly M=100, Q=0.20M, one block=20:

        Go1  5h/week/month =20/10/60  -> H=10 -> zero full blocks, fragment
        Go2  5h/week/month =20/30/70  -> H=20 -> one block, runway=min(floor(30/20),floor(70/20))=1
        Go3  5h/week/month =15/50/80  -> H=15 -> zero full blocks, fragment
        Go4  5h/week/month =20/50/100 -> H=20 -> one block, runway=min(floor(50/20),floor(100/20))=2

    Only Go2/Go4 are normal candidates and Go4 wins on longer runway,
    not Go3 with ample monthly quota but insufficient short-window capacity.
    This is the sole external worked example here; changing selection priority must make it fail.
    """
    W = (WindowSpec("5h", 18000, 20.0, "rolling"),
         WindowSpec("7d", 604800, 50.0, "fixed"),
         WindowSpec("30d", 2592000, 100.0, "fixed"))
    names = ["g1", "g2", "g3", "g4"]
    r, qm = mk(tmp_path,
               [go(n, windows=W) for n in names],
               [(n, "m") for n in names])
    # Five-hour/weekly/monthly used values derived from source remaining values: used=limit-remaining.
    usedmap = {"g1": (0.0, 40.0, 40.0), "g2": (0.0, 20.0, 30.0),
               "g3": (5.0, 0.0, 20.0), "g4": (0.0, 0.0, 0.0)}
    for pid, (u5, uw, um) in usedmap.items():
        used(qm, pid, "5h", u5)
        used(qm, pid, "7d", uw)
        used(qm, pid, "30d", um)

    a2, a4 = alloc_of(r, qm, "g2"), alloc_of(r, qm, "g4")
    assert (a2.capacity, a2.full_blocks, a2.future_blocks) == (0.2, 1, 1), a2
    assert (a4.capacity, a4.full_blocks, a4.future_blocks) == (0.2, 1, 2), a4
    assert not alloc_of(r, qm, "g1").activatable, "Weekly remaining10 cannot fill a whole block"
    assert not alloc_of(r, qm, "g3").activatable, "Five-hour remaining15 cannot fill a whole block"

    d = r.select(req("s1"), now=NOW)
    assert d.provider.id == "g4", f"Source requires Go4 first; selected {d.provider.id}"
    assert d.reason == "plan-activate blocks=1 future=2 cap=0.2000", d.reason

    # Remove Go4: choose Go2 with runway1, never the monthly-rich fragment Go3.
    r2, qm2 = mk(tmp_path, [go(n, windows=W) for n in ("g1", "g2", "g3")],
                 [("g1", "m"), ("g2", "m"), ("g3", "m")])
    for pid in ("g1", "g2", "g3"):
        u5, uw, um = usedmap[pid]
        used(qm2, pid, "5h", u5)
        used(qm2, pid, "7d", uw)
        used(qm2, pid, "30d", um)
    d = r2.select(req("s1"), now=NOW)
    assert (d.provider.id, d.reason) == ("g2", "plan-activate blocks=1 future=1 cap=0.2000")

    # With only fragments, both pass emergency0.1 (g1 exactly); choose greater absolute remaining g3.
    r3, qm3 = mk(tmp_path, [go(n, windows=W) for n in ("g1", "g3")],
                 [("g1", "m"), ("g3", "m")])
    for pid in ("g1", "g3"):
        u5, uw, um = usedmap[pid]
        used(qm3, pid, "5h", u5)
        used(qm3, pid, "7d", uw)
        used(qm3, pid, "30d", um)
    assert alloc_of(r3, qm3, "g1").emergency_ok, "10 exactly meets the inclusive threshold"
    d = r3.select(req("s1"), now=NOW)
    assert (d.provider.id, d.reason) == ("g3", "plan-fragment cap=0.1500 floor=0.1000")
