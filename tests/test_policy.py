"""额度块调度（policy.py）与它在 Router 里的接线。

判据一律取两侧：一个读数说「选了 A」，另一个读数必须能说「换掉某个前提就不选 A」。
只断言「选中了 A」的用例，在实现退化成「永远选第一个」时照样绿。

数字取成能心算的形状：月满额 60 = 归一化单位的 1.0，量子 0.2 ⇒ **一整管 = $12**，
正好是 5h 窗的满额 —— 与 OpenCode Go 的 5h 20% / 周 50% / 月 100% 同形。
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

# 量化全开、生命周期闸门关掉（drain=0）：这一组用例测的是**块账**，
# 掺进 DRAINING 会让「为什么这次没选它」有两个可能的原因，断言就不可归因了。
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
    """把某个窗口的已用量摆到指定值（官方读数覆盖本地账本）。"""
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


# --------------------------------------------------------------------------- 块账

def test_one_block_equals_the_smallest_window_when_windows_are_in_proportion(tmp_path):
    """5h=12 / 7d=30 / 30d=60、Q=0.2 ⇒ 周窗天然是 2 整管 + 一截 10% 的渣。

    这正是「50% 的周额度不是一个可调度资源」的算术来源：2 管能跑，剩下那 10%
    跑不动一整管。⛔ 如果这里印出 2.5 或 3，那条结论就不成立了。
    """
    r, qm = mk(tmp_path, [go("a")], [("a", "m")])
    alloc = alloc_of(r, qm, "a")
    assert alloc.capacity == pytest.approx(0.2, abs=1e-12)
    assert (alloc.full_blocks, alloc.future_blocks) == (1, 2)
    assert alloc.fragment == pytest.approx(0.0, abs=1e-12)
    assert alloc.activatable and alloc.emergency_ok


def test_float_division_does_not_cost_a_whole_block():
    """0.6 / 0.2 在 IEEE754 下是 2.9999999999999996。

    直接 floor ⇒ 印「2 管」，而真值是 3 —— 差一整顿额度。判据取两侧：
    真差一截的（0.59）必须仍然是 2，否则这个护栏就是把门槛整个挪掉了。
    """
    assert blocks_in(0.6, 0.2) == 3
    assert blocks_in(0.59, 0.2) == 2
    assert blocks_in(0.2, 0.2) == 1, "整好一管必须是 1 管，不是 0"


def test_fragment_is_the_remainder_not_the_modulo(tmp_path):
    """碎片 = H − 块数×Q，不是 H mod Q。

    两式在浮点下不等：`0.6 mod 0.2` = 0.19999999999999998 ⇒ 账上凭空多出
    0.2 的碎片（= 一整管的量），而这 0.2 里一分钱都没有。
    """
    one = (WindowSpec("m", 2592000, 10.0, "fixed"),)
    r, qm = mk(tmp_path, [go("a", windows=one)], [("a", "m")])
    used(qm, "a", "m", 4.0)                      # 剩 6/10 ⇒ H = 0.6
    alloc = alloc_of(r, qm, "a")
    assert alloc.full_blocks == 3
    assert alloc.fragment == pytest.approx(0.0, abs=1e-12), (
        f"碎片被算成了 {alloc.fragment!r} —— 这里一分钱都没有"
    )


def test_short_window_decides_now_and_long_window_decides_runway(tmp_path):
    """两个时间尺度：**短窗决定现在值不值得切，长窗决定能撑多久**。

    把 5h 窗从满到半，块数从 1 掉到 0，而 runway（长窗上的管数）**一动不动** ——
    这就是「5h 只剩 8% 不该切过去，即使周/月很充足」的机器读数。
    ⛔ 反向判据同时压住：动一下月窗，runway 必须跟着动（否则这个量是死的）。
    """
    r, qm = mk(tmp_path, [go("a")], [("a", "m")])
    used(qm, "a", "30d", 40.0)                   # 月窗剩 20/60 ⇒ 1 管
    before = alloc_of(r, qm, "a")
    assert (before.full_blocks, before.future_blocks) == (1, 1), before

    used(qm, "a", "5h", 6.0)                     # 5h 只剩半管
    after = alloc_of(r, qm, "a")
    assert after.full_blocks == 0, "短窗见底了还认为有整管可跑"
    assert after.future_blocks == 1, (
        "短窗掉下去把 runway 也带塌了 —— 那是把两个尺度混成了一个"
    )

    used(qm, "a", "30d", 50.0)                   # 月窗再吃掉一管
    assert alloc_of(r, qm, "a").future_blocks == 0, (
        "长窗动了 runway 却不变 ⇒ 这个量没接上，上面的「不变」也就不是证据"
    )


def test_emergency_floor_boundary_is_inclusive(tmp_path):
    """应急门槛取**闭**区间：正好半管算够，差一点就不算。

    ⛔ 两侧都要测：只测「够」的用例，在门槛被写成 0（永远够）时照样绿。
    """
    r, qm = mk(tmp_path, [go("a")], [("a", "m")])
    used(qm, "a", "5h", 6.0)                      # 5h 剩半 ⇒ H=0.1 = floor×Q
    at = alloc_of(r, qm, "a")
    assert (at.capacity, at.min_fragment) == (pytest.approx(0.1), pytest.approx(0.1))
    assert at.emergency_ok and not at.activatable

    used(qm, "a", "5h", 6.6)                      # H=0.09 < 0.1
    below = alloc_of(r, qm, "a")
    assert below.capacity == pytest.approx(0.09)
    assert not below.emergency_ok, f"{below} 差一点也当成了够"


def test_order_key_is_lexicographic_not_a_weighted_sum():
    """字典序：先「能不能整跑一管」，再「之后还能跑几管」，最后才比绝对剩余。

    ⛔ 这一条是把排序键的**形状**钉住：换成加权和（如 0.5·块 + 0.01·runway），
    下面第二个对象（剩余更多但一管都跑不完）就会赢 —— 那正是要排除的选法。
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
    """两个「不参与量化」的出口：量子为 0（全局关掉）、渠道没配窗口。

    ⛔ 没配窗口的渠道**必须**走这条路：块账的一切都是窗口 limit 的函数，
    没窗口时算出来的任何数都是编的。
    """
    r, qm = mk(tmp_path, [go("a")], [("a", "m")])
    spec_a = r.cfg.providers["a"]
    assert r.policy.evaluate(spec_a, qm.snapshots(spec_a, NOW)) is not None  # 有窗口才有账
    # 没读到数 ⇒ 也退回 score。缺读数的窗口不是「满」，是「不知道」，
    # 拿「不知道」去算「还剩几管」得到的每个数都是编的。
    assert r.policy.evaluate(spec_a, []) is None
    no_win = go("b", windows=())
    assert r.policy.evaluate(no_win, qm.snapshots(no_win, NOW)) is None
    off = ActivationPolicy(0.0, 0.5)
    spec = go("c")
    assert off.evaluate(spec, qm.snapshots(spec, NOW)) is None


