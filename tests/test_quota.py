"""额度层测试：窗口边界、冻结/结算、并发不超卖、多窗口取最紧。"""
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


# --------------------------------------------------------------------------- 窗口

def test_rolling_window_has_no_future_reset():
    w = WindowSpec(name="5h", seconds=18000, limit=100, mode="rolling")
    start, reset = window_bounds(w, now=1_000_000.0)
    assert start == 1_000_000.0 - 18000
    assert reset == 1_000_000.0, "滚动窗没有未来归零点，reset 只能由账本推出"


def test_fixed_weekly_window_starts_monday():
    import datetime

    # 2026-10-06 是周二
    ts = datetime.datetime(2026, 10, 6, 12, 0).timestamp()
    w = WindowSpec(name="7d", seconds=604800, limit=1000, mode="fixed")
    start, reset = window_bounds(w, now=ts)
    start_dt = datetime.datetime.fromtimestamp(start)
    assert start_dt.weekday() == 0, "周窗应锚在周一"
    assert start_dt.hour == 0 and start_dt.minute == 0
    assert pytest.approx(reset - start, abs=1) == 604800


def test_rolling_elapsed_is_degenerate_and_excluded_from_pacing():
    w = WindowSpec(name="5h", seconds=18000, limit=100, mode="rolling")
    assert elapsed_fraction(w, now=time.time()) == 1.0, (
        "滚动窗 elapsed 恒为 1 ⇒ 若参与 pacing，所有 plan 都会显得「欠用」"
    )


# --------------------------------------------------------------------------- 账本

def test_reserve_blocks_double_spend(tmp_path):
    led = Ledger(tmp_path / "l.db")
    led.reserve("p", 60.0)
    led.reserve("p", 30.0)
    now = time.time()
    used = led.usage("p", now - 10, now + 10, now)
    assert used == 90.0, "两笔冻结都要计入已占用，否则并发会超卖"

    # 一笔结算掉，金额按实际值走
    rid = led.reserve("p", 50.0)
    led.settle(rid, 5.0)
    used = led.usage("p", now - 10, now + 10, time.time())
    assert used == 90.0 + 5.0

    # 释放的那笔不再占额度
    rid2 = led.reserve("p", 100.0)
    led.release(rid2)
    assert led.usage("p", now - 10, now + 10, time.time()) == 95.0


def test_expired_reservation_is_released(tmp_path):
    led = Ledger(tmp_path / "l.db")
    now = time.time()
    led.reserve("p", 100.0, ttl_s=-1.0, now=now)   # 立刻过期
    assert led.purge_expired(now) == 1
    assert led.usage("p", now - 10, now + 10, now) == 0.0, (
        "异常退出留下的冻结必须能过期释放，否则会永久漏额"
    )


# --------------------------------------------------------------------------- 多窗口

