"""官方额度采集与「官方优先」的判据。

这里的样本**不是编的**：`MEASURED_*` 那两段是 2026-10-09 本机对
`GET https://opencode.ai/zen/go/v1/usage` 的实测响应，与同一时刻本地账本的读数
抄在一起 —— 两边方向相反（官方 weekly<monthly，本地 weekly>monthly），
这正是「不能拿本地美元反推官方 percent」的实证，也是本模块存在的理由。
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

# 2026-10-09 20:34（本机 CST = 12:34Z）三账号实测，原样抄录。
MEASURED_PAYLOAD = {
    "usage": {
        "rolling": {"status": "ok", "percent": 0, "resetsAt": "2026-10-09T17:34:37.498Z"},
        "weekly": {"status": "ok", "percent": 29, "resetsAt": "2026-10-12T00:00:00.000Z"},
        "monthly": {"status": "ok", "percent": 86, "resetsAt": "2026-10-23T07:31:47.000Z"},
    }
}
# 同一时刻本地账本（同一段窗）算出来的东西 —— 与官方**方向相反**。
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
    """把官方响应按 `engine.refresh_official_quota` 的同一条路径注进去。"""
    now = time.time() if now is None else now
    for up_name, win in parse_usage_payload(payload, now=now).items():
        local = spec.usage.mapped(up_name)
        limit = next(w.limit for w in spec.windows if w.name == local)
        qm.note_official(
            spec.ledger_key, local, limit=limit,
            used=win.used_fraction * limit, reset_at=win.reset_at,
            percent=win.percent, fetched_at=now,
        )


# --------------------------------------------------------------------------- 解析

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
    # ⚠️ `now` 必须显式给：夹具里的 reset-at 是**写死的绝对时刻**，而解析器有一条
    #    「reset-at 已过 ⇒ 该窗口按 0% 读」的规则（上面那条用例就是在钉它）。
    #    不给 now ⇒ 这条用例在 2026-10-15 03:34 之后**恒红**，而红相与「解析器坏了」
    #    一模一样 ⇒ 一个恒红的断言件给不出任何信号。取 1.792e9 = 两个 reset 之前。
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
    """reset-at 已过而 CPA 仍缓存 100% 时，不能挡住启动下一段 5h 的首次调用。"""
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
    """CPA 在账号间轮换：plus 的 7d 满额不应挡住 prolite 的空 7d；全满才判耗尽。"""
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

    # 两个 reset-at 都未到期，确保 100% 不会被既有的「过期归零」规则改写成 0%。
    now = 1_792_000_000.0
    payload = {"files": [
        auth_file("plus", plus_observed_at, 100, 1792023277),
        auth_file("prolite", prolite_observed_at, 0, 1792477188),
    ]}
    available = parse_cpa_management_payload(payload, now=now)["secondary"]
    assert available.percent == 0.0, "prolite 的 7d 仍是空的，CPA 可轮换到它"
    assert available.reset_at == pytest.approx(1792477188), "须保留选中账号自己的 reset-at"
    assert available.observed_at == pytest.approx(
        datetime.fromisoformat(prolite_observed_at).timestamp()
    )

    for file in payload["files"]:
        file["quota"]["signals"]["X-Codex-Secondary-Used-Percent"] = "100"
    exhausted = parse_cpa_management_payload(payload, now=now)["secondary"]
    assert exhausted.percent == 100.0, "所有账号都满额时仍须挡住"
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

    # ⚠️ `now` 必须显式给，与上面那条同因：夹具里的 reset-at 是**写死的绝对时刻**
    #    （secondary = 2026-10-20 14:19），而过期窗口按 0% 读是**正确行为**。
    #    不给 now ⇒ 这条用例在 2026-10-20 之后恒红，红相与「解析器坏了」一模一样。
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
    """`percent=0` 的 resetsAt 是**投影**不是锚点：实测两次取数分别是
    `17:34:12.748Z` / `17:34:18.186Z`（逐次随请求时刻平移 = 请求时刻 + 5h）。
    存成锚点，看板会每刷一次就往后跳一格。"""
    import datetime

    w = parse_usage_payload(MEASURED_PAYLOAD)
    assert w["rolling"].reset_at is None
    # 期望值从样本里的 ISO 字面量**现算**，⛔ 不手写 epoch（手写过一次，写错了）
    assert w["weekly"].reset_at == pytest.approx(
        datetime.datetime.fromisoformat("2026-10-12T00:00:00+00:00").timestamp()
    )
    assert w["monthly"].reset_at == pytest.approx(
        datetime.datetime.fromisoformat("2026-10-23T07:31:47+00:00").timestamp()
    )


def test_parse_tolerates_shape_aliases():
    """上游改过一次形状（包不包 `usage`、`percent` 的别名），宽进严出。"""
    plain = parse_usage_payload({"weekly": {"utilization": "12.5%", "reset_at": 1791734400}})
    assert plain["weekly"].percent == 12.5
    assert plain["weekly"].reset_at == pytest.approx(1791734400.0)


def test_parse_rejects_a_payload_with_no_windows():
    with pytest.raises(OfficialUsageError) as e:
        parse_usage_payload({"usage": {"note": "hello"}})
    assert e.value.kind == "shape"


def test_cloudflare_403_is_not_mistaken_for_no_subscription():
    """两种 403 处置相反：缺 UA ⇒ 改我们的请求头；无订阅 ⇒ 换账号。
    混成一种，排障会整条跑偏（仓库里为 403 已经踩过一次同类坑，见 region_blocked）。"""

    def handler(req: httpx.Request) -> httpx.Response:
        if "user-agent" not in {k.lower() for k in req.headers}:
            return httpx.Response(403, text="error code: 1010")
        return httpx.Response(403, json={"error": "no subscription"})

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    import asyncio

    with pytest.raises(OfficialUsageError) as e:
        asyncio.run(fetch_usage(c, base_url="https://x/zen/go", api_key="k",
                                headers={}, timeout_s=1))
    # 我们**总是**带 UA（DEFAULT_UA），所以这里命中的是「有 UA 但仍 403」= 无订阅
    assert e.value.kind == "no_subscription"


# --------------------------------------------------------------------------- 判据

def test_headroom_is_one_minus_official_percent_and_ignores_limit_and_meter():
    """本方案的核心不变量，同时是**负控**：

    `headroom` 必须等于 `1 - percent`，且**改 limit、改 meter 都不许改变它**。
    修复前这条是红的 —— 那时 headroom = 1 - 本地美元/自填 limit，改 limit 它就动，
    改单价它也动。没有这条负控，「官方优先」可以只被一句注释声称。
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
    """把实测的两边抄在一起：同一段窗里本地是 weekly 98.6% / monthly 49.3%，
    官方是 29% / 86% —— **方向相反** ⇒ 不存在一组单价/limit 能同时对上。
    这条测试的作用是把「不是调参问题」钉成可复现的事实。"""
    assert MEASURED_LOCAL["weekly_percent"] > MEASURED_LOCAL["monthly_percent"]
    w = parse_usage_payload(MEASURED_PAYLOAD)
    assert w["weekly"].percent < w["monthly"].percent