# --------------------------------------------------------------------------- 路由接线

def test_active_plan_keeps_taking_new_sessions_until_it_really_cannot(tmp_path):
    """Stickiness > Load Balancing：当前 upstream 还能接新会话就不换人。

    三段：① 冷路径选出 a；② a 只剩半管（0 个完整块，但还能跑）⇒ 新会话**仍然**
    落 a，理由变成粘滞；③ a 真的用不动了 ⇒ 才换 b。
    ⛔ 中间那段是本条的全部：没有它，这个实现与「每次重算 score」无法区分。
    """
    r, qm = mk(tmp_path, [go("a"), go("b")], [("a", "m"), ("b", "m")])

    d1 = r.select(req("s1"), now=NOW)
    assert d1.provider.id == "a", d1.reason
    assert d1.reason.startswith("plan-activate"), d1.reason

    used(qm, "a", "5h", 6.0)                     # a 剩半管 ⇒ 0 个完整块
    d2 = r.select(req("s2"), now=NOW)            # 新会话
    assert d2.provider.id == "a", "当前 upstream 还能接新会话就被换掉了"
    assert d2.reason == "plan-sticky-active", d2.reason

    # 正控：把粘滞前提拿掉，score 本来会选更空的 b —— 否则这条用例测不到「不换人」
    a_spec, b_spec = r.cfg.providers["a"], r.cfg.providers["b"]
    m = a_spec.models["m"]
    assert r.score(b_spec, m, req("s2"), NOW) > r.score(a_spec, m, req("s2"), NOW), (
        "两个候选的分没拉开 ⇒ 上面那条「没换人」不是因为粘滞"
    )

    used(qm, "a", "5h", 12.0)                    # a 的 5h 窗见底
    d3 = r.select(req("s3"), now=NOW)
    assert d3.provider.id == "b", f"a 已经用不动了还不换：{d3.reason}"
    assert d3.reason.startswith("plan-activate"), d3.reason


