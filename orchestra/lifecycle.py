"""Plan 生命周期（控制面）。

请求热路径上只问两个问题，别的都不问：

    can_accept_new_session(spec)         —— 能不能接**新**会话
    can_continue_existing_session(spec)  —— 已经在它上面的会话能不能继续

这两个谓词**不是**同一个判据，这是本模块存在的理由。一个 Plan 快用完时，
正确的做法是「不再往上面放新会话，但已经跑起来的会话别搬」—— 搬一次，
那份几十 k 的 prefix 就得在另一个账号上全额 cache miss，而缓存正是
「尽量长期用同一个 API」这条需求要保的东西。

滞回（hysteresis）
------------------
进入与退出用**不同**的阈值：低于 `drain_headroom` 进 DRAINING，回到
`recover_headroom` 以上才回 ACTIVE。用同一个阈值会抖：额度在阈值附近来回时，
provider 一会儿接新会话一会儿不接，而每次「接」都可能是一次马上要搬家的分配。

到期
----
EXPIRED 只挡住**还没开始**的请求（新会话与老会话的新请求都挡），
⛔ 不去掐已经在跑的请求 —— 上游已经收下的那一个自然跑完即可。
这一点是**结构性**的：本模块不持有任何在途请求的句柄，也没有取消接口，
所以「到点切断连接」在代码上没有作恶的地方（`engine._invoke*` 也不会重读状态）。

判据顺序
--------
`EXPIRED > COOLDOWN > EXHAUSTED > DRAINING > EXPIRING_SOON > ACTIVE`。
前三个都让**两个**谓词同时为 False，后两个只挡新会话。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable

from .types import ControlConfig, ProviderSpec, QuotaSnapshot

if TYPE_CHECKING:  # 只为类型标注；运行时不 import，避免 config↔router 的环
    from .quota.manager import QuotaManager
    from .router.breaker import Breaker

ACTIVE = "active"
DRAINING = "draining"
EXPIRING_SOON = "expiring_soon"
# ⛔ 运行时不 import manager（见上面的 TYPE_CHECKING 注释：config↔router 有环），
# 所以这个源词在这里**逐字重复**一次。两处必须一致 —— 有测试盯着
# （test_official.py 的 forecast 那条）。
_UNKNOWN_SOURCE = "official_unavailable"
EXPIRED = "expired"
EXHAUSTED = "exhausted"
COOLDOWN = "cooldown"
UNAVAILABLE = "unavailable"

# 允许接新会话的状态 —— 只有一个。
ACCEPTING = frozenset({ACTIVE})
# 允许已在它上面的会话继续的状态。DRAINING / EXPIRING_SOON 在这里：
# 「不再加人」与「把在跑的人赶走」是两件事。
CONTINUABLE = frozenset({ACTIVE, DRAINING, EXPIRING_SOON})

# 坏状态（用于「恢复了」这类转移判定）
BAD = frozenset({DRAINING, EXPIRING_SOON, EXPIRED, EXHAUSTED, COOLDOWN, UNAVAILABLE})

# breaker 的状态字面量。**不**从 router.breaker import：`router/__init__`
# 会拉进 router.router → config → 这里，形成环。改这里的字面量前先看
# `router/breaker.py` 的 CLOSED/HALF_OPEN/OPEN。
_BREAKER_OPEN = "open"


@dataclass(frozen=True)
class PlanState:
    """某个 provider 在某一刻的生命周期读数。"""

    provider: str
    billing: str
    status: str
    headroom: float
    reason: str
    expires_at: float | None = None
    expires_in_s: float | None = None

    @property
    def accepts_new_session(self) -> bool:
        return self.status in ACCEPTING

    @property
    def continuable(self) -> bool:
        return self.status in CONTINUABLE


@dataclass(frozen=True)
class PoolCapacity:
    """Plan 池的容量读数。`usable_plans` 用的是**唯一能接新会话**的口径。"""

    total_plans: int
    by_status: dict[str, int]
    usable_plans: int
    continuable_plans: int
    payg_usable: int

    @property
    def unusable_plans(self) -> int:
        return self.total_plans - self.usable_plans


@dataclass(frozen=True)
class Forecast:
    """某个 provider 按**实测消耗速度**还能撑多久。

    ⛔ 不跨 provider 相加：额度单位由各自的 meter 决定（Go 是美元等价值、
    Claude 侧可能是 credit），把两份不同单位的 remaining 加起来是一个
    看起来像读数、实际没有定义的数字。池级数字只在单位一致时给（见 pool_eta）。
    """

    provider: str
    remaining: float
    burn_per_s: float
    eta_s: float | None
    lookback_s: float
    note: str = ""


def day_start(now: float) -> float:
    """本地日界（当日 00:00）。PAYG 的「当日消费」按本地日算。"""
    lt = time.localtime(now)
    return time.mktime(
        (lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst)
    )


class Lifecycle:
    """把 quota / breaker 的读数折成一个状态词 + 两个谓词。

    有状态，但只有一样：上一步的状态词（滞回要用）。它**不**缓存额度读数——
    额度是会动的，缓存一个读数等于把过期的数当成现在的数。
    """

    def __init__(
        self,
        quota: "QuotaManager",
        breaker: "Breaker",
        control: ControlConfig | None = None,
    ) -> None:
        self.quota = quota
        self.breaker = breaker
        self.control = control or ControlConfig()
        self._last: dict[str, str] = {}

    # ------------------------------------------------------------------ 读

    def state(self, spec: ProviderSpec, now: float | None = None) -> PlanState:
        now = time.time() if now is None else now
        headroom = self.quota.headroom(spec, now)
        expires_at = spec.expires_at
        expires_in = None if expires_at is None else expires_at - now
        prev = self._last.get(spec.id)

        if expires_at is not None and now >= expires_at:
            status, reason = EXPIRED, "订阅已到期"
        elif self.quota.official_unavailable_reason(spec.ledger_key) is not None:
            status = UNAVAILABLE
            reason = self.quota.official_unavailable_reason(spec.ledger_key) or "官方读数不可用"
            # No usable pool capacity. Raw quota snapshots remain explicitly unknown.
            headroom = 0.0
        elif self._breaker_open(spec, now):
            status, reason = COOLDOWN, "熔断中（临时故障冷却）"
        elif spec.windows and headroom <= 0.0:
            status, reason = EXHAUSTED, "额度已耗尽" + self._reset_hint(spec, now)
        elif self._is_draining(headroom, prev):
            status, reason = DRAINING, (
                f"额度吃紧 headroom={headroom:.4f} "
                f"< drain={self.control.drain_headroom:.4f}"
                + ("（滞回：未回到 recover 之上）" if headroom >= self.control.drain_headroom else "")
            )
        elif expires_in is not None and expires_in <= self.control.expiring_soon_s:
            status, reason = EXPIRING_SOON, f"{expires_in / 3600.0:.2f}h 后到期"
        else:
            status, reason = ACTIVE, "ok"

        self._last[spec.id] = status
        return PlanState(
            provider=spec.id,
            billing=spec.billing,
            status=status,
            headroom=headroom,
            reason=reason,
            expires_at=expires_at,
            expires_in_s=expires_in,
        )

    def _reset_hint(self, spec: ProviderSpec, now: float) -> str:
        """耗尽原因后面那句「归零时刻」。

        ⛔ 不能只说「额度已耗尽」：用户切到这条腿时唯一想知道的就是**还要等多久**，
        而窗口里已经有 `reset_at`（官方读数给的锚点）。没有锚点时一个字都不加。
        ⚠️ 写成「读到的归零时刻」而不是「届时恢复」：这个锚点是**上游的说法**，
        实测会被推翻（2026-10-28 19:18 上游称 2 小时后恢复，19:27 就已经 `isRateLimited=false`）。
        真正决定它何时回来的是 `official_refresh_s` 那一轮重读，不是这句话。
        """
        resets = [s.reset_at for s in self.quota.snapshots(spec, now) if s.reset_at]
        if not resets:
            return ""
        return f"（读到的归零时刻 {time.strftime('%m-%d %H:%M', time.localtime(min(resets)))}）"

    def _is_draining(self, headroom: float, prev: str | None) -> bool:
        if headroom < self.control.drain_headroom:
            return True
        # 滞回：已经在 DRAINING 的，要回到 recover 之上才放行
        return prev == DRAINING and headroom < self.control.recover_headroom

    def _breaker_open(self, spec: ProviderSpec, now: float) -> bool:
        # ⛔ 这里只能读 state()，**不能**调 allow()：allow() 在半开时会
        # 占掉那一个探针名额（half_open_inflight=True），而本函数是看板/控制面
        # 的读路径，会把真正该放行的那一次请求饿死。
        return self.breaker.state(spec.id, now) == _BREAKER_OPEN

    # ------------------------------------------------------------------ 两个谓词

    def can_accept_new_session(
        self, spec: ProviderSpec, now: float | None = None
    ) -> tuple[bool, str]:
        now = time.time() if now is None else now
        st = self.state(spec, now)
        if not spec.is_plan:
            if spec.is_free:
                return True, "ok"
            # PAYG 没有额度窗口，它只有钱闸；默认那档永不拒绝（见 PaygLimits）
            blocked, why = self.control.payg.blocks(self.payg_spend_today(spec, now))
            return (False, why) if blocked else (True, "ok")
        if not st.accepts_new_session:
            return False, f"status={st.status}（{st.reason}）"
        return True, "ok"

    def can_continue_existing_session(
        self, spec: ProviderSpec, now: float | None = None
    ) -> tuple[bool, str]:
        now = time.time() if now is None else now
        st = self.state(spec, now)
        if st.status in CONTINUABLE:
            if not spec.is_plan and not spec.is_free:
                # 续接也是一个新请求，不能凭粘滞绕过显式钱闸；不取消在途请求。
                blocked, why = self.control.payg.blocks(self.payg_spend_today(spec, now))
                if blocked:
                    return False, why
            return True, "ok"
        return False, f"status={st.status}（{st.reason}）；已有会话也要搬走"

    # ------------------------------------------------------------------ 批量

    def plan_specs(self, specs: Iterable[ProviderSpec]) -> list[ProviderSpec]:
        return [s for s in specs if s.is_plan]

    def pool(self, specs: Iterable[ProviderSpec], now: float | None = None) -> PoolCapacity:
        now = time.time() if now is None else now
        by_status: dict[str, int] = {}
        plans = usable = continuable = payg_usable = 0
        for spec in specs:
            st = self.state(spec, now)
            if not spec.is_plan:
                if st.status in ACCEPTING:
                    payg_usable += 1
                continue
            plans += 1
            by_status[st.status] = by_status.get(st.status, 0) + 1
            if st.accepts_new_session:
                usable += 1
            if st.continuable:
                continuable += 1
        return PoolCapacity(
            total_plans=plans,
            by_status=by_status,
            usable_plans=usable,
            continuable_plans=continuable,
            payg_usable=payg_usable,
        )

    def snapshot(
        self, specs: Iterable[ProviderSpec], now: float | None = None
    ) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        out = []
        for spec in specs:
            st = self.state(spec, now)
            out.append(
                {
                    "provider": st.provider,
                    "billing": st.billing,
                    "status": st.status,
                    "headroom": st.headroom,
                    "reason": st.reason,
                    # ⚠️ 无额度窗口的渠道（CPA/Plus 那一类）headroom 恒为 1.0，
                    # 与「额度充足」的读数字面相同 ⇒ 必须另给一个字段把它标出来。
                    "metered": bool(spec.windows),
                    "expires_in_s": st.expires_in_s,
                    "accepts_new_session": st.accepts_new_session,
                    "continuable": st.continuable,
                }
            )
        return out

    # ------------------------------------------------------------------ 预测

    def payg_spend_today(self, spec: ProviderSpec, now: float | None = None) -> float:
        now = time.time() if now is None else now
        # 账本键（不是 provider id）：同一个账号的多条协议腿花的是**同一笔钱**
        return self.quota.ledger.usage(spec.ledger_key, day_start(now), now, now)

    def forecast(
        self,
        spec: ProviderSpec,
        now: float | None = None,
        lookback_s: float = 86400.0,
    ) -> Forecast:
        """ETA = 最紧窗口的剩余 ÷ 实测消耗速度。

        速度取自**账本**（本地记账，零网络延迟），不是问上游 ——
        分享里那张表说得对：多数渠道不提供稳定的 usage endpoint，
        逆向网页会把一个字典查询变成脆弱系统。
        """
        now = time.time() if now is None else now
        snaps: list[QuotaSnapshot] = self.quota.snapshots(spec, now)
        if not snaps:
            return Forecast(spec.id, 0.0, 0.0, None, lookback_s, "无额度窗口")
        # 声明了官方额度端点的渠道，在**没有官方读数**时 remaining 是「不约束」
        # （= limit），拿它除 burn 会印出一个看着挺具体、其实没有依据的 ETA。
        # 运行期这条几乎碰不到（后台任务每 5 分钟拉一次），但离线 `status`
        # 与端点持续失败时会命中。
        unknown = [s.window for s in snaps if s.source == _UNKNOWN_SOURCE]
        if unknown:
            return Forecast(
                spec.id, 0.0, 0.0, None, lookback_s,
                f"官方读数缺失（{'/'.join(unknown)}）⇒ 外推无定义",
            )
        remaining = min(s.remaining for s in snaps)
        burned = self.quota.ledger.usage(spec.ledger_key, now - lookback_s, now, now)
        burn_per_s = burned / lookback_s if lookback_s > 0 else 0.0
        if burn_per_s <= 0.0:
            return Forecast(
                spec.id, remaining, 0.0, None, lookback_s,
                f"最近 {lookback_s / 3600.0:.0f}h 无消耗 ⇒ 外推无定义",
            )
        return Forecast(spec.id, remaining, burn_per_s, remaining / burn_per_s, lookback_s)
