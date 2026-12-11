"""生命周期：状态机、两个谓词、滞回、到期、钱闸、预测。

这里用**真** Ledger + 真 QuotaManager + 真 Breaker（不是假对象）：被测的量是
「账本里记了多少 ⇒ 状态词是什么」，用假对象喂期望值等于把被测的那一段换掉。

时间的控制手段只有两个，都走既有代码路径：
  · `ledger.record(..., now=t)` —— 和 settle 写的是**同一张** charges 表、
    同一个口径（`usage()` 读的就是它）；
  · `quota.note_official(...)`  —— 注入官方精值，用来把 headroom 精确摆到
    区间里的任意一点（账本只能单调增，摆不到中间位置）。
"""
from __future__ import annotations

import time

import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.lifecycle import (
    ACTIVE,
    COOLDOWN,
    DRAINING,
    EXHAUSTED,
    EXPIRED,
    EXPIRING_SOON,
    Lifecycle,
    day_start,
)
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore
from orchestra.router.breaker import Breaker
from orchestra.router.router import Router
from orchestra.types import (
    ControlConfig,
    GatewayRequest,
    MeterSpec,
    ModelSpec,
    PaygLimits,
    ProviderSpec,
    Usage,
    WindowSpec,
)

CAPS = frozenset({"tool_calling"})
W5H = WindowSpec("5h", 18000, 1000.0, "rolling")
NOW = time.time()


def provider(pid, *, billing="plan", windows=(W5H,), expires_at=None, meter=None):
    return ProviderSpec(
        id=pid,
        adapter="anthropic",
        base_url="http://x",
        api_key_env="K",
        cache_domain=f"dom_{pid}",
        billing=billing,
        models={"m": ModelSpec(name="m", capabilities=CAPS, context=200_000)},
        windows=tuple(windows),
        meter=meter or MeterSpec(input=1.0, output=1.0),
        expires_at=expires_at,
    )


def build(tmp_path, providers, control=None):
    cfg = GatewayConfig(
        providers={p.id: p for p in providers},
        aliases={"smart": AliasSpec("smart", tuple((p.id, "m") for p in providers))},
        control=control or ControlConfig(),
    )
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    for p in providers:
        qm.register(p)
    br = Breaker(failure_threshold=3, cooldown_s=30.0)
    life = Lifecycle(qm, br, cfg.control)
    router = Router(cfg, qm, AffinityStore(), br, life)
    return cfg, led, qm, br, life, router


def spend(led, spec, amount, when=None):
    """记一笔已结算消耗（配额单位）。与 `Ledger.settle` 写的是同一张 charges 表。"""
    led.record(spec.id, amount, now=NOW if when is None else when)


def t() -> float:
    """查询时刻 —— 一律取**当下**。

    ⛔ 别拿导入时冻结的 `NOW` 去查刚记的账：charges 的时间戳是记账那一刻的
    墙钟，它比 `NOW` 晚几微秒，而 `usage()` 的区间是 `ts <= now` ⇒ 那笔恰好
    落在窗外，读出来是「没花过额度」。实测踩过一次：状态词印 ACTIVE、
    headroom=1.0，看着完全正常。
    """
    return time.time()


def spend_real(qm, spec, tokens):
    """走**真**路径记一笔：reserve → settle（含 meter 换算）。"""
    rid = qm.reserve(spec, tokens, ttl_s=10_000_000)
    return qm.settle(rid, spec, Usage(input_tokens=int(tokens)), tokens)


def drive(qm, spec, used, limit=1000.0, window="5h"):
    """把某个窗口的已用摆到精确值（官方精值覆盖 ⇒ headroom = 1 - used/limit）。"""
    qm.note_official(spec.id, window, limit=limit, used=used, reset_at=NOW + 9000)


# --------------------------------------------------------------------------- 两个谓词

def test_drain_blocks_new_but_not_existing(tmp_path):
    """本模块存在的理由：低于 drain 停**新**会话，老会话照跑（不重付缓存）。"""
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    spend_real(qm, p, 950.0)                 # headroom = 5% < 10%
    now = t()
    st = life.state(p, now)
    assert st.status == DRAINING, st
    assert st.headroom == pytest.approx(0.05, abs=1e-6)
    assert life.can_accept_new_session(p, now)[0] is False
    assert life.can_continue_existing_session(p, now)[0] is True


def test_full_health_is_active(tmp_path):
    """正控：同一个地址、同一个判据，额度充足时必须是 ACTIVE。"""
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    st = life.state(p, NOW)
    assert st.status == ACTIVE and st.headroom == 1.0
    assert life.can_accept_new_session(p, NOW)[0] is True