def test_cold_path_prefers_the_longer_runway_over_the_fatter_remaining(tmp_path):
    """冷路径里两个都有整管时，比的是**还能跑几管**，不是谁剩得多。

    b 全新（runway 2 管）；a 的周窗只剩 15（runway 1 管）但两者剩余都够一整管。
    ⛔ 与「谁更空」是两回事：按剩余挑会挑 a（周窗剩 15 的绝对量比 b 的 0 用掉更多），
    这条用例要的正是反过来的那个答案。
    """
    r, qm = mk(tmp_path, [go("a"), go("b")], [("a", "m"), ("b", "m")])
    used(qm, "a", "7d", 15.0)                    # a：周窗剩 15 ⇒ cap 0.25、runway 1
    a_alloc, b_alloc = alloc_of(r, qm, "a"), alloc_of(r, qm, "b")
    assert (a_alloc.full_blocks, a_alloc.future_blocks) == (1, 1)
    assert (b_alloc.full_blocks, b_alloc.future_blocks) == (1, 2)
    assert a_alloc.capacity == b_alloc.capacity, "容量不相等 ⇒ 下面的选择说明不了 runway 在起作用"

    d = r.select(req("s1"), now=NOW)
    assert d.provider.id == "b", d.reason
    assert d.reason == "plan-activate blocks=1 future=2 cap=0.2000", d.reason


def test_a_below_floor_fragment_does_not_trigger_payg(tmp_path):
    """连一整管都凑不齐且低于碎片门槛，不等于额度耗尽，不能触发 PAYG。

    门槛边界仍用下方的正向断言：正好半管时碎片应当可用。
    """
    r, qm = mk(tmp_path, [go("a"), payg()], [("a", "m"), ("p", "m")])

    used(qm, "a", "5h", 6.6)                     # H=0.09 < 半管门槛 0.10
    with pytest.raises(NoProviderAvailable, match="PAYG 未启用"):
        r.select(req("s1"), now=NOW)

    used(qm, "a", "5h", 6.0)                     # H=0.10，正好够半管
    d2 = r.select(req("s2"), now=NOW)
    assert d2.provider.id == "a", f"够半管的碎片被跳过了：{d2.reason}"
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
    with pytest.raises(NoProviderAvailable, match="PAYG 未启用"):
        paid_router.select(req("s2"), now=NOW + 3)


