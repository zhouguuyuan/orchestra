"""控制面：报警该在什么时候响、什么时候**不**该响。

这一层的失效模式跟路由相反：路由错了是「请求走错渠道」，控制面错了是
「没人知道系统快挂了」或者「每分钟叫一次把人叫麻木」。两种情况都得测：
每一条「会响」的用例旁边都要有一条「不该响」。

`tick` 的 `now` 是显式参数 ⇒ 时间可以随便推；但 EventBus 的去重用的是
真实墙钟（它不知道 tick 的 now），所以跨冷却期的用例要直接改 `bus._sent`。
"""
from __future__ import annotations

import time

import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.control import PAYG_REPEAT_S, ControlPlane
from orchestra.events import (
    AUTH_FAILED,
    CRITICAL,
    NOTICE,
    PAYG_COST_HIGH,
    PAYG_ENTERED,
    PLAN_EXPIRED,
    PLAN_EXPIRING,
    POOL_CAPACITY_LOW,
    PROVIDER_RECOVERED,
    QUOTA_LOW,
    WARNING,
    EventBus,
)
from orchestra.lifecycle import Lifecycle
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.breaker import Breaker
from orchestra.types import (
    ControlConfig,
    MeterSpec,
    ModelSpec,
    PaygLimits,
    ProviderSpec,
    WindowSpec,
)

CAPS = frozenset({"tool_calling"})
W5H = WindowSpec("5h", 18000, 1000.0, "rolling")
HOUR = 3600.0
NOW = time.time()


def provider(pid, *, billing="plan", windows=(W5H,), expires_at=None, meter=None,
             quota_key=""):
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
        quota_key=quota_key,
    )


# 陪跑的兜底渠道：`last_provider` 的判据是「Plan 可用 + 兜底可用 <= 1」，
# 单 Plan 夹具上它**必然**触发 —— 那是真实现象，但会把「到期预警」这类
# 用例的读数搅浑。所以凡是要精确断言事件序列的地方，都配一个兜底渠道，
# 把 SUT（被测的那一条）隔离出来；而 last_provider / pool_capacity_low
# 自己有专门的用例，且那些用例**不带**陪跑渠道。
COMPANION = [provider("z_payg", billing="payg", windows=()), provider("z_plan")]


def quiet_control(**kw) -> ControlConfig:
    """默认把池容量告警压住：本文件里它只在专门的用例中开启。"""
    kw.setdefault("pool_capacity_low", 0)
    return ControlConfig(**kw)


class Bench:
    def __init__(self, tmp_path, providers, control=None):
        providers = list(providers)
        self.cfg = GatewayConfig(
            providers={p.id: p for p in providers},
            aliases={"smart": AliasSpec("smart", tuple((p.id, "m") for p in providers))},
            control=control or quiet_control(),
        )
        self.led = Ledger(tmp_path / "l.db")
        self.qm = QuotaManager(self.led)
        for p in providers:
            self.qm.register(p)
        self.br = Breaker(failure_threshold=3, cooldown_s=30.0)
        self.life = Lifecycle(self.qm, self.br, self.cfg.control)
        self.bus = EventBus([], async_dispatch=False)
        self.ctrl = ControlPlane(self.cfg, self.life, self.bus, self.cfg.control)

    def add(self, spec: ProviderSpec) -> None:
        """热插拔：ControlPlane 每 tick 现读 cfg.providers，加进去下一轮就认。"""
        self.cfg.providers[spec.id] = spec
        self.qm.register(spec)

    def drop(self, pid: str) -> None:
        del self.cfg.providers[pid]

    def kinds(self, now) -> list[str]:
        return [e.kind for e in self.ctrl.tick(now)]

    def prompt_for(self, spec, used, limit=1000.0, window="5h") -> None:
        """把 headroom 摆到精确值（`_min` 之类不能动，这是官方的注入口）。"""
        self.qm.note_official(spec.id, window, limit=limit, used=used,
                              reset_at=NOW + 90 * 86400)


def mkb(tmp_path, providers, control=None) -> Bench:
    return Bench(tmp_path, providers, control)


# --------------------------------------------------------------------------- 到期预警