def test_admission_requires_every_window(tmp_path):
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    now = time.time()
    spec = make_spec([
        WindowSpec("5h", 18000, 1000.0, "rolling"),
        WindowSpec("7d", 604800, 100.0, "fixed"),
    ])
    qm.register(spec)
    led.record("p", 95.0, now=now)     # 周额度只剩 5

    ok, why = qm.can_reserve(spec, 50.0, now)
    assert not ok and "7d" in why, (
        "5h 还剩很多也不能放行 —— 最紧的那个窗口说了算"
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
    assert amount == 150.0, "必须按实际 usage 结算，估计值只用于冻结"
    now = time.time()
    assert led.usage("p", now - 10, now + 10, now) == 150.0


def test_metered_provider_is_not_permanently_inadmissible(tmp_path):
    """配了每 token 单价 + 美元窗口的渠道，必须**真的能被选中**。

    实测过的失效（2026-10-06，真实 Go 套餐）：结算按 `meter.amount()` 记**美元**，
    而准入拿的是引擎的 `estimated_usage`（**token 数**）直接和窗口 limit 比大小。
    单价低于 1 时几百 token 永远大过个位数美元 ⇒ 该渠道恒不可用，
    而且**不报错**，只是路由不选它，请求静默降级到付费兜底。
    判据用「剩余额度充足时必须放行」，⛔ 不是「它会拒绝」——
    后者在修复前也是绿的（它什么都拒）。
    """
    meter = MeterSpec(input=1.4e-6, output=4.4e-6, cache_read=2.6e-7)
    spec = make_spec([WindowSpec("5h", 18000, 3.0, "rolling")], meter=meter)
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    now = time.time()
    qm.register(spec)

    # 一个典型的 200 token 预估：按 peak 单价折算是 8.8e-4 美元，远小于 3.0
    ok, why = qm.can_reserve(spec, 200.0, now)
    assert ok, f"额度充足却拒绝 ⇒ 单位又拧了：{why}"

    # 冻结也必须落在同一单位上，否则账本里会多出一笔 token 级的虚假占用。
    # 读 `usage()` 而不是读冻结表 —— 窗口消费的正是这个量，读别的等于绕开待检路径。
    rid = qm.reserve(spec, 200.0)
    assert led.stats()["open_reservations"] == 1
    reserved = led.usage("p", now - 60, now + 60, now)
    assert pytest.approx(reserved, rel=1e-9) == 200.0 * 4.4e-6, (
        f"冻结额必须和窗口同单位（美元），实得 {reserved!r}"
    )

    # 拿不到 usage 时回退结算，同样必须按美元记 —— 记成 200.0 会让窗口瞬间爆掉
    amount = qm.settle(rid, spec, None, 200.0)
    assert pytest.approx(amount, rel=1e-9) == 200.0 * 4.4e-6, (
        f"无 usage 的回退结算走了原始 token 数，实得 {amount!r}"
    )
    assert qm.can_reserve(spec, 200.0, now)[0], "一笔小账不该把窗口占满"


def test_default_meter_keeps_old_behavior_bit_for_bit(tmp_path):
    """没配单价的配置必须逐位不变：默认 meter 的折算率是恒等变换。
    这条是上面那条的负控 —— 没有它，把 quote 写成任意系数都能让上面变绿。"""
    spec = make_spec([WindowSpec("5h", 18000, 1000.0, "rolling")])
    led = Ledger(tmp_path / "l.db")
    qm = QuotaManager(led)
    qm.register(spec)
    ok, why = qm.can_reserve(spec, 500.0, time.time())
    assert ok, why
    ok, _ = qm.can_reserve(spec, 1001.0, time.time())
    assert not ok, "阈值必须仍然恰好落在 limit 上"
    now = time.time()
    qm.reserve(spec, 500.0)
    assert led.usage("p", now - 60, now + 60, now) == 500.0


def test_dashboard_does_not_round_small_amounts_to_zero(tmp_path):
    """看板必须能显示「小额但真实」的消耗。

    实测过的失效（2026-10-06）：`dashboard()` 对 limit/used/remaining 统一
    `round(x, 3)`，而配了真实单价的渠道一个窗口的单位是**美元**，
    一次调用只花 2.58e-05 ⇒ used 印成 `0.0`、remaining 印成满额。
    结果是看板一整天都显示 100%，然后某一步突然掉下来 ——
    这种「一直满、然后突然不满」的读数是**假的平稳**，比直接报错更危险，
    因为它会被当成「额度还很多」的证据使用。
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
    # 这笔真实花费 = 100*1.4e-6 + 50*4.4e-6 = 3.6e-4，round(...,3) 会印成 0.0
    w = qm.dashboard()["p"]["windows"][0]
    assert w["used"] > 0, f"机器读数被取整成 0 了：{w!r}"
    assert w["remaining"] < w["limit"], f"剩余额度必须真的减少：{w!r}"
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


# --------------------------------------------------------------------------- 采集

def test_classify_splits_two_kinds_of_429():
    rpm = classify_error(429, {"error": {"type": "rate_limit_error"}}, "")
    quota = classify_error(429, {"error": {"type": "insufficient_quota"}}, "")
    assert rpm == RATE_LIMIT
    assert quota == QUOTA_EXHAUSTED
    assert rpm != quota, "限流是暂时的，额度耗尽要等 reset —— 混为一谈会疯狂重试"


def test_region_block_is_not_auth():
    """地区封锁必须和「凭据坏了」分开 —— 同为 403，处置**完全相反**。

    实测（2026-10-06，本机）openai_official 经代理返的就是下面这具 body。
    判成 AUTH 的后果：运维读到的信号是「去查 key / 查余额」，
    而真正要动的是**出口地区** —— 排查方向整个反过来。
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
    assert got == REGION_BLOCKED, f"地区封锁被判成了 {got}"
    assert got != AUTH


def test_antigravity_quota_exhausted_400_is_retryable_not_fatal():
    """Google 把「额度耗尽」包在 **400** 里，且用的是 RESOURCE_EXHAUSTED 这个词。

    实测（2026-10-24，本机 Antigravity 代理，真实响应体的形状）：
        400 RESOURCE_EXHAUSTED: You have exhausted your capacity on gemini-3.
        Quota will reset after 1h59m59s.

    ⛔ 判成 INVALID_REQUEST 的代价是实测过的：那条分类是**不可重试**的 ⇒
    请求带着 400 直接回给客户端，tier 3 / tier 4 一次都没被调用。
    """
    body = {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": "400 RESOURCE_EXHAUSTED: You have exhausted your capacity on "
                   "gemini-3. Quota will reset after 1h59m59s.",
    }}
    got = classify_error(400, body, "")
    assert got == QUOTA_EXHAUSTED, f"额度耗尽被判成了 {got}"
    assert got not in FATAL_CLIENT, "判成不可重试 ⇒ 后面的兜底档永远轮不到"
    assert retry_after_from_text(json.dumps(body)) == 7199.0


