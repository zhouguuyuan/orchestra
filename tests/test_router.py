"""路由层测试：粘滞优先 / Plan 优先 / PAYG 兜底 / 能力过滤 / 熔断 / pacing。"""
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
    CliproxySpec,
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


# --------------------------------------------------------------------------- 粘滞

def test_sticky_wins_even_when_another_scores_higher(tmp_path):
    a = provider("a", windows=[W5H])
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])

    d1 = r.select(req("s1"), now=time.time())
    assert d1.provider.id == "a" and not d1.stuck_to_session

    # 让 b 明显更「香」：a 用掉 90%，b 全新
    led.record("a", 900.0)
    d2 = r.select(req("s1"), now=time.time())
    assert d2.provider.id == "a", "老 session 不搬家 —— 搬家 = 一次全额 cache miss"
    assert d2.stuck_to_session and d2.reason.startswith("sticky")


def test_new_session_can_land_elsewhere(tmp_path):
    a = provider("a", windows=[W5H])
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    r.select(req("s1"), now=time.time())
    led.record("a", 950.0)
    d = r.select(req("s2"), now=time.time())
    assert d.provider.id == "b", "新 session 应该分流到更空的那个"


def test_cache_domain_hint_beats_underuse(tmp_path):
    a = provider("a", domain="dom_x", windows=[W5H])
    b = provider("b", domain="dom_y", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    led.record("a", 800.0)          # a 更满，但请求点名要 dom_x
    d = r.select(req("s1", hint="dom_x"), now=time.time())
    assert d.provider.id == "a", "显式 cache 域提示的权重必须高过「谁更空」"


def test_high_priority_plan_is_selected_before_lower_priority_plan(tmp_path):
    """GPT Plus 恢复高 priority 后，新 session 冷路径先试它。"""
    gpt = provider("gpt", priority=4000)
    go = provider("go", priority=80)
    cfg, r, led, qm, aff, br = build(
        tmp_path, [gpt, go], [("gpt", "m"), ("go", "m")]
    )
    d = r.select(req("new-session"), now=time.time())
    assert d.provider.id == "gpt", d.reason
    assert d.reason.startswith("plan-select score="), d.reason


# --------------------------------------------------------------------------- 分层

def test_plan_pool_preferred_over_payg(tmp_path):
    a = provider("a", billing="plan", windows=[W5H])
    p = provider("p", billing="payg", windows=[])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, p], [("a", "m"), ("p", "m")])
    for i in range(5):
        d = r.select(req(f"s{i}"), now=time.time())
        assert d.provider.id == "a", "只要还有 plan 能用，就绝不动付费兜底"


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


# --------------------------------------------------------------------------- 能力

def test_capability_filter_blocks_silent_downgrade(tmp_path):
    weak = provider("weak", caps={"tool_calling"}, windows=[W5H])
    strong = provider("strong", caps={"tool_calling", "vision"}, windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [weak, strong],
                                     [("weak", "m"), ("strong", "m")])
    d = r.select(req("s1", caps=frozenset({"vision"})), now=time.time())
    assert d.provider.id == "strong", (
        "不能让不支持该能力的模型接单 —— 那类 bug 表现为「请求成功但行为悄悄变了」"
    )


def test_model_without_declared_caps_is_not_treated_as_universal(tmp_path):
    bare = provider("bare", caps=set(), windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [bare], [("bare", "m")])
    with pytest.raises(NoProviderAvailable):
        r.select(req("s1", caps=frozenset({"vision"})), now=time.time())


# --------------------------------------------------------------------------- 熔断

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

    # 冷却过后进入半开，探针成功即恢复
    later = now + 61
    assert br.allow("a", later) is True
    br.record_success("a", 0.1, later)
    assert br.state("a", later) == "closed"


def test_thinking_only_answer_does_not_count_as_a_provider_failure(tmp_path):
    """只有 thinking、没有可见 text **不是渠道故障**，不能把熔断打开。

    现场（2026-10-24）：Claude Code 的小请求让每条腿都返回 thinking-only，
    网关当时把它记成 server_error ⇒ 四条腿全部 cooldown ⇒ 粘滞会话
    `503 deepseek_anthropic: sticky 失效 —— status=cooldown`。
    判据取两侧：同一批次数换成一个**真正**的渠道错误，熔断必须照样打开。
    """
    a = provider("a", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a], [("a", "m")])
    now = time.time()
    for _ in range(3):
        r.on_error(a, "empty_text", None, now)
    assert br.state("a", now) == "closed", "thinking-only 被打成了渠道故障"

    for _ in range(3):
        r.on_error(a, "server_error", None, now)
    assert br.state("a", now) == "open", "真渠道错误反而不计了"