def test_expiry_warns_once_per_tier(tmp_path):
    """T-7d 报一次，之后每 tick 都报 = 把提醒叫成噪声，等于没有提醒。"""
    p = provider("a", expires_at=NOW + 7 * 86400 - 60)
    b = mkb(tmp_path, [p, *COMPANION])
    first = b.ctrl.tick(NOW)
    assert [e.kind for e in first] == [PLAN_EXPIRING]
    assert first[0].level == NOTICE, first[0].level
    assert first[0].detail["tier"] == 604800.0
    assert b.ctrl.tick(NOW) == []
    assert b.ctrl.tick(NOW + 10) == []
    # 跨到 T-1h 那一档 ⇒ 再报一次，且升级为 CRITICAL
    later = NOW + 7 * 86400 - 1800
    again = b.ctrl.tick(later)
    assert [e.kind for e in again] == [PLAN_EXPIRING]
    assert again[0].level == CRITICAL, again[0].level
    assert again[0].detail["tier"] == 3600.0


def test_late_start_warns_once_not_four_times(tmp_path):
    """进程在 T-2d 才起来：规则上 7d/3d 两档都已越过，但只许报最紧的一档。"""
    p = provider("a", expires_at=NOW + 2 * 86400)
    b = mkb(tmp_path, [p, *COMPANION])
    events = b.ctrl.tick(NOW)
    assert [e.kind for e in events] == [PLAN_EXPIRING], events
    assert events[0].detail["tier"] == 259200.0     # 3d 那一档
    # 更宽的两档已被销账：再跑一轮不许补发
    assert b.ctrl.tick(NOW) == []


def test_expired_replaces_the_tier_warning(tmp_path):
    p = provider("a", expires_at=NOW - 1)
    b = mkb(tmp_path, [p, *COMPANION])
    events = b.ctrl.tick(NOW)
    assert [e.kind for e in events] == [PLAN_EXPIRED], events
    assert events[0].level == CRITICAL
    assert b.ctrl.tick(NOW + 60) == [], "到期只报一次"


# --------------------------------------------------------------------------- 额度

def test_quota_low_on_draining(tmp_path):
    p = provider("a")
    b = mkb(tmp_path, [p, *COMPANION])
    assert b.ctrl.tick(NOW) == []
    b.prompt_for(p, 950.0)                       # headroom 5% ⇒ DRAINING
    events = b.ctrl.tick(NOW)
    assert [e.kind for e in events] == [QUOTA_LOW]
    assert events[0].level == WARNING
    assert b.ctrl.tick(NOW) == [], "同一轮冷却内不许重复"


def test_recovery_clears_the_dedup_so_a_second_exhaustion_still_alerts(tmp_path):
    """⛔ 恢复时若不清去重记忆，第二次耗尽会被永久静音 —— 那才是最该被通知的一次。"""
    p = provider("a")
    b = mkb(tmp_path, [p, *COMPANION])
    b.prompt_for(p, 950.0)
    assert [e.kind for e in b.ctrl.tick(NOW)] == [QUOTA_LOW]
    # 恢复：官方精值把 used 打回去
    b.prompt_for(p, 0.0)
    events = b.ctrl.tick(NOW)
    assert [e.kind for e in events] == [PROVIDER_RECOVERED]
    assert events[0].level == "info"
    # 再次吃紧 ⇒ 必须再报
    b.prompt_for(p, 950.0)
    assert [e.kind for e in b.ctrl.tick(NOW)] == [QUOTA_LOW]


# --------------------------------------------------------------------------- 池容量

def test_pool_capacity_low_fires_on_transition_and_rearms(tmp_path):
    a, b = provider("a"), provider("b")
    # 这台刻意用**默认**阈值（=2）：本文件其余用例都把这条告警压住了，
    # 若这里也压，就再没有任何用例检验默认值本身。
    bench = mkb(tmp_path, [a, b], ControlConfig())
    events = bench.ctrl.tick(NOW)
    assert [e.kind for e in events] == [POOL_CAPACITY_LOW], events
    assert events[0].level == WARNING
    assert bench.ctrl.tick(NOW) == [], "没有变化就不该重复报"
    # 加一个 Plan（热插拔）⇒ 脱离告警态
    bench.add(provider("c"))
    assert [e.kind for e in bench.ctrl.tick(NOW)] == []
    # 再摘掉 ⇒ 重新报。若 _pool_low 不跟着复位，这一次就不会响
    bench.drop("c")
    again = bench.ctrl.tick(NOW)
    assert [e.kind for e in again] == [POOL_CAPACITY_LOW], again


def test_last_provider_is_critical(tmp_path):
    """只剩一个可用渠道 = 单点故障。这比「已进兜底」更该提醒。"""
    payg = provider("payg", billing="payg", windows=())
    bench = mkb(tmp_path, [payg])
    events = bench.ctrl.tick(NOW)
    solo = [e for e in events if e.kind == "last_provider"]
    assert solo and solo[0].level == CRITICAL
    assert solo[0].detail == {"usable_plans": 0, "payg_usable": 1}