def test_antigravity_region_block_400_is_not_invalid_request():
    """同一个代理把「地区不受支持」也包在 400 里（实测原样）：

        {"code":400,"message":"User location is not supported for the API use.",
         "status":"FAILED_PRECONDITION"}

    ⛔ 归成 INVALID_REQUEST ⇒ 直接回给客户端，排查方向变成「去查请求体」，
    而真正要动的是**出口地区 / 账号地区**。
    """
    body = {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": 'invalid_request_error: {\n  "error": {\n    "code": 400,\n'
                   '    "message": "User location is not supported for the API use.",\n'
                   '    "status": "FAILED_PRECONDITION"\n  }\n}\n',
    }}
    got = classify_error(400, body, "")
    assert got == REGION_BLOCKED, f"地区封锁被判成了 {got}"


def test_retired_upstream_model_id_is_retryable_not_fatal():
    """上游把这个模型下线了 ⇒ 该渠道配错，**换下一个渠道**，不是客户端的错。

    实测（2026-10-24，本机 OpenCode Zen Go，真实响应体）：
        {"type":"error","error":{"type":"api_error",
         "message":"Upstream request failed: Model is unavailable."}}
    ⛔ 判成 INVALID_REQUEST 的代价：它当时正好是 `smart-cc` 的最后一格 ⇒
    整条会话收到 400，再没有候选可退。
    """
    body = {"type": "error", "error": {
        "type": "api_error",
        "message": "Upstream request failed: Model is unavailable.",
    }}
    got = classify_error(400, body, "")
    assert got == MODEL_UNAVAILABLE, f"上游模型下线被判成了 {got}"
    assert got in RETRYABLE and got not in FATAL_CLIENT