def test_exhausted_blocks_both(tmp_path):
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    spend(led, p, 1000.0)
    st = life.state(p, NOW)
    assert st.status == EXHAUSTED and st.headroom == 0.0
    assert life.can_accept_new_session(p, NOW)[0] is False
    assert life.can_continue_existing_session(p, NOW)[0] is False


def test_exhausted_reason_carries_the_official_reset_time(tmp_path):
    """耗尽必须回答「还要等多久」（2026-10-28：用户切到 gemini 只看到「用不了」，
    而官方读数里写着归零时刻）。锚点来自 `snapshots().reset_at`。"""
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    drive(qm, p, 1000.0)
    st = life.state(p, NOW)
    assert st.status == EXHAUSTED, st
    assert "归零时刻" in st.reason, st.reason


def test_expired_blocks_both_and_carries_the_reading(tmp_path):
    p = provider("a", expires_at=NOW - 1.0)
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    st = life.state(p, NOW)
    assert st.status == EXPIRED and st.expires_in_s == pytest.approx(-1.0)
    assert life.can_accept_new_session(p, NOW)[0] is False
    assert life.can_continue_existing_session(p, NOW)[0] is False


def test_expiring_soon_blocks_new_but_keeps_existing(tmp_path):
    p = provider("a", expires_at=NOW + 3600.0)
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    st = life.state(p, NOW)
    assert st.status == EXPIRING_SOON, st
    assert life.can_accept_new_session(p, NOW)[0] is False
    assert life.can_continue_existing_session(p, NOW)[0] is True


def test_cooldown_from_breaker_and_recovery(tmp_path):
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    for _ in range(3):
        br.record_failure(p.id, "server_error", NOW)
    assert life.state(p, NOW).status == COOLDOWN
    assert life.can_accept_new_session(p, NOW)[0] is False
    # 冷却过去后必须自己回来 —— 否则一次网络抖动会把渠道永久摘掉
    assert life.state(p, NOW + 31.0).status == ACTIVE


def test_state_read_does_not_consume_half_open_probe(tmp_path):
    """读路径⛔不许调 breaker.allow()：它会占掉半开时唯一那个探针名额。

    判据用行为给：读很多次状态之后，allow() 仍必须放行**一次**。
    """
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    for _ in range(3):
        br.record_failure(p.id, "server_error", NOW)
    t = NOW + 31.0
    assert br.state(p.id, t) == "half_open"
    for _ in range(5):
        life.state(p, t)                      # 读 5 次
    assert br.allow(p.id, t) is True, "读状态把半开探针吃掉了"


# --------------------------------------------------------------------------- 滞回

def test_hysteresis_holds_draining_until_headroom_recovers(tmp_path):
    """drain=0.10 / recover=0.20：15% 这个中间带由**历史**决定，不由阈值决定。"""
    p = provider("a")
    control = ControlConfig(drain_headroom=0.10, recover_headroom=0.20)
    cfg, led, qm, br, life, router = build(tmp_path, [p], control)

    drive(qm, p, 950.0)                       # 5% ⇒ 进 DRAINING
    assert life.state(p, NOW).status == DRAINING
    drive(qm, p, 850.0)                       # 15%：> drain 但 < recover
    st = life.state(p, NOW)
    assert st.headroom == pytest.approx(0.15, abs=1e-6)
    assert st.status == DRAINING, "有 DRAINING 历史时，15% 仍不放行新会话"
    assert "滞回" in st.reason, st.reason
    drive(qm, p, 750.0)                       # 25% > recover ⇒ 恢复
    assert life.state(p, NOW).status == ACTIVE


def test_hysteresis_control_without_history(tmp_path):
    """上一条的**正控**：同样 15%，但没有 DRAINING 历史 ⇒ ACTIVE。

    没有这条，上一条的读数证明不了「是历史在起作用」—— 它也可能只是
    「15% 本来就判 DRAINING」（那样 drain 阈值就被写错了）。
    """
    p = provider("a")
    control = ControlConfig(drain_headroom=0.10, recover_headroom=0.20)
    cfg, led, qm, br, life, router = build(tmp_path, [p], control)
    drive(qm, p, 850.0)
    assert life.state(p, NOW).status == ACTIVE


# --------------------------------------------------------------------------- 钱闸

PAYG_METER = MeterSpec(input=3e-7, output=1.2e-6)