def test_last_resort_paid_leg_may_run_while_a_plan_is_cooling_down(tmp_path):
    """`last_resort: true` 的付费兜底：Plan **临时**故障时也允许上，钱闸不解。

    与上面那条免费的用例是**同一场景、不同前提**：付费腿默认被
    「Plan 未确认耗尽就不花钱」挡住（那条用例断言了 503）；显式标了 last_resort
    的那一格才放行，且理由必须能被识别出来，不能冒充 free-fallback。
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
    """其余候选**全部**不可用时，连最后一格自己的熔断也跳过（只放这一发）。

    现场（2026-10-24）：Plan 腿全在冷却、兜底腿自己也因为先前的失败熔断 ⇒
    网关回 503。对依赖本网关的客户端，503 = 整个会话当场死；再撞一次上游
    至少还有机会成功。反向判据见下一条（有健康 Plan 时绝不越过它）。
    """
    plan = go("a")
    paid = replace(payg("p"), last_resort=True)
    r, _ = mk(tmp_path, [plan, paid], [("a", "m"), ("p", "m")])
    for offset in range(3):
        r.breaker.record_failure("a", "server_error", NOW + offset)
    r.breaker.open_for("p", 600.0, NOW)          # 兜底腿自己也熔断着

    decision = r.select(req("s1"), now=NOW + 3)
    assert decision.provider.id == "p", decision.reason
    assert decision.reason == "last-resort-forced", decision.reason


def test_last_resort_does_not_bypass_a_healthy_plan(tmp_path):
    """反向判据：Plan 还有额度时，付费兜底**一步都不能上**。

    没有这条，把 last_resort 实现成「随便选」也会让上面那条变绿。
    """
    plan = go("a")
    paid = replace(payg("p"), last_resort=True)
    r, _ = mk(tmp_path, [plan, paid], [("a", "m"), ("p", "m")])

    decision = r.select(req("s1"), now=NOW)
    assert decision.provider.id == "a", decision.reason


def test_a_plan_without_block_accounting_is_not_a_fragment(tmp_path):
    """没有块账的 Plan 不是「碎片」，排在碎片之前。

    判据取两侧：a 只剩碎片（正好够半管，④ 里本来是能用的），g 没配窗口 ⇒
    有 g 时必须选 g；把 g 拿掉，a 才轮到 —— 否则「选了 g」可能只是 a 根本不能用。
    """
    targets = [("a", "m"), ("g", "m")]
    r, qm = mk(tmp_path, [go("a"), go("g", windows=())], targets)
    used(qm, "a", "5h", 6.0)
    d = r.select(req("s1"), now=NOW)
    assert d.provider.id == "g", f"一整块没动过的渠道排到了残渣后面：{d.reason}"

    r2, qm2 = mk(tmp_path, [go("a")], [("a", "m")])
    used(qm2, "a", "5h", 6.0)
    d2 = r2.select(req("s1"), now=NOW)
    assert d2.provider.id == "a" and d2.reason.startswith("plan-fragment"), d2.reason


def test_hot_path_skips_block_accounting_and_scoring(tmp_path, monkeypatch):
    """指针命中时：不算块账，也不重算 score。

    ⚠️ 范围必须说清楚，否则这条读数会被当成它没有的意思：**准入检查仍然要读
    账本** —— 8313 那份最新的判定要求「分配新会话」时逐条判到期/吃紧/熔断，
    那是正确性问题不是性能问题，所以热路径**不是**零 IO。这里压住的是
    「指针命中 ⇒ 第二个候选的块账与全部 score 都不再算」。

    ⛔ 反向读数压住同一件事：a 用不动之后必须重新开始算（否则把 evaluate
    永久换成常量也会让上面那条通过）。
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

    r.select(req("s1"), now=NOW)                 # 冷路径
    assert evals == ["a", "b"], f"冷路径应当把每个量化候选都算一遍：{evals}"
    assert scores == [], "有整管可挑时不该退回 score"

    evals.clear()
    d = r.select(req("s2"), now=NOW)             # 热路径
    assert d.reason == "plan-sticky-active"
    assert (evals, scores) == ([], []), f"热路径还在算：evals={evals} scores={scores}"

    used(qm, "a", "5h", 12.0)
    evals.clear()
    r.select(req("s3"), now=NOW)
    assert evals, "a 已经用不动了，冷路径却没重新算账 —— 那指针就成了硬编码"


def test_default_control_config_keeps_the_old_score_behaviour(tmp_path):
    """默认配置（量子 0）必须与加这个模块之前**逐位相同**：走 score、不设指针。

    ⛔ 这条是兼容性判据本身：默认值一旦被改成 > 0，所有既有部署的选择行为
    会在一夜之间换掉，而没有任何一处会报错。
    """
    r, qm = mk(tmp_path, [go("a"), go("b")], [("a", "m"), ("b", "m")], control=ControlConfig())
    assert r.policy.default_quantum == 0.0
    used(qm, "a", "5h", 6.0)
    d = r.select(req("s1"), now=NOW)
    assert d.reason.startswith("plan-select score="), d.reason
    assert d.provider.id == "b", "差的那些额度没了之后，score 行为也就变了"
    assert r._active_plan is None, "关闭量化时不该留下 active 指针"


def test_sticky_session_installs_the_active_pointer(tmp_path):
    """老会话粘着谁，指针就指谁 —— 否则新会话会掉回冷路径白算一遍。

    ⛔ 反向压住：不设指针时新会话必然走冷路径（理由不是 plan-sticky-active），
    所以下面那条断言确实在测「指针被设上了」。
    """
    r, qm = mk(tmp_path, [go("a"), go("b")], [("a", "m"), ("b", "m")])
    # 粘滞键 = 会话 × 入口别名（见 affinity.scope_key）：同一会话的 super 与 sub
    # 各有一条绑定，⛔ 不再互相覆盖。
    r.affinity.bind(scope_key("s-old", "smart"), "b", "dom_b", "m", NOW)
    d = r.select(req("s-old"), now=NOW)
    assert d.provider.id == "b" and d.reason.startswith("sticky"), d.reason
    assert r._active_plan == "b"

    d2 = r.select(req("s-new"), now=NOW)
    assert (d2.provider.id, d2.reason) == ("b", "plan-sticky-active"), d2.reason


