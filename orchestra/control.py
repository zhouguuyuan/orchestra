"""控制面（Control Plane）：把生命周期读数变成**事件**。

和路由的关系：**单向**。控制面读 quota/breaker/lifecycle，产物只有事件；
它⛔不参与选渠道、⛔不修改任何额度状态。这样「提醒」这条链上任何一处出问题
都不会让请求走错路 —— 反过来，请求路径上的抖动也不会让提醒乱叫。

状态机里唯一有记忆的东西是「上一次是什么」：
- `_prev[provider]` —— 用来判转移（恢复、池容量回升）；
- `_tier_done`     —— 到期预警逐档只发一次（更宽的档在跨过时一并销账）；
- `_payg_since`    —— 连续处于兜底档多久（决定要不要补一次提醒）。

⚠️ 去重放在**这里**而不是 EventBus：跨档销账（T-7d 的档在 T-2d 才启动时
应该被直接销掉、不发）需要在「不投递」的前提下记一笔，EventBus 的 `once`
没有这个语义。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Iterable

from .events import (
    AUTH_FAILED,
    CRITICAL,
    INFO,
    NOTICE,
    WARNING,
    Event,
    EventBus,
    FORECAST_LOW,
    LAST_PROVIDER,
    PAYG_COST_HIGH,
    PAYG_ENTERED,
    PLAN_EXPIRED,
    PLAN_EXPIRING,
    POOL_CAPACITY_LOW,
    PROVIDER_RECOVERED,
    QUOTA_EXHAUSTED,
    QUOTA_LOW,
)
from .lifecycle import ACTIVE, BAD, DRAINING, EXHAUSTED, EXPIRED, Lifecycle, day_start
from .types import ControlConfig, ProviderSpec

# 兜底档持续这么久还没回 Plan，就再提醒一次（不是每个请求都提醒）
PAYG_REPEAT_S = 1800.0
# 额度吃紧的提醒冷却：同一 provider 一小时最多一条
QUOTA_LOW_COOLDOWN_S = 3600.0


class ControlPlane:
    def __init__(
        self,
        cfg: Any,
        lifecycle: Lifecycle,
        bus: EventBus,
        control: ControlConfig | None = None,
    ) -> None:
        self.cfg = cfg
        self.lifecycle = lifecycle
        self.bus = bus
        self.control = control or ControlConfig()
        self._prev: dict[str, str] = {}
        self._tier_done: set[str] = set()
        self._payg_since: float | None = None
        self._payg_repeat_at: float = 0.0
        self._pool_low = False
        self._last_provider = False
        self.ticks = 0

    # ------------------------------------------------------------------ 规格

    def specs(self) -> list[ProviderSpec]:
        return list(self.cfg.providers.values())

    # ------------------------------------------------------------------ 一次巡检

    def tick(self, now: float | None = None) -> list[Event]:
        """跑一轮。返回本轮**真的投递出去**的事件（测试与看板都读它）。"""
        now = time.time() if now is None else now
        self.ticks += 1
        out: list[Event] = []
        specs = self.specs()
        for spec in specs:
            out.extend(self._tick_provider(spec, now))
        out.extend(self._tick_pool(specs, now))
        out.extend(self._tick_payg(specs, now))
        return out

    def _tick_provider(self, spec: ProviderSpec, now: float) -> list[Event]:
        out: list[Event] = []
        st = self.lifecycle.state(spec, now)
        prev = self._prev.get(spec.id)
        self._prev[spec.id] = st.status

        # 恢复：先清去重记忆，再报。⛔ 顺序反了会把「恢复了」也一起静音掉。
        if prev is not None and prev in BAD and st.status == ACTIVE:
            self.bus.forget(spec.id)
            self._tier_done = {k for k in self._tier_done if not k.startswith(f"{spec.id}:")}
            ev = self._fire(
                PROVIDER_RECOVERED,
                INFO,
                f"已恢复（原状态 {prev}），新会话将重新进入 Plan 池；"
                f"已在兜底档上的老会话**不强迁**（它的缓存建在那边）",
                spec.id,
                {"prev": prev, "headroom": st.headroom},
            )
            if ev:
                out.append(ev)

        if st.status == EXPIRED:
            ev = self._fire(
                PLAN_EXPIRED,
                CRITICAL,
                "订阅已到期，已从新会话池摘除；请求将自动走下一个可用渠道",
                spec.id,
                {"expires_at": st.expires_at},
                once="expired",
            )
            if ev:
                out.append(ev)
        else:
            ev = self._tick_expiry(spec, st, now)
            if ev:
                out.append(ev)

        if st.status == EXHAUSTED:
            ev = self._fire(
                QUOTA_EXHAUSTED,
                WARNING,
                "额度已耗尽（headroom=0），本渠道已摘除",
                spec.id,
                {"headroom": st.headroom},
                once=f"exhausted:{int(day_start(now))}",
            )
            if ev:
                out.append(ev)
        elif st.status == DRAINING:
            ev = self._fire(
                QUOTA_LOW,
                WARNING,
                f"额度吃紧 headroom={st.headroom:.4f} < {self.control.drain_headroom:.4f}，"
                f"不再接**新**会话（已有会话照跑，避免重付缓存）",
                spec.id,
                {"headroom": st.headroom},
                once="low",
                cooldown_s=QUOTA_LOW_COOLDOWN_S,
            )
            if ev:
                out.append(ev)

        if spec.is_plan and st.status == ACTIVE:
            ev = self._tick_forecast(spec, now)
            if ev:
                out.append(ev)
        return out

    def _tick_expiry(self, spec: ProviderSpec, st: Any, now: float) -> Event | None:
        """到期预警逐档一次。

        跨档销账：若进程在 T-2d 才启动，规则上 T-7d 与 T-3d 两档同时「已越过」，
        但⛔不能连发两条 —— 只发最紧的那一档，并把更宽的档直接记为已发。
        """
        if st.expires_in_s is None:
            return None
        hit = [t for t in sorted(self.control.expiry_warn_s) if st.expires_in_s <= t]
        if not hit:
            return None
        tightest = hit[0]
        newly = [t for t in hit if f"{spec.id}:{t}" not in self._tier_done]
        for t in hit:
            self._tier_done.add(f"{spec.id}:{t}")
        if not newly:
            return None
        level = CRITICAL if tightest <= 3600 else (WARNING if tightest <= 86400 else NOTICE)
        span = st.expires_in_s
        human = f"{span / 3600.0:.1f} 小时" if span < 86400 else f"{span / 86400.0:.1f} 天"
        return self._fire(
            PLAN_EXPIRING,
            level,
            f"还有 {human} 到期（{time.strftime('%Y-%m-%d %H:%M', time.localtime(st.expires_at))}）；"
            f"到期后本渠道自动摘除，服务不停",
            spec.id,
            {"expires_in_s": st.expires_in_s, "tier": tightest},
            once=f"expiry_{tightest}",
        )

    def _tick_forecast(self, spec: ProviderSpec, now: float) -> Event | None:
        fc = self.lifecycle.forecast(spec, now)
        if fc.eta_s is None or fc.eta_s > self.control.forecast_horizon_s:
            return None
        return self._fire(
            FORECAST_LOW,
            NOTICE,
            f"按最近 {fc.lookback_s / 3600.0:.0f}h 的消耗速度（{fc.burn_per_s * 86400:.4g}/天）"
            f"预计 {fc.eta_s / 86400.0:.1f} 天后耗尽",
            spec.id,
            {"eta_s": fc.eta_s, "burn_per_s": fc.burn_per_s, "remaining": fc.remaining},
            once="eta",
            cooldown_s=43200.0,
        )

    def _tick_pool(self, specs: list[ProviderSpec], now: float) -> list[Event]:
        out: list[Event] = []
        cap = self.lifecycle.pool(specs, now)
        low = cap.total_plans > 0 and cap.usable_plans <= self.control.pool_capacity_low
        if low and not self._pool_low:
            breakdown = "、".join(f"{k} {v}" for k, v in sorted(cap.by_status.items()))
            ev = self._fire(
                POOL_CAPACITY_LOW,
                WARNING,
                f"Plan 池只剩 {cap.usable_plans}/{cap.total_plans} 个能接新会话（{breakdown}）。"
                f"此刻服务正常，但离「只剩兜底档」不远了：建议续费或增加 Plan",
                None,
                {"usable": cap.usable_plans, "total": cap.total_plans, "by_status": cap.by_status},
            )
            if ev:
                out.append(ev)
        self._pool_low = low

        # 只剩一个可用渠道（含兜底）⇒ 单点故障。比「已进兜底」更该提醒：
        # 进兜底说明还有得用，只剩一个是「再坏一个就全停」。
        total_usable = cap.usable_plans + cap.payg_usable
        # 没有配置 HTTP 渠道的原生池，不属于这个 HTTP 容量告警的观测范围。
        solo = bool(specs) and total_usable <= 1
        if solo and not self._last_provider:
            ev = self._fire(
                LAST_PROVIDER,
                CRITICAL,
                f"HTTP 池只剩 {total_usable} 个可用渠道（Plan 可用 {cap.usable_plans}，"
                f"兜底可用 {cap.payg_usable}）。HTTP 请求缺少冗余或已不可用；原生目标状态需独立检查",
                None,
                {"usable_plans": cap.usable_plans, "payg_usable": cap.payg_usable},
            )
            if ev:
                out.append(ev)
        self._last_provider = solo
        return out

    def _tick_payg(self, specs: list[ProviderSpec], now: float) -> list[Event]:
        """兜底档的当日消费阈值。软上限只提醒，硬上限按 mode 决定（见 PaygLimits）。"""
        out: list[Event] = []
        pl = self.control.payg
        if pl.daily_soft_limit_usd is None and pl.daily_hard_limit_usd is None:
            return out
        day = int(day_start(now))
        for spec in specs:
            if spec.is_plan or spec.is_free:
                continue
            spend = self.lifecycle.payg_spend_today(spec, now)
            if pl.daily_soft_limit_usd is not None and spend >= pl.daily_soft_limit_usd:
                ev = self._fire(
                    PAYG_COST_HIGH,
                    WARNING,
                    f"当日消费 ${spend:.6g} 已达软上限 ${pl.daily_soft_limit_usd:.6g}"
                    + ("" if pl.mode == "availability_first" else "（mode=cost_first）"),
                    spec.id,
                    {"spend_today": spend, "limit": pl.daily_soft_limit_usd, "which": "soft"},
                    once=f"payg_soft:{day}",
                )
                if ev:
                    out.append(ev)
            if pl.daily_hard_limit_usd is not None and spend >= pl.daily_hard_limit_usd:
                blocked, _why = pl.blocks(spend)
                ev = self._fire(
                    PAYG_COST_HIGH,
                    CRITICAL,
                    f"当日消费 ${spend:.6g} 已达硬上限 ${pl.daily_hard_limit_usd:.6g}；"
                    + ("已开始拒绝兜底请求（mode=cost_first）" if blocked
                       else "按 availability_first 仍在放行，仅告警"),
                    spec.id,
                    {"spend_today": spend, "limit": pl.daily_hard_limit_usd,
                     "which": "hard", "blocking": blocked},
                    once=f"payg_hard:{day}",
                )
                if ev:
                    out.append(ev)
        return out

    # ------------------------------------------------------------------ 请求侧入口

    def note_request(
        self,
        spec: ProviderSpec,
        now: float | None = None,
        *,
        is_fallback: bool = True,
        plan_rejections: tuple[str, ...] = (),
    ) -> Event | None:
        """记录**从 Plan 失败后进入兜底**的请求，不记录显式 PAYG 别名。

        从请求路径调用 ⇒ 只允许 O(1) 内存操作与入队，⛔ 不许有网络或磁盘。
        （`plan_rejections` 是路由层算好的字符串，这里只是搬运，不产生 IO。）

        ⚠️ 「当前可用 Plan N/M」是**池子**的读数，⛔ 不是**本次请求候选集**的读数：
        两者可以同时为「9/9」与「一条都用不上」（能力不符 / 本次已失败 / 熔断…）。
        只印前者，读告警的人看到的就是「还有一堆额度却在烧兜底」这种查不出病因的
        句子 —— 所以这里必须把**逐条落选理由**一并印出来。
        """
        now = time.time() if now is None else now
        if spec.is_plan or spec.is_free:
            self._payg_since = None
            self._payg_repeat_at = 0.0
            return None
        if not is_fallback:
            return None
        if self._payg_since is None:
            self._payg_since = now
            self._payg_repeat_at = now + PAYG_REPEAT_S
            cap = self.lifecycle.pool(self.specs(), now)
            why = "；".join(plan_rejections) or "（未记录落选理由）"
            return self._fire(
                PAYG_ENTERED,
                CRITICAL,
                f"已进入兜底档 {spec.id}：现在每个 token 都在产生额外现金成本。"
                f"当前可用 Plan {cap.usable_plans}/{cap.total_plans}。"
                f"Plan 腿逐条落选原因：{why}。"
                f"建议续费已有 Plan 或增加新的 Plan",
                spec.id,
                {
                    "usable_plans": cap.usable_plans,
                    "total_plans": cap.total_plans,
                    "plan_rejections": list(plan_rejections),
                },
            )
        if now >= self._payg_repeat_at:
            self._payg_repeat_at = now + PAYG_REPEAT_S
            mins = (now - self._payg_since) / 60.0
            return self._fire(
                PAYG_ENTERED,
                WARNING,
                f"已在兜底档连续运行 {mins:.0f} 分钟，Plan 池仍未恢复",
                spec.id,
                {"payg_since": self._payg_since},
            )
        return None

    def note_auth_failure(self, spec: ProviderSpec, detail: str = "") -> Event | None:
        """鉴权失败单列一类：它⛔不会被熔断计数（改 key 才行），最容易被静默吞掉。"""
        return self._fire(
            AUTH_FAILED,
            CRITICAL,
            f"鉴权失败：{detail or '上游拒绝了这个 key'}。"
            f"换 key 之前本渠道会一直被跳过 —— 这是配置问题，不是网络抖动",
            spec.id,
            {"detail": detail},
            once="auth",
            cooldown_s=3600.0,
        )

    # ------------------------------------------------------------------ 看板

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        specs = self.specs()
        cap = self.lifecycle.pool(specs, now)
        return {
            "now": now,
            "ticks": self.ticks,
            "providers": self.lifecycle.snapshot(specs, now),
            "pool": {
                "total_plans": cap.total_plans,
                "usable_plans": cap.usable_plans,
                "continuable_plans": cap.continuable_plans,
                "payg_usable": cap.payg_usable,
                "by_status": cap.by_status,
            },
            "pool_forecast": self._pool_forecast(specs, now),
            "payg": {
                "in_payg_since": self._payg_since,
                "soft_limit_usd": self.control.payg.daily_soft_limit_usd,
                "hard_limit_usd": self.control.payg.daily_hard_limit_usd,
                "mode": self.control.payg.mode,
            },
            "events": self.bus.recent(30),
            "notifier_errors": list(self.bus.errors),
        }

    def _pool_forecast(
        self, specs: list[ProviderSpec], now: float, lookback_s: float = 86400.0
    ) -> dict[str, Any] | None:
        """池级 ETA。⛔ 只在**单位一致**时给数：meter 或窗口表不同的 Plan 各有各的
        量纲（一个是美元等价值、一个是 credit 数），把 remaining 相加得到的数
        看起来像读数、实际没有定义。不一致就返回 None 并把原因写出来。
        """
        plans = [s for s in specs if s.is_plan and s.windows]

        def sig(s: ProviderSpec) -> tuple:
            return (
                (s.meter.input, s.meter.output, s.meter.cache_read, s.meter.cache_write),
                tuple(sorted((w.name, w.seconds, w.limit, w.mode) for w in s.windows)),
            )

        if not plans:
            return {"eta_s": None, "reason": "池里没有带额度窗口的 Plan"}
        if len({sig(s) for s in plans}) > 1:
            return {
                "eta_s": None,
                "reason": "池内 Plan 的 meter/窗口口径不一致 ⇒ 额度单位不可相加，池级 ETA 无定义",
            }
        # ⛔ 按**账本键**去重，且放在口径检查**之后**：口径是每条腿各自声明的，
        # 先让「同一个账号的两条腿口径不同」在这里也露出破绽。同一个账号的多条
        # 协议腿读的是同一本账，不去重就把这个账号的已用与消耗各数两遍 ——
        # 池级剩余被估小、burn 被估大，ETA 直接缩水一半。
        bodies: dict[str, ProviderSpec] = {}
        for s in plans:
            bodies.setdefault(s.ledger_key, s)
        plans = list(bodies.values())
        burn = sum(
            self.lifecycle.quota.ledger.usage(s.ledger_key, now - lookback_s, now, now)
            for s in plans
        ) / lookback_s
        per_window: dict[str, float] = {}
        for name in {w.name for w in plans[0].windows}:
            limit = used = 0.0
            for s in plans:
                snap = [x for x in self.lifecycle.quota.snapshots(s, now) if x.window == name]
                if snap:
                    limit += snap[0].limit
                    used += snap[0].used
            per_window[name] = max(0.0, limit - used)
        remaining = min(per_window.values()) if per_window else 0.0
        eta = remaining / burn if burn > 0 else None
        return {
            "remaining": remaining,
            "burn_per_s": burn,
            "eta_s": eta,
            "per_window_remaining": per_window,
            "reason": "" if burn > 0 else "最近无消耗 ⇒ 外推无定义",
        }

    # ------------------------------------------------------------------ 内部

    def _fire(
        self,
        kind: str,
        level: str,
        message: str,
        provider: str | None,
        detail: dict[str, Any] | None = None,
        *,
        once: str | None = None,
        cooldown_s: float | None = None,
    ) -> Event | None:
        ev = Event(kind, level, message, provider, detail or {}, time.time())
        # `emit` 的返回值是「本次真的投递了吗」—— 被去重挡掉就返回 None，
        # 否则调用方会把「静音了一次」当成「发了一条」。
        return ev if self.bus.emit(ev, once=once, cooldown_s=cooldown_s) else None


def run_loop(control: ControlPlane, stop: threading.Event, tick_s: float | None = None) -> None:
    """控制循环。跑在**单独线程**里（见 app.py），Tick 里的 sqlite 读是安全的
    （Ledger 自带锁 + check_same_thread=False），但它仍然不该和请求线程抢
    GIL/磁盘，所以一整轮的错误在这里被吞掉并记一笔 —— 巡检失败⛔ 不能把
    服务带下去。
    """
    interval = tick_s or control.control.tick_s
    while not stop.is_set():
        try:
            control.tick()
        except Exception as exc:  # noqa: BLE001
            control.bus.errors.append(f"tick 失败: {type(exc).__name__}: {exc}")
            del control.bus.errors[:-20]
        stop.wait(interval)


# 供 /admin/lifecycle 与 CLI 复用的状态词顺序（看板按这个顺序分组，稳定输出）
STATUS_ORDER: tuple[str, ...] = (ACTIVE, DRAINING, "expiring_soon", EXHAUSTED, "cooldown", EXPIRED)


def order_states(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    idx = {s: i for i, s in enumerate(STATUS_ORDER)}
    return sorted(rows, key=lambda r: (idx.get(r.get("status", ""), 99), r.get("provider", "")))