def test_payg_availability_first_never_blocks(tmp_path):
    """兜底档默认永不拒绝：它存在的全部意义就是「Plan 全挂了也别停」。"""
    p = provider("payg", billing="payg", windows=(), meter=PAYG_METER)
    control = ControlConfig(
        payg=PaygLimits(daily_soft_limit_usd=0.01, daily_hard_limit_usd=0.02)
    )
    cfg, led, qm, br, life, router = build(tmp_path, [p], control)
    spend_real(qm, p, 1_000_000.0)            # 1e6 × 3e-7 = $0.3
    now = time.time()
    today = life.payg_spend_today(p, now)
    assert today > 0.02, today
    assert life.can_accept_new_session(p, now)[0] is True
    blocked, _ = control.payg.blocks(today)
    assert blocked is False


def test_payg_cost_first_blocks_over_hard_limit(tmp_path):
    p = provider("payg", billing="payg", windows=(), meter=PAYG_METER)
    control = ControlConfig(
        payg=PaygLimits(daily_soft_limit_usd=0.01, daily_hard_limit_usd=0.02,
                        mode="cost_first")
    )
    cfg, led, qm, br, life, router = build(tmp_path, [p], control)
    spend_real(qm, p, 1_000_000.0)
    now = time.time()
    ok, why = life.can_accept_new_session(p, now)
    assert ok is False
    # 金额一律 .6g：定点格式会把 1e-5 量级的真实消费印成 0
    assert "硬上限" in why, why
    assert "0.3" in why, why


def test_day_start_is_local_midnight():
    lt = time.localtime(NOW)
    assert time.localtime(day_start(NOW))[:3] == (lt.tm_year, lt.tm_mon, lt.tm_mday)
    assert time.localtime(day_start(NOW)).tm_hour == 0


# --------------------------------------------------------------------------- 池容量

def test_pool_counts_use_the_strict_predicate(tmp_path):
    a = provider("a")
    b = provider("b")
    c = provider("c", expires_at=NOW - 1.0)
    cfg, led, qm, br, life, router = build(tmp_path, [a, b, c])
    spend(led, a, 950.0)                      # a: DRAINING（能续，不能接新）
    cap = life.pool([a, b, c], t())
    assert cap.total_plans == 3
    assert cap.usable_plans == 1, cap          # 只有 b
    assert cap.continuable_plans == 2, cap     # b + a
    assert cap.by_status == {DRAINING: 1, ACTIVE: 1, EXPIRED: 1}, cap.by_status
    assert cap.unusable_plans == 2


def test_router_drains_plan_pool_but_keeps_sticky(tmp_path):
    """端到端看路由：吃紧的 Plan 不再被分到**新**会话，老会话仍然命中。"""
    a = provider("a")
    b = provider("b")
    cfg, led, qm, br, life, router = build(tmp_path, [a, b])
    d0 = router.select(GatewayRequest(model_alias="smart", session_id="s1",
                                      protocol="anthropic"), t())
    stuck = d0.provider.id
    spend(led, a, 950.0)
    assert life.state(a, t()).status == DRAINING
    d1 = router.select(GatewayRequest(model_alias="smart", session_id="s1",
                                      protocol="anthropic"), t())
    assert d1.stuck_to_session is True and d1.provider.id == stuck
    # 新会话：绝不能落在 a 上
    for i in range(3):
        d2 = router.select(GatewayRequest(model_alias="smart", session_id=f"s2-{i}",
                                          protocol="anthropic"), t())
        assert d2.provider.id != "a", d2.reason


# --------------------------------------------------------------------------- 预测

def test_forecast_is_undefined_without_burn(tmp_path):
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    fc = life.forecast(p, NOW, lookback_s=3600.0)
    assert fc.eta_s is None
    assert "无消耗" in fc.note, fc


def test_forecast_eta_from_real_burn(tmp_path):
    p = provider("a")
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    spend(led, p, 100.0, when=NOW - 1800.0)   # 半小时前烧掉 100 ⇒ 剩余 900
    fc = life.forecast(p, NOW, lookback_s=3600.0)
    assert fc.burn_per_s == pytest.approx(100.0 / 3600.0)
    assert fc.eta_s == pytest.approx(9 * 3600.0, rel=1e-6)   # 900 ÷ (100/3600)


def test_forecast_no_window_is_named_not_zero(tmp_path):
    p = provider("payg", billing="payg", windows=())
    cfg, led, qm, br, life, router = build(tmp_path, [p])
    fc = life.forecast(p, NOW)
    assert fc.eta_s is None and fc.note == "无额度窗口"