def test_source_worked_example_go1_to_go4_picks_the_longest_runway(tmp_path):
    """把出处（9594 §13/§14）那张四个 Go 的算例**原样**搬进来当合规判据。

    出处给的剩余量（月满额 M=100，量子 Q=0.20M ⇒ 一整管 = 20）：

        Go1  5h/周/月 = 20/10/60   → H = min(20,10,60) = 10  → 0 管（碎片）
        Go2  5h/周/月 = 20/30/70   → H = 20               → 1 管，N = min(⌊30/20⌋,⌊70/20⌋) = 1
        Go3  5h/周/月 = 15/50/80   → H = 15               → 0 管（碎片）
        Go4  5h/周/月 = 20/50/100  → H = 20               → 1 管，N = min(⌊50/20⌋,⌊100/20⌋) = 2

    出处判：正常候选只有 Go2 / Go4，且 **Go4 优先**（runway 更长），
    而不是「月剩得最多」的 Go3（它 5h 已被动过 ⇒ 装不下一管）。
    这条用例是本模块唯一一处**外部算例**：⛔ 改了挑选顺序必须让它转红。
    """
    W = (WindowSpec("5h", 18000, 20.0, "rolling"),
         WindowSpec("7d", 604800, 50.0, "fixed"),
         WindowSpec("30d", 2592000, 100.0, "fixed"))
    names = ["g1", "g2", "g3", "g4"]
    r, qm = mk(tmp_path,
               [go(n, windows=W) for n in names],
               [(n, "m") for n in names])
    # (5h, 7d, 30d) 的**已用**量 —— 由出处给的剩余量反解：used = limit − remaining
    usedmap = {"g1": (0.0, 40.0, 40.0), "g2": (0.0, 20.0, 30.0),
               "g3": (5.0, 0.0, 20.0), "g4": (0.0, 0.0, 0.0)}
    for pid, (u5, uw, um) in usedmap.items():
        used(qm, pid, "5h", u5)
        used(qm, pid, "7d", uw)
        used(qm, pid, "30d", um)

    a2, a4 = alloc_of(r, qm, "g2"), alloc_of(r, qm, "g4")
    assert (a2.capacity, a2.full_blocks, a2.future_blocks) == (0.2, 1, 1), a2
    assert (a4.capacity, a4.full_blocks, a4.future_blocks) == (0.2, 1, 2), a4
    assert not alloc_of(r, qm, "g1").activatable, "周只剩 10 ⇒ 装不下一整管"
    assert not alloc_of(r, qm, "g3").activatable, "5h 只剩 15 ⇒ 装不下一整管"

    d = r.select(req("s1"), now=NOW)
    assert d.provider.id == "g4", f"出处判 Go4 先，实际选了 {d.provider.id}"
    assert d.reason == "plan-activate blocks=1 future=2 cap=0.2000", d.reason

    # 反向：拿走 Go4 之后必须是 Go2（runway 只有 1），而不是「月剩最多」的 Go3
    r2, qm2 = mk(tmp_path, [go(n, windows=W) for n in ("g1", "g2", "g3")],
                 [("g1", "m"), ("g2", "m"), ("g3", "m")])
    for pid in ("g1", "g2", "g3"):
        u5, uw, um = usedmap[pid]
        used(qm2, pid, "5h", u5)
        used(qm2, pid, "7d", uw)
        used(qm2, pid, "30d", um)
    d = r2.select(req("s1"), now=NOW)
    assert (d.provider.id, d.reason) == ("g2", "plan-activate blocks=1 future=1 cap=0.2000")

    # 只剩下两个碎片时：两块都过 0.1 的应急门槛（g1 恰好压线），按绝对剩余取 g3
    r3, qm3 = mk(tmp_path, [go(n, windows=W) for n in ("g1", "g3")],
                 [("g1", "m"), ("g3", "m")])
    for pid in ("g1", "g3"):
        u5, uw, um = usedmap[pid]
        used(qm3, pid, "5h", u5)
        used(qm3, pid, "7d", uw)
        used(qm3, pid, "30d", um)
    assert alloc_of(r3, qm3, "g1").emergency_ok, "10 恰好等于门槛 ⇒ 压线放行"
    d = r3.select(req("s1"), now=NOW)
    assert (d.provider.id, d.reason) == ("g3", "plan-fragment cap=0.1500 floor=0.1000")