def test_deprecated_model_410_is_model_unavailable_not_unknown():
    """上游把模型**改名/下线**时回 410 + "has been deprecated"。实测（2026-10-28，本机）：

        410 {"error":{"type":"api_error",
             "message":"Model deepseek-flash has been deprecated.
                        Use deepseek-v4.1-flash instead."}}

    ⛔ 判成 UNKNOWN 的代价是实测过的：UNKNOWN 在 `RETRYABLE` 里但**不在 `NO_COUNT`**
    ⇒ 每撞一次就记一次熔断失败，三次之后整条 Go 腿进 cooldown 并指数退避
    ⇒ 表现为「tier 3 明明还有额度，却一次都没真正被用上，流量直接掉到 tier 4 的 PAYG」。
    而它的正确处置与「模型下架」完全一样：换下一个渠道，⛔ 不是冷却这条腿。
    """
    body = {"type": "error", "error": {
        "type": "api_error",
        "message": "Model deepseek-flash has been deprecated. "
                   "Use deepseek-v4.1-flash instead.",
    }}
    got = classify_error(410, body, "")
    assert got == MODEL_UNAVAILABLE, f"模型下架被判成了 {got}"
    assert got in RETRYABLE and got not in FATAL_CLIENT


def test_unrelated_deprecation_wording_does_not_widen_the_model_hint():
    """`deprecated` 必须带主语 —— 否则「参数已废弃」这种**请求侧** 400 会被吞进模型类。

    收紧的判据：模型类的关键词只认 "has been deprecated" 这类完整说法；
    普通的 "deprecated" 字样仍然是 INVALID_REQUEST（请求本身的问题）。
    """
    body = {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": "parameter `temperature` is deprecated for this model",
    }}
    assert classify_error(400, body, "") == INVALID_REQUEST


def test_plain_400_keeps_its_own_class_but_the_chain_may_retry_it():
    """两件事分开钉：

    ① **分类**不能被关键词扩权：没有那些特征串的普通 400 仍是 `INVALID_REQUEST`；
    ② **策略**是另一回事：这一版起 400 也会换腿（客户端依赖本网关，回给它 400
        等于当场断；同一条请求在另一家能过是实测过的），所以 `FATAL_CLIENT` 为空。

    只测①会漏掉「策略退回致命」；只测②会漏掉「分类被放宽」。
    """
    assert classify_error(400, {"error": {"message": "messages: field required"}}, "") == INVALID_REQUEST
    assert FATAL_CLIENT == frozenset(), "400 又被判成致命 ⇒ 客户端会直接吃 400 而不是换腿"


def test_plain_403_is_still_auth():
    """负控：**普通** 403（key 坏了 / 无权限）必须仍是 AUTH。

    没有这条，把「所有 403 都当地封锁」也能让上面那条变绿 ——
    那样真正该换 key 的故障会被误诊成「去换地区」，反向的假阳性同样贵。
    """
    assert classify_error(403, {"error": {"message": "Invalid API key"}}, "") == AUTH
    assert classify_error(401, {"error": {"message": "Unauthorized"}}, "") == AUTH


def test_region_block_is_counted_and_retried_deliberately():
    """两个处置决定，各自有理由，所以要钉住：

    - **要计数**（不在 NO_COUNT）：不计数则熔断器永不打开，
      每一发请求都还会先去撞一次地区封锁，白跑一次往返。
    - **仍算可重试**：代理是**按渠道**配的（`provider.proxy`），
      换到另一个出口的渠道是真能通的 ⇒ 本次请求内不该直接放弃。
    """
    assert REGION_BLOCKED not in NO_COUNT
    assert REGION_BLOCKED in RETRYABLE