@pytest.mark.parametrize("configured", [False, True])
def test_last_provider_distinguishes_absent_http_pool_from_exhausted_pool(tmp_path, configured):
    """纯原生池没有 HTTP provider 不代表故障；已配置但耗尽仍须告警。"""
    p = provider("a")
    bench = mkb(tmp_path, [p] if configured else [])
    if configured:
        bench.prompt_for(p, 1000.0)
    solo = [event for event in bench.ctrl.tick(NOW) if event.kind == "last_provider"]
    assert bool(solo) is configured
    if configured:
        assert solo[0].detail == {"usable_plans": 0, "payg_usable": 0}
        assert "HTTP" in solo[0].message


def test_no_alert_when_pool_is_healthy(tmp_path):
    """正控：3 个健康 Plan + 1 个兜底 ⇒ 一条告警都不许有。"""
    control = ControlConfig(pool_capacity_low=1)
    bench = mkb(tmp_path, [provider("a"), provider("b"), provider("c"),
                           provider("payg", billing="payg", windows=())], control)
    assert bench.ctrl.tick(NOW) == []


# --------------------------------------------------------------------------- 兜底档

def test_payg_entry_alerts_immediately_then_every_30min(tmp_path):
    plans = [provider("a"), provider("b")]
    payg = provider("payg", billing="payg", windows=())
    bench = mkb(tmp_path, plans + [payg])

    first = bench.ctrl.note_request(payg, NOW)
    assert first is not None and first.kind == PAYG_ENTERED and first.level == CRITICAL
    assert "usable_plans" in first.detail
    # 紧接着的请求：⛔ 不许每个请求都叫一次
    assert bench.ctrl.note_request(payg, NOW + 1) is None
    assert bench.ctrl.note_request(payg, NOW + PAYG_REPEAT_S - 1) is None
    again = bench.ctrl.note_request(payg, NOW + PAYG_REPEAT_S)
    assert again is not None and again.level == WARNING, again


def test_returning_to_a_plan_resets_the_payg_clock(tmp_path):
    plan = provider("a")
    payg = provider("payg", billing="payg", windows=())
    bench = mkb(tmp_path, [plan, payg])
    assert bench.ctrl.note_request(payg, NOW) is not None
    assert bench.ctrl.note_request(plan, NOW + 10) is None      # 回到 Plan
    again = bench.ctrl.note_request(payg, NOW + 20)
    assert again is not None and again.level == CRITICAL, "重新进入兜底 ⇒ 又是第一次"


def test_explicit_payg_alias_does_not_claim_plan_fallback(tmp_path):
    payg = provider("payg", billing="payg", windows=())
    bench = mkb(tmp_path, [payg])
    assert bench.ctrl.note_request(payg, NOW, is_fallback=False) is None


def test_payg_cost_thresholds_are_daily_and_only_warn_in_availability_mode(tmp_path):
    payg = provider("payg", billing="payg", windows=(), meter=MeterSpec(input=1.0, output=1.0))
    control = quiet_control(
        payg=PaygLimits(daily_soft_limit_usd=1.0, daily_hard_limit_usd=20.0)
    )
    bench = mkb(tmp_path, [payg, *COMPANION], control)
    now = time.time()
    bench.led.record(payg.id, 5.0, now=now - 1.0)      # 超过软上限，未到硬上限
    events = bench.ctrl.tick(now)
    assert [e.kind for e in events] == [PAYG_COST_HIGH]
    assert events[0].detail["which"] == "soft" and events[0].level == WARNING
    assert bench.ctrl.tick(now) == [], "同一天同一档只报一次"

    bench.led.record(payg.id, 20.0, now=now - 0.5)     # 累计 25 > 硬上限
    events2 = bench.ctrl.tick(now)
    assert [e.kind for e in events2] == [PAYG_COST_HIGH]
    assert events2[0].detail["which"] == "hard"
    assert events2[0].level == CRITICAL
    # availability_first ⇒ 只告警，不拦
    assert events2[0].detail["blocking"] is False


# --------------------------------------------------------------------------- 鉴权

def test_auth_failure_has_its_own_event_and_is_throttled(tmp_path):
    p = provider("a")
    bench = mkb(tmp_path, [p, *COMPANION])
    ev = bench.ctrl.note_auth_failure(p, "401 invalid key")
    assert ev is not None and ev.kind == AUTH_FAILED and ev.level == CRITICAL
    assert "401" in ev.message
    assert bench.ctrl.note_auth_failure(p, "401 invalid key") is None


# --------------------------------------------------------------------------- 看板