def test_half_open_leg_does_not_take_new_sessions_while_a_healthy_one_exists(tmp_path):
    """半开的腿不接新会话 —— 除非它到期该探了。

    现场（2026-10-16）：CPA 的出口断了，熔断开在半开位；而它的 `priority=4000` 让
    `_by_score` 里它照样压过健康的 Go 腿（+40 分 vs `W_ERROR × error_rate` 的 20 分
    上限）⇒ 每个新会话都先去撞一次几十秒的超时再换腿。

    判据取**两侧**（只测「选了 b」的话，把 a 整个删掉也绿）：
      ① 半开且未到期 ⇒ 必须选健康的 b（⛔ 不是「碰巧选了 b」：a 的 priority 更高）；
      ② 到期后同一条腿必须**能被探到** —— 熔断器只在探针成功时才闭合，
         永不选它 = 上游恢复了它也永远回不来（Plus 那一格静默失效）。
    """
    a = provider("a", windows=[W5H], priority=4000)     # 平时最优先的那一格
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    now = time.time()
    for _ in range(3):
        br.record_failure("a", "server_error", now)
    assert br.state("a", now) == "open"

    half = now + 61.0                                   # cooldown_s=60 ⇒ 冷却到期 = 半开
    assert br.state("a", half) == "half_open"
    d1 = r.select(req("s1"), now=half)
    assert d1.provider.id == "b", (
        f"半开的腿在健康腿还在时不该接新会话，实得 {d1.provider.id}（reason={d1.reason}）"
    )

    # 到期该探一次：这条腿必须重新进池，否则它拿不到探针、永远回不到 closed
    due = half + 61.0
    assert br.probe_due("a", due) is True
    d2 = r.select(req("s2"), now=due)
    assert d2.provider.id == "a", (
        f"该探的那一发必须放它进池，实得 {d2.provider.id}（reason={d2.reason}）"
    )


def test_all_plans_half_open_still_picks_one_so_it_can_recover(tmp_path):
    """负控：**没有**健康腿时，半开的腿照常被选 —— 探针是它唯一的活路。"""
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
    assert br.state("a", now) == "closed", "400 是请求本身错，切了也一样错"


def test_quota_exhausted_does_not_trip_breaker(tmp_path):
    a = provider("a", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a], [("a", "m")])
    now = time.time()
    for _ in range(10):
        br.record_failure("a", "quota_exhausted", now)
    assert br.state("a", now) == "closed", "额度耗尽由 QuotaManager 管，不该双重惩罚"


def test_payg_quota_exhaustion_trips_breaker(tmp_path):
    payg = provider("payg", billing="payg", windows=[])
    cfg, r, led, qm, aff, br = build(tmp_path, [payg], [("payg", "m")])
    now = time.time()
    for _ in range(3):
        r.on_error(payg, "quota_exhausted", now=now)
    assert br.state("payg", now) == "open", "无窗口 PAYG 没有 QuotaManager 封禁点，必须冷却"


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
        assert same_request.value.reasons.count("paid: 本次请求内已失败过") == 1

        with pytest.raises(NoProviderAvailable) as new_request:
            router.select(req("new"), now=now + delay - 1)
        assert new_request.value.reasons.count("paid: 额度耗尽（1s 后重新探测）") == 1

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
    assert br.allow("a", t) is True          # 进入半开
    br.record_failure("a", "server_error", t)
    assert br._st["a"]["cooldown"] == min(first * 2, br.max_cooldown_s)