def test_missing_official_reading_falls_back_to_neither_side():
    """声明了 `usage:` 但此刻没有读数 ⇒ `official_unavailable` + 不约束。

    ⛔ 关键：**不许退回本地账本**。这里先在账本里把周窗塞满（旧口径下必然 draining），
    再断言 headroom 仍是 1.0 —— 若哪天有人把回退加回来，这条会立刻转红。
    """
    now = time.time()
    spec = go_spec()
    qm = manager()
    qm.ledger.record(spec.ledger_key, 14.99, now=now)     # 本地账本：周窗几乎满
    snap = {s.window: s for s in qm.snapshots(spec, now)}["7d"]
    assert snap.source == UNKNOWN_SOURCE
    assert snap.official_percent is None
    assert snap.headroom == 1.0, "没有官方读数时不该拿本地账本当闸门"
    ok, why = qm.can_reserve(spec, 100_000.0, now)
    assert ok, why


def test_admission_uses_percent_not_the_dollar_estimate():
    """准入判据换成官方 percent：96% ≥ 95% 拒；50% 时**不管预估多大**都放行。

    第二半是负控：旧口径下 `need`（meter 折算的美元）与 limit 同量级，
    一个偏大的预估就能把 50% 的账号挡掉 —— 那正是「单价取错一档就误判」的入口。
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
    """没声明 `usage:` 的渠道⇒ 旧行为逐位不变（与 activation_quantum 同一条纪律）。"""
    now = time.time()
    spec = replace(go_spec(), usage=None)
    qm = manager()
    qm.ledger.record(spec.ledger_key, 14.99, now=now)
    snap = {s.window: s for s in qm.snapshots(spec, now)}["7d"]
    assert snap.source == "local_ledger"
    assert snap.headroom < 0.01
    assert qm.can_reserve(spec, 1000.0, now)[0] is False


def test_official_reading_flips_draining_to_active():
    """本刀的**结局判据**：同一份本地账本、同一时刻，只看换了哪把尺子。

    实测现场：go2 的本地账本记着 $14.13（占配置周限的 94.2% ⇒ headroom 5.8% ⇒
    `DRAINING` ⇒ 不接新会话），而官方说周窗 28% / 月窗 14%。修复前三条 Go 腿全是
    `draining`，新会话只能落 CPA，CPA 一抖就进 DeepSeek PAYG。
    """
    from orchestra.lifecycle import Lifecycle
    from orchestra.router.breaker import Breaker
    from orchestra.types import ControlConfig

    # 固定到本机时区的周四：两日前的支出必定落在同一个「周一起」的 7d 窗内。
    # 用 time.time() 时，周一/周二运行会让该支出落到上一周，旧口径意外变 ACTIVE。
    from datetime import datetime
    now = datetime.fromisoformat("2026-10-15T12:00:00").timestamp()
    payload = {"usage": {"weekly": {"status": "ok", "percent": 28},
                         "monthly": {"status": "ok", "percent": 14}}}
    # 那 $14.13 是三天摊开的，⛔ 不能记在 `now`：一笔 14.13 会把 5h 滚动窗（限 6）
    # 直接记满 ⇒ 状态是 `exhausted` 而不是现场那个 `draining`。两天的偏移让这笔
    # 只落在 7d/30d 窗里，与线上形状一致。
    spent_at = now - 2 * 86400

    # ① 旧口径：只有本地账本 ⇒ DRAINING（不许接新会话）
    legacy = replace(go_spec(), usage=None)
    qm_old = manager()
    qm_old.ledger.record(legacy.ledger_key, 14.13, now=spent_at)
    st_old = Lifecycle(qm_old, Breaker(), ControlConfig()).state(legacy, now)
    assert st_old.status == "draining" and not st_old.accepts_new_session

    # ② 新口径：同一笔账本 + 官方读数 ⇒ ACTIVE（能接新会话）
    qm_new = manager()
    qm_new.ledger.record(legacy.ledger_key, 14.13, now=spent_at)  # 本地那笔**照样记着**
    spec = go_spec()
    inject(qm_new, spec, payload, now=now)
    st_new = Lifecycle(qm_new, Breaker(), ControlConfig()).state(spec, now)
    assert st_new.status == "active" and st_new.accepts_new_session, st_new


def test_unmetered_plan_is_labelled_not_printed_as_full_quota():
    """CPA/Plus 那一类（上游按消息数计、报不出每 token 价）**建不出窗口** ⇒
    `windows: []` ⇒ headroom 恒 1.0，与「额度充足」逐字相同。
    这条钉住「它必须带一个 metered=False 与一句人话」，否则读的人会把
    「没有读数」当成「还有一堆额度」—— 与本次事故同一个读法。
    """
    from orchestra.lifecycle import Lifecycle
    from orchestra.router.breaker import Breaker
    from orchestra.types import ControlConfig

    spec = ProviderSpec(
        id="cliproxy_codex_anthropic", adapter="anthropic", base_url="http://127.0.0.1:8317",
        api_key_env="CPA_KEY", cache_domain="cliproxy_codex_anthropic", billing="plan",
        windows=(),   # ← 就是这一条
    )
    qm = manager()
    qm.register(spec)
    row = qm.dashboard()[spec.id]
    assert row["metered"] is False and row["headroom"] == 1.0
    assert "不保护它的额度" in (row["note"] or "")

    life = Lifecycle(qm, Breaker(), ControlConfig())
    snap = next(r for r in life.snapshot([spec]) if r["provider"] == spec.id)
    assert snap["metered"] is False


def test_unknown_source_word_is_the_same_literal_in_both_modules():
    """`lifecycle` 运行时不 import `manager`（config↔router 有环），那个源词是
    **逐字重复**的一份。重复就得有东西盯着 —— 否则改一边，另一边的判断静默失效。"""
    from orchestra.lifecycle import _UNKNOWN_SOURCE
    from orchestra.quota.manager import UNKNOWN_SOURCE

    assert _UNKNOWN_SOURCE == UNKNOWN_SOURCE


def test_forecast_is_undefined_when_official_reading_missing():
    """没有官方读数时不许外推 ETA：`remaining` 是「不约束」的 limit，拿它除 burn
    会印出一个看着具体、其实没依据的「约 1.0 天后耗尽」（离线 `status` 实测过）。"""
    from orchestra.lifecycle import Lifecycle
    from orchestra.router.breaker import Breaker
    from orchestra.types import ControlConfig

    now = time.time()
    spec = go_spec()
    qm = manager()
    qm.ledger.record(spec.ledger_key, 5.0, now=now - 600)     # 有 burn 速度
    fc = Lifecycle(qm, Breaker(), ControlConfig()).forecast(spec, now)
    assert fc.eta_s is None and "官方读数缺失" in (fc.note or ""), fc


def test_stale_official_reading_still_counts_and_is_marked():
    """过期只标 stale：数值与准入照旧（一份 30 分钟前的官方 percent 仍是官方口径），
    但看板必须看得出它旧了。"""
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

# 2026-10-28 本机实测的脱敏回归样本：邮箱为保留测试域名，保留断言所需结构和数值。
# 关键事实：`limits["gemini-3.8-flash-tiered"].remaining == "100%"`、remainingFraction 1，
# 而**同一时刻**同一模型的推理返回 429 "You have exhausted your capacity … reset after
# 2h0m0s"。两份读数互相打架，本模块存在的理由就是把「有额度」这件事证明出来。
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
    """`remainingFraction` 是**剩余**，而本仓的 `percent` 是**已用** ⇒ 必须取反。

    搞反的后果：一条满额度的腿被读成 100% 已用 ⇒ 准入直接判死，比不读还糟。
    """
    w = parse_antigravity_limits(MEASURED_ANTIGRAVITY, model="gemini-3.8-flash-tiered")["quota"]
    assert w.percent == 0.0, "remainingFraction=1 ⇒ 已用 0%"
    assert w.headroom == 1.0
    assert w.reset_at == pytest.approx(
        parse_moment("2026-10-28T15:29:36Z"), abs=1
    )


def test_antigravity_limits_keep_pool_available_when_one_account_is_low():
    """池内其他账号仍有额度时，不应因一个账号余量低而摘除整个模型。"""
    two = deepcopy(MEASURED_ANTIGRAVITY)
    tight = deepcopy(two["accounts"][0])
    tight["email"] = "other@example.com"
    tight["limits"]["gemini-3.8-flash-tiered"] = {
        "remaining": "20%", "remainingFraction": 0.2, "resetTime": "2026-10-28T15:29:36Z",
    }
    two["accounts"].append(tight)
    w = parse_antigravity_limits(two, model="gemini-3.8-flash-tiered")["quota"]
    assert w.percent == pytest.approx(0.0), "池内仍有一个满额账号，应保留模型准入"
    for account in two["accounts"]:
        account["limits"]["gemini-3.8-flash-tiered"]["remainingFraction"] = 0
    exhausted = parse_antigravity_limits(two, model="gemini-3.8-flash-tiered")["quota"]
    assert exhausted.percent == 100.0, "全部账号耗尽时仍须摘除模型"
    two["accounts"][1]["limits"]["gemini-3.8-flash-tiered"]["remainingFraction"] = 1
    two["accounts"][1]["enabled"] = False
    disabled = parse_antigravity_limits(two, model="gemini-3.8-flash-tiered")["quota"]
    assert disabled.percent == 100.0, "已禁用账号不能使耗尽的池重新可用"


def test_antigravity_limits_skip_invalid_accounts_and_missing_models():
    """无效账号 / 缺该模型读数的账号不是「额度 0%」，它们只是**没有读数**。"""
    payload = deepcopy(MEASURED_ANTIGRAVITY)
    payload["accounts"][0]["isInvalid"] = True
    with pytest.raises(OfficialUsageError) as exc:
        parse_antigravity_limits(payload, model="gemini-3.8-flash-tiered")
    assert exc.value.kind == "shape"


# 2026-10-28 19:19 本机实测的脱敏回归样本 —— **同一份响应里两个字段互相打架**：
# `modelRateLimits[...].isRateLimited = true`（2 小时后恢复），而
# `limits[...].remainingFraction = 0.9998646`（看着还剩 99.99%）。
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
    """代理缓存的 `isRateLimited=true` 不能盖过实时推理验证的 200。

    2026-10-28 19:57 本机：同一响应中 3.8 / 2.5 的 flag 都是 true、resetTime 在两小时后，
    但对两个模型各发真实 `/v1/messages` 都返回 200。若把缓存 flag 当硬门禁，用户会
    被网关拒绝，尽管渠道实际能推理。余额读数仍有 99.98% ⇒ 准入应可用；真实错误由
    router 的短冷却处理，下一次请求再试。
    """
    w = parse_antigravity_limits(
        MEASURED_ANTIGRAVITY_RATE_LIMITED, model="gemini-3.8-flash-tiered"
    )["quota"]
    assert w.percent == pytest.approx((1 - 0.9998646) * 100)
    assert w.headroom > 0.99


def test_not_rate_limited_account_still_reads_the_fraction():
    """正控：未限流标志下仍按 remainingFraction 计算。"""
    w = parse_antigravity_limits(MEASURED_ANTIGRAVITY, model="gemini-3.8-flash-tiered")["quota"]
    assert w.percent == 0.0
    assert w.headroom == 1.0


def test_cached_rate_limit_flag_does_not_poison_healthier_account():
    """账号池按可用余量最高者准入，缓存限流标志不代替真实推理结果。"""
    payload = deepcopy(MEASURED_ANTIGRAVITY_RATE_LIMITED)
    healthy = deepcopy(MEASURED_ANTIGRAVITY["accounts"][0])
    healthy["email"] = "other@example.com"
    healthy["limits"]["gemini-3.8-flash-tiered"]["remainingFraction"] = 0.5
    payload["accounts"].append(healthy)
    w = parse_antigravity_limits(payload, model="gemini-3.8-flash-tiered")["quota"]
    assert w.percent == pytest.approx((1 - 0.9998646) * 100)