def test_snapshot_has_no_side_effects_on_the_breaker(tmp_path):
    """snapshot 会被反复刷（看板），⛔ 不许吃掉半开探针、⛔ 不许改任何状态。"""
    p = provider("a")
    bench = mkb(tmp_path, [p, *COMPANION])
    for _ in range(3):
        bench.br.record_failure(p.id, "server_error", NOW)
    t = NOW + 31.0
    for _ in range(5):
        snap = bench.ctrl.snapshot(t)
    assert bench.br.allow(p.id, t) is True
    statuses = {row["provider"]: row["status"] for row in snap["providers"]}
    # 冷却已过 ⇒ 被测渠道必须回到 ACTIVE。陪跑渠道当然是 active，
    # 所以这里只对被测那一条断言，其余顺带核对「没被 snapshot 改坏」。
    assert statuses["a"] == "active", statuses
    assert set(statuses) == {"a", "z_payg", "z_plan"}, statuses
    assert snap["pool"]["usable_plans"] == 2        # a + z_plan
    assert snap["payg"]["mode"] == "availability_first"


def test_pool_forecast_refuses_to_sum_incompatible_units(tmp_path):
    """两份不同量纲的 remaining 相加是个「看起来像读数」的数 —— 必须拒给。"""
    a = provider("a")
    b = provider("b", meter=MeterSpec(input=3e-7, output=1.2e-6))
    bench = mkb(tmp_path, [a, b])
    fc = bench.ctrl.snapshot(NOW)["pool_forecast"]
    assert fc["eta_s"] is None
    assert "不可相加" in fc["reason"] or "口径不一致" in fc["reason"], fc


def test_pool_forecast_sums_when_units_match(tmp_path):
    a, b = provider("a"), provider("b")
    bench = mkb(tmp_path, [a, b])
    now = time.time()
    bench.led.record(a.id, 100.0, now=now - 3600.0)
    bench.led.record(b.id, 100.0, now=now - 3600.0)
    fc = bench.ctrl.snapshot(now)["pool_forecast"]
    assert fc["reason"] == ""
    # 池子共 2000 额度、已烧 200 ⇒ 剩 1800；过去 24h（池级口径的 lookback）烧 200
    # ⇒ 速度 200/86400 ⇒ 还能撑 9 天
    assert fc["remaining"] == pytest.approx(1800.0, abs=1.0)
    assert fc["burn_per_s"] == pytest.approx(200.0 / 86400.0, rel=0.05)
    assert fc["eta_s"] == pytest.approx(9 * 86400.0, rel=0.05)


def test_pool_forecast_does_not_double_count_two_legs_of_one_account(tmp_path):
    """⭐ 一个账号的两条协议腿读的是**同一本账** ⇒ 池级 ETA 必须按账号去重。

    不去重时两头都会错，而且都朝同一个方向：这个账号的已用在 remaining 里被减
    两遍、消耗在 burn 里被加两遍，**同时**上限被按腿数多算一份（3 条腿 × 1000
    而不是 2 个账号 × 1000）—— 池子看起来比实际宽裕得多，而数字仍然长得像读数。
    """
    openai_leg = provider("go__oc1", quota_key="oc1")
    cc_leg = provider("go_cc__oc1", quota_key="oc1")     # 同账号、另一条协议腿
    other = provider("go__oc2", quota_key="oc2")         # 另一个账号
    bench = mkb(tmp_path, [openai_leg, cc_leg, other])
    now = time.time()
    bench.led.record(openai_leg.ledger_key, 100.0, now=now - 3600.0)
    bench.led.record(other.ledger_key, 30.0, now=now - 3600.0)

    fc = bench.ctrl.snapshot(now)["pool_forecast"]
    assert fc["reason"] == ""
    # 池的 5h 上限按**账号**算：1000 × 2 = 2000（⛔ 不是 3 条腿 × 1000）
    # 已用：oc1 记 100（只算一遍）+ oc2 记 30 = 130 ⇒ 剩 1870
    assert fc["remaining"] == pytest.approx(2000.0 - 130.0, abs=1.0)
    assert fc["burn_per_s"] == pytest.approx(130.0 / 86400.0, rel=0.05)


def test_order_states_is_stable(tmp_path):
    from orchestra.control import order_states

    rows = [{"provider": "z", "status": "expired"}, {"provider": "b", "status": "active"},
            {"provider": "a", "status": "active"}, {"provider": "m", "status": "draining"}]
    got = [(r["status"], r["provider"]) for r in order_states(rows)]
    assert got == [("active", "a"), ("active", "b"), ("draining", "m"), ("expired", "z")]