def test_considering_a_candidate_does_not_burn_its_probe_slot(tmp_path):
    """考察候选⛔不许取半开探针号（2026-10-15 实测缺陷的回归）。

    一轮 select 会把**每个**候选都过一遍、最终只用其中一个。若考察路径调
    `allow()`（取号），没被选中的腿的号就没人归还 ⇒ 此后 `allow()` 恒 False，
    这条腿被永远判成「熔断 half_open」—— 看板上读不出异常（那是 half_open 而不是
    open），代价是每次请求都掉进 PAYG 兜底烧现金 + 偶发 503。
    """
    a = provider("a", windows=[W5H])
    b = provider("b", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    now = time.time()
    for pid in ("a", "b"):
        for _ in range(3):
            br.record_failure(pid, "server_error", now)

    t = now + 61                     # 两条腿的冷却都到期 ⇒ 都处于可探测的半开
    d = r.select(req("s1"), now=t)
    other = "b" if d.provider.id == "a" else "a"

    # 被选中的那条：号**应该**已经被取走（探针真的在飞）—— 守住「不许把取号一起删掉」
    assert br.allow(d.provider.id, t) is False, "选中的腿没取号 ⇒ 半开放进来两个探针"
    # 只被考察过的那条：号必须还在手上（旧实现这里恒 False）
    assert br.allow(other, t) is True, "考察把没被选中的腿的探针号吃掉了"


def test_select_skips_a_leg_whose_probe_slot_is_taken(tmp_path):
    """取不到号的候选要**换掉**，⛔ 不是把请求打到一个刚熔断的腿上。

    这是 `select()` 里 blocked 重选分支的规格。can_probe 与 allow 的判据今天逐字
    相同、且 select 全程同步（无 await）⇒ 这条分支当下够不着；用 monkeypatch 制造
    「考察说行、取号却失败」，免得它变成一段从没跑过的死代码。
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

    assert calls == ["a", "b"], f"取号失败的候选没有被换掉：{calls}"
    assert d.provider.id == "b"


def test_probe_slot_survives_a_non_counting_failure(tmp_path):
    """**不计数**的失败（400 请求本身错）也必须归还半开号。

    一次真实调用已经回来了，那个号就已经用掉；计数与否是另一件事。
    归还放在计数判定之后 ⇒ 这几类错误会把号永久留在手上。
    """
    br = Breaker(failure_threshold=3, cooldown_s=30.0)
    now = 1_000_000.0
    for _ in range(3):
        br.record_failure("a", "server_error", now)

    t = now + 31
    assert br.allow("a", t) is True                 # 半开取号
    br.record_failure("a", "invalid_request", t)    # 400：不计数
    assert br.state("a", t) == "half_open", "400 不许把熔断状态改掉"
    assert br.allow("a", t + 1) is True, "不计数的失败把半开号留在了手上"


def test_retry_after_sets_the_exact_reopen_time(tmp_path):
    """上游给了 Retry-After 就按它开闸，⛔ 不用熔断器的短冷却去猜。

    订阅类额度是 **5h 滚动窗**：窗口耗尽时 429 自带 `Retry-After` = 距重置的秒数
    （实测 3189）。这条腿没有窗口、没有额度封禁点，只能封在熔断器上 —— 按退避去猜
    会在窗口还开着的时候反复白撞 429；按 Retry-After 封，到点那次探针正好落在
    重置之后，首次调用随即启动新的 5h 计时。
    """
    codex = provider("codex", billing="plan", windows=[])
    cfg, r, led, qm, aff, br = build(tmp_path, [codex], [("codex", "m")])
    now = 1_000_000.0
    r.on_error(codex, "quota_exhausted", 3189.0, now=now)

    assert br.state("codex", now) == "open", "上游说了什么时候恢复，得按它封"
    assert br.allow("codex", now + 3188) is False, "冷却没封到 Retry-After 那个时刻"
    assert br.allow("codex", now + 3190) is True, "到点该放那一个探针了"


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
    """无 Retry-After 时用 CPA 的 5h reset-at，不从 429 时刻另加一整窗。"""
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
    """上游没给 Retry-After 时用**短**兜底，并让官方 5h/7d 读数接管长等待。

    额度窗的机制是「**重置之后要有一次调用**，才会开启下一段 5h 计时」⇒ 封得越久，
    那段计时开始得越晚，恢复本身就来得越晚。所以这层兜底只封 600s；后续是否仍需
    等待由 CPA 官方 5h / weekly percentage 决定，不把 600s 写进 quota 长账。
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

    assert br.state("codex", now) == "open", "额度耗尽要当场封"
    assert br.allow("codex", now + 599) is False
    assert br.allow("codex", now + 601) is True, "无 Retry-After 时兜底不该延误到 5h"


def test_live_readout_overrides_the_upstream_quota_sentence(tmp_path):
    """实测（2026-10-28，本机 Antigravity 代理）：同一时刻两条读数互相打架。

        推理 429 → "You have exhausted your capacity on gemini-3.8-flash-tiered.
                    Quota will reset after 2h0m0s."
        `/account-limits` → gemini-3.8-flash-tiered remaining=100%,
                            modelRateLimits.isRateLimited=false

    Google 那句是**容量**类错误（服务端过载），代理把它翻译成了「额度耗尽」。
    照着它封 2h ⇒ 一条满额度的腿被网关自己停掉；用户看到的就是「tier 1 用完该轮到
    tier 2，tier 2 明明有额度却没被用」。

    判据：声明了 `live_readout` 的渠道，只要实时读数**新鲜且确有剩余**，就把封禁
    降级成瞬时故障（熔断器短冷却），⛔ 不用上游给的 2h 时刻。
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

    # 上游 Retry-After 是 7200s，但本轮 readout 明确说还有余量 ⇒ 只让路 1s，
    # 不记 provider breaker failure（否则几个并发请求就会把整档一起封掉）。
    from orchestra.router.router import CAPACITY_SHED_COOLDOWN_S

    assert br.state("gem", now) == "open"
    assert br._st["gem"]["opened_until"] == pytest.approx(now + CAPACITY_SHED_COOLDOWN_S)

    # 连续削峰仍只让路 1s，不指数上升到 900s；窗口重读与请求负责重新验证。
    for _ in range(5):
        r.on_error(gem, "quota_exhausted", 7200.0, now=now)
    assert br._st["gem"]["opened_until"] == pytest.approx(now + CAPACITY_SHED_COOLDOWN_S)
    assert br.allow("gem", now + 2) is True, "削峰让路一秒后允许新探针"


def test_multi_account_cpa_quota_failure_stays_at_account_scope(tmp_path):
    """一个 CPA 账号耗尽不能把同组多账号 provider 封到 Retry-After。"""
    spec = replace(
        provider("cpa", windows=[W5H]),
        cliproxy=CliproxySpec(
            group="codex", accounts={"c-a": "a.json", "c-b": "b.json"}
        ),
    )
    _cfg, _router, _ledger, _qm, _aff, breaker = build(
        tmp_path, [spec], [("cpa", "m")]
    )
    now = 1_000_000.0

    _router.on_error(spec, "quota_exhausted", retry_after_s=86400.0, now=now)

    assert breaker.state("cpa", now) == "closed"
    assert breaker._st["cpa"]["consecutive"] == 0
    assert "cpa" not in _router._quota_bans
    assert breaker.allow("cpa", now + 1.0) is True


def test_non_cpa_quota_failure_keeps_retry_after_provider_cooldown(tmp_path):
    """CPA 特例不能改变普通 provider 的精确 Retry-After 语义。"""
    spec = replace(
        provider("plain", windows=[W5H]),
        usage=UsageEndpointSpec(
            path="/usage", format="usage", window_map={"primary": "5h"}
        ),
    )
    _cfg, router, _ledger, _qm, _aff, breaker = build(
        tmp_path, [spec], [("plain", "m")]
    )
    now = 1_000_000.0

    router.on_error(spec, "quota_exhausted", retry_after_s=42.0, now=now)

    assert breaker._st["plain"]["opened_until"] == pytest.approx(now + 42.0)
    assert router._quota_bans["plain"] == pytest.approx(now + 42.0)


def test_live_readout_flag_absent_keeps_the_upstream_sentence(tmp_path):
    """反向判据：没有声明 `live_readout` 的渠道，行为必须与改动前**逐字相同**。

    否则这次改动会把所有「额度耗尽就用 Retry-After 精确封」的渠道一起松掉
    —— 那条封禁对 Codex 的 5h 窗是承重的（见上面 test_retry_after_sets_the_exact…）。
    """
    codex = provider("codex", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    codex = replace(codex, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        window_map={"quota": "quota"},          # ⛔ 没有 live_readout
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [codex], [("codex", "m")])
    now = 1_000_000.0
    qm.note_official(codex.ledger_key, "quota", limit=100.0, used=0.0,
                     reset_at=now + 2 * 3600, percent=0.0, fetched_at=now)

    r.on_error(codex, "quota_exhausted", 7200.0, now=now)
    assert br._st["codex"]["opened_until"] == pytest.approx(now + 7200.0)


def test_transient_plan_failure_blocks_paid_last_resort_during_capacity_shed(tmp_path):
    """瞬时容量削峰（1s 冷却）绝不上付费兜底，交由 engine 救援重试。"""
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

    # 1. 模拟上游返回 429 削峰（live_readout 确有余量 ⇒ 1s 瞬时冷却）
    r.on_error(gem, "quota_exhausted", 7200.0, now=now)
    assert br.transiently_open("gem", now) is True

    # 2. 瞬时故障期间，付费 last_resort 必须被封堵，抛出 NoProviderAvailable 给 engine 救援
    with pytest.raises(NoProviderAvailable) as exc:
        r.select(req("s1"), now=now)
    assert "PAYG 未启用：Plan 额度未确认耗尽或仍有临时故障" in str(exc.value)

    # 3. 1.5 秒后削峰冷却结束，自动恢复选 Plan，绝不产生现金
    d = r.select(req("s1"), now=now + 1.5)
    assert d.provider.id == "gem"



def test_stale_live_readout_does_not_override_the_upstream(tmp_path):
    """读数**过期**时不许推翻上游 —— 那是拿旧数当新数，比多封一次更坏。

    ⚠️ 但「不推翻」不等于「照抄 2 小时」：这条渠道仍带 `live_readout`，
    下一轮读数（默认 300s）就会把真实状态读回来 ⇒ 封禁同样封顶到短兜底。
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

    assert br.state("gem", now) == "open", "旧读数不能证明此刻还有额度 ⇒ 仍要封"
    assert br._st["gem"]["opened_until"] == pytest.approx(now + QUOTA_BLIND_COOLDOWN_S)
    assert br._st["gem"]["opened_until"] < now + 7200.0


def test_live_readout_channel_caps_the_upstream_ban(tmp_path):
    """上游 Retry-After 与真实推理可能矛盾；额度读数渠道只短暂退避、再实测。"""
    from orchestra.router.router import QUOTA_BLIND_COOLDOWN_S

    gem = provider("gem", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    gem = replace(gem, usage=UsageEndpointSpec(
        path="/account-limits", format="antigravity_limits",
        auth="webui-password", auth_env="WEBUI_PASSWORD",
        live_readout=True, window_map={"quota": "quota"},
    ))
    cfg, r, led, qm, aff, br = build(tmp_path, [gem], [("gem", "m")])
    now = 1_000_000.0
    # 实测形状：被限时 `limits.remainingFraction` 仍接近 1，而 `isRateLimited=true`
    # ⇒ 解析后 percent=100（这就是「读数认同上游」的那种状态）
    qm.note_official(gem.ledger_key, "quota", limit=100.0, used=100.0,
                     reset_at=now + 2 * 3600, percent=100.0, fetched_at=now)

    r.on_error(gem, "quota_exhausted", 7200.0, now=now)
    assert br._st["gem"]["opened_until"] == pytest.approx(now + QUOTA_BLIND_COOLDOWN_S)
    assert br._st["gem"]["opened_until"] < now + 7200.0


def test_probe_slot_expires_so_a_leaked_ticket_cannot_freeze_a_leg(tmp_path):
    """兜底：号取走且**没有任何归还**时，`probe_ttl_s` 过后必须自动作废。

    只靠 record_* 归还，漏网路径（取了号、那笔调用既没成功也没失败）就是永久停摆；
    这条控制件专门喂「取号 + 不归还」，旧实现下恒 False。
    """
    br = Breaker(failure_threshold=3, cooldown_s=30.0, probe_ttl_s=300.0)
    now = 1_000_000.0
    for _ in range(3):
        br.record_failure("a", "server_error", now)

    t = now + 31
    assert br.allow("a", t) is True              # 取号，且**永不归还**
    assert br.allow("a", t + 1) is False, "号还在手上，不该放第二个探针"
    assert br.allow("a", t + 301) is True, "漏网的号没有过期 ⇒ 这条腿永久停摆"


# --------------------------------------------------------------------------- pacing

def test_pacing_prefers_underused_fixed_window(tmp_path):
    import datetime

    # 用固定周窗，且把「现在」伪造成周一之后很久 —— 时间过了 80%，a 只用 10%
    monday = datetime.datetime(2026, 10, 5, 0, 0)
    now = (monday + datetime.timedelta(days=6)).timestamp()
    a = provider("a", windows=[WindowSpec("7d", 604800, 1000.0, "fixed")])
    b = provider("b", windows=[WindowSpec("7d", 604800, 1000.0, "fixed")])
    cfg, r, led, qm, aff, br = build(tmp_path, [a, b], [("a", "m"), ("b", "m")])
    led.record("a", 100.0, now=now)      # 10%
    led.record("b", 800.0, now=now)      # 80%
    assert r.pacing_debt(a, now) > r.pacing_debt(b, now)
    d = r.select(req("s_new"), now=now)
    assert d.provider.id == "a", "周额度不用完就浪费 ⇒ 新 session 优先给欠用的"


def test_rolling_windows_contribute_zero_pacing(tmp_path):
    a = provider("a", windows=[W5H])
    cfg, r, led, qm, aff, br = build(tmp_path, [a], [("a", "m")])
    assert r.pacing_debt(a, time.time()) == 0.0


def test_live_readout_channel_never_escalates_past_the_cap(tmp_path):
    """连续 5xx 也不许把实时读数渠道的冷却爬到 900s。

    实测（2026-10-28）：Google 的按模型限流是 `actualResetMs: 300000`（5 分钟）的窗口，
    而熔断器按 30→60→…→900s 爬 ⇒ 一条余量 100% 的腿被自己停了 15 分钟，
    `./gw.sh gemini` 于是报「两条腿都在熔断中」，用户看到的就是「有额度却说不可用」。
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
        assert br.allow("gem", t) is True          # 半开
        r.on_error(gem, "server_error", None, now=t)
        assert br._st["gem"]["cooldown"] <= LIVE_READOUT_COOLDOWN_S
        assert br._st["gem"]["opened_until"] == pytest.approx(t + LIVE_READOUT_COOLDOWN_S)


def test_channel_without_live_readout_still_escalates_to_max(tmp_path):
    """负控：没有实时读数的渠道照旧爬到 `max_cooldown_s`（不能顺手把所有渠道都松掉）。"""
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
    """只给 5h 配了官方读数、7d 没有 ⇒ 削峰判据不能因此恒 False。

    实测（2026-10-28，E2E）：配置里同时有 5h 与 7d、而 `usage.window_map` 只有
    `{quota: 5h}` 时，旧判据要求**每个**窗口都新鲜 ⇒ `capacity_shed()` 永远 False，
    削峰这条路一次都没生效，于是又退回「400 + 长封禁」。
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

    # 负控：覆盖到的窗口真的快满了 ⇒ 不再算削峰
    qm.note_official(gem.ledger_key, "5h", limit=100.0, used=99.0,
                     reset_at=now + 3600, percent=99.0, fetched_at=now)
    assert r.capacity_shed(gem, now) is False

    # 负控：读数过期 ⇒ 不许乐观
    qm.note_official(gem.ledger_key, "5h", limit=100.0, used=1.0,
                     reset_at=now + 3600, percent=1.0, fetched_at=now - 86400)
    assert r.capacity_shed(gem, now) is False


def test_live_readout_auth_breaker_is_capped(tmp_path):
    """实时读数渠道偶发的上游 auth 401 不应把这条腿扣在 900s 冷却里。

    Antigravity 曾只返回一次 OAuth token 401，之后同模型直连就 200；但 AUTH 默认会
    长封禁 900s，连健康备份腿也因 sticky 503 而被用户看成「Gemini 坏了」。仅 live
    readout 渠道按 120s 上限，其余 provider 的静态凭据错误仍保留长冷却。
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
    """负控：静态凭据错误仍用 max_cooldown，不能把范围扩大到所有渠道。"""
    plain = provider("plain", windows=[WindowSpec("quota", 1800, 100.0, "rolling")])
    cfg, r, led, qm, aff, br = build(tmp_path, [plain], [("plain", "m")])
    now = 1_000_000.0
    for _ in range(3):
        r.on_error(plain, AUTH, None, now=now)
    assert br._st["plain"]["opened_until"] == pytest.approx(now + br.max_cooldown_s)