def test_region_block_gets_max_cooldown_like_auth():
    """地区封锁要拿**最长**冷却：它不会自己好，只有换出口才会变。"""
    from orchestra.router.breaker import Breaker

    br = Breaker(failure_threshold=1, cooldown_s=30.0, max_cooldown_s=900.0)
    br.record_failure("p", REGION_BLOCKED, now=1000.0)
    h = br.health(now=1000.0)["p"]
    assert h["state"] == "open"
    assert h["reopen_in_s"] == 900.0, (
        f"地区封锁只拿到 {h['reopen_in_s']}s 冷却，会一直白跑往返：{h!r}"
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
    """空滚动窗**没有归零点**。

    这里印 0（或 now）会让看板出现 reset_in=0.0s —— 读起来像「马上就要重置」，
    而实际上额度一笔没动。假读数比缺读数危险，所以必须是 None。
    """
    w = WindowSpec(name="5h", seconds=18000, limit=100, mode="rolling")
    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    qm.register(make_spec([w]))

    snap = qm.snapshots(qm.spec("p"))[0]
    assert snap.reset_at is None, "窗内一笔都没有 ⇒ 没有归零点"
    assert qm.dashboard()["p"]["windows"][0]["reset_in_s"] is None

    # 正控：只要窗内真有一笔，就必须报出一个真实的归零点 ——
    # 否则上面那条判据在「功能整个没实现」时也会通过。
    now = time.time()
    qm.ledger.record("p", 10.0, now=now)
    snap2 = qm.snapshots(qm.spec("p"), now=now)[0]
    assert snap2.reset_at is not None
    assert 0 < snap2.reset_at - now <= 18000 + 1


# --------------------------------------------------------------------------- 账本键

def test_ledger_key_falls_back_to_id():
    """单腿渠道（没配 quota_key）逐位不变：账本键就是 provider id。

    ⛔ 这个「不变」是承重的：全仓的单腿渠道都靠它，改错方向等于把它们的历史
    账本全部读丢（读数变 0，而 0 是最危险的假绿）。
    """
    spec = make_spec([WindowSpec(name="5h", seconds=18000, limit=100, mode="rolling")])
    assert spec.ledger_key == spec.id == "p"


def test_shared_ledger_key_requires_the_same_caliber(tmp_path):
    """一个账本键 = 一份额度、**一套口径** —— 口径不同就在注册期拒。

    meter 不同 ⇒ 两条腿记进同一本账的数不同量纲，相加没有意义；
    windows 不同 ⇒ 从窗口少的那条腿看过去，headroom 只按那几个窗口算，
    账号显得比实际更健康。两个都是**静默**错（不报错，只是数偏大/偏小）。
    """
    w5h = WindowSpec(name="5h", seconds=18000, limit=3.0, mode="rolling")
    w7d = WindowSpec(name="7d", seconds=604800, limit=9.0, mode="fixed")
    base = ProviderSpec(
        id="go__oc1", adapter="openai_compatible", base_url="http://x",
        api_key_env="K", cache_domain="d1", quota_key="oc1", windows=(w5h,),
    )

    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    # 同键、同口径 ⇒ 放行（这是正常形态：一个账号的两条协议腿）
    qm.register(base)
    qm.register(replace(base, id="go_cc__oc1", cache_domain="d2"))

    # 同键、meter 不同 ⇒ 拒
    with pytest.raises(ValueError, match="口径不同"):
        qm.register(replace(base, id="go_cc2__oc1", meter=MeterSpec(input=2.0)))
    # 同键、窗口表不同 ⇒ 拒
    with pytest.raises(ValueError, match="口径不同"):
        qm.register(replace(base, id="go_cc3__oc1", windows=(w7d,)))

    # 正控：换一个**不共享**的键，同样的 meter/windows 差异必须放行 ——
    # 否则上面两条断言在一个「register 对任何重复都抛」的实现上也会通过。
    qm.register(replace(base, id="go_cc4__oc9", quota_key="oc9", meter=MeterSpec(input=2.0)))
    qm.register(replace(base, id="go_cc5__oc8", quota_key="oc8", windows=(w7d,)))


# --------------------------------------------------------------------------- 账本维护

def test_backup_to_carries_uncheckpointed_wal(tmp_path):
    """⛔ 只 `cp ledger.db` 会丢掉 WAL 里那一段 —— 而最近的写入恰恰都在那儿。

    迁移前要备份，所以这个「备份到底备到了什么」本身就是一条判据。
    """
    src = Ledger(tmp_path / "l.db")
    src.record("p", 3.0)
    dst = src.backup_to(tmp_path / "copy.db")
    assert Ledger(dst).usage("p", 0.0, time.time() + 1, time.time()) == pytest.approx(3.0)


def test_migrate_keys_moves_the_open_reservations_too(tmp_path):
    """迁移要连**冻结**一起搬。

    只搬 `charges` 时，在飞的那几笔会留在旧键上 —— 迁完等于凭空多出一份额度
    （`usage` 把未过期的 open 冻结也算在已用里）。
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
