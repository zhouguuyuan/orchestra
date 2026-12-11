"""多窗口额度管理。

三条硬规则：
  1. 一次请求要被放行，必须**每个窗口**都够（最紧约束决定健康度）。
  2. 放行前先 reserve，拿到上游 usage 后 settle —— 并发下不超卖。
  3. 读到的每个数都带 source/confidence；官方读数覆盖本地估计，但**不静默覆盖**。
  4. 账本按**额度主体**记（`ProviderSpec.ledger_key`），⛔ 不按 provider id ——
     同一个账号的多条协议腿（openai 腿 / anthropic 腿）共用**一份**上游额度，
     分成两本账只会双双低估（见 pool.py 模块 docstring）。
     ⚠️ 规则 3 的读写键也一并对齐，否则「官方精值」与「错误反推的封禁」会
     各挂在一条腿上，另一条腿看不见。
"""
from __future__ import annotations

import time

from ..types import (
    ProviderSpec,
    QuotaSnapshot,
    Usage,
    WindowSpec,
)
from .collectors import HeaderReading, parse_rate_limit_headers
from .ledger import Ledger
from .windows import window_bounds

LEDGER_SOURCE = "local_ledger"
OFFICIAL_SOURCE = "official_api"
ERROR_SOURCE = "error_inference"
# 声明了 `usage:` 的渠道，官方读数缺失/过期时的来源词。
# ⛔ 此时**不退回本地账本**：实测本地「美元 ÷ 自填 limit」在两周窗上方向相反
# （官方 weekly 29%/monthly 86% vs 本地 98.6%/49.3%），拿它当闸门正是本次事故的成因。
# 该渠道按「无读数 ⇒ 不约束」处理，真耗尽由上游 429/402 兜住（见 can_reserve）。
UNKNOWN_SOURCE = "official_unavailable"


def _unmetered_note(spec: ProviderSpec) -> str | None:
    """没有额度窗口时，看板必须自报「为什么没有数」。有窗口 ⇒ None。

    plan 与 payg 的理由不同，⛔ 不能共用一句话：plan 无窗口是**我们量不到**它的订阅额度
    （Plus 按消息数计、报不出每 token 价），payg 无窗口是**它本来就没有额度窗**。
    """
    if spec.windows:
        return None
    if spec.is_plan:
        return (
            "未计量：该渠道不报额度读数 ⇒ 网关不保护它的额度"
            "（headroom=1.0 是「没有读数」，⛔ 不是「额度充足」）"
        )
    if spec.is_free:
        return "免费渠道：无额度窗口"
    return "按量付费：无额度窗口，只有 control.payg 的钱闸"


class QuotaManager:
    def __init__(
        self,
        ledger: Ledger,
        *,
        admit_max_percent: float = 95.0,
        stale_after_s: float = 1800.0,
    ) -> None:
        self.ledger = ledger
        # 官方读数在场时，新会话准入的上限（percent）。见 can_reserve。
        self.admit_max_percent = admit_max_percent
        self.stale_after_s = stale_after_s
        self._specs: dict[str, ProviderSpec] = {}
        # 账本键 -> 第一个认领它的 spec（只用来守口径，见 _claim_ledger）
        self._ledger_specs: dict[str, ProviderSpec] = {}
        # (账本键, window) -> 官方精值覆盖
        self._official: dict[tuple[str, str], dict] = {}
        # Explicit CPA inventory/observation failures are not fake quota percentages.
        self._official_unavailable: dict[str, str] = {}
        # (账本键, window) -> (until_ts, source)
        # ⚠️ 是**账本键**不是 provider id：上游按账号封，不按协议入口封 ——
        # 记在腿上会给另一条腿留一条通向已耗尽额度的路。
        self._blocked: dict[tuple[str, str], tuple[float, str]] = {}
        # provider -> 最近一次从响应头读到的 rate limit（与 plan 额度分开存）
        # ⚠️ 这一份**按腿**（响应头是这条腿自己的 HTTP 响应给的），⛔ 不合并。
        self.rate_limits: dict[str, list[HeaderReading]] = {}

    # ------------------------------------------------------------------ 注册

    def register(self, spec: ProviderSpec) -> None:
        self._specs[spec.id] = spec
        self._claim_ledger(spec)
        for w in spec.windows:
            self._official.setdefault((spec.ledger_key, w.name), {})

    def _claim_ledger(self, spec: ProviderSpec) -> None:
        """认领账本键，并守住「一个账本键 = 一份额度、一套口径」。

        多条协议腿共用一本账，只在**同一份额度、同一套单位**下成立：
          · `meter` 不同 ⇒ 两条腿记进去的数不同量纲，相加无意义；
          · `windows` 不同 ⇒ 从窗口少的那条腿看过去，headroom 只按那几个窗口
            算，账号显得比实际更健康。
        两个都是**静默**错（不报错，只是数字偏大/偏小），所以在注册期拒掉。
        """
        key = spec.ledger_key
        prev = self._ledger_specs.get(key)
        if prev is None:
            self._ledger_specs[key] = spec
            return
        if prev.id == spec.id:
            return  # 同一个 provider 被重复注册（如热重载）—— 与自己比，恒过
        if prev.meter != spec.meter or prev.windows != spec.windows:
            raise ValueError(
                f"账本键 {key!r} 被 {prev.id!r} 与 {spec.id!r} 共用，但口径不同："
                f"meter {prev.meter} vs {spec.meter}；"
                f"windows {[w.name for w in prev.windows]} vs "
                f"{[w.name for w in spec.windows]}"
            )

    def spec(self, provider_id: str) -> ProviderSpec:
        return self._specs[provider_id]

    # ------------------------------------------------------------------ 读

    def snapshots(self, spec: ProviderSpec, now: float | None = None) -> list[QuotaSnapshot]:
        now = time.time() if now is None else now
        out: list[QuotaSnapshot] = []
        for w in spec.windows:
            out.append(self._snapshot(spec, w, now))
        return out

    def _snapshot(self, spec: ProviderSpec, w: WindowSpec, now: float) -> QuotaSnapshot:
        if spec.usage is not None:
            # 声明了官方端点的渠道：这个窗口的读数**只由官方 percent 决定**，
            # 本地账本不再参与（理由见 UNKNOWN_SOURCE 与 official.py 模块说明）。
            return self._official_snapshot(spec, w, now)

        start, reset = window_bounds(w, now)
        # 读写**一律**用账本键（同一个账号的多条协议腿共用一份额度，见模块 docstring 第 4 条）
        key = spec.ledger_key
        used = self.ledger.usage(key, start, max(reset, now), now)
        source, confidence = LEDGER_SOURCE, 0.6

        # 官方精值覆盖（Anthropic/OpenAI 的 usage API 或供应商自报）
        off = self._official.get((key, w.name)) or {}
        if off and off.get("reset_at", 0) > now:
            used = float(off["used"])
            reset = float(off["reset_at"])
            source, confidence = off.get("source", OFFICIAL_SOURCE), float(
                off.get("confidence", 0.95)
            )

        # 错误反推的封禁
        blocked = self._blocked.get((key, w.name))
        if blocked and blocked[0] > now:
            used = max(used, w.limit)
            reset = max(reset, blocked[0])
            source, confidence = blocked[1], 0.7

        # 滚动窗：没有未来锚点，归零点只能由窗内最早那笔推出。
        # 窗内一笔都没有 ⇒ 这个窗口**没有归零点**，记 None 而不是 now ——
        # 记 now 会让看板印出 reset_in=0.0s，读起来像「马上要重置」。
        reset_at: float | None = reset
        if w.mode == "rolling" and source == LEDGER_SOURCE:
            oldest = self.ledger.oldest_charge_ts(key, start, max(reset, now), now)
            reset_at = (oldest + w.seconds) if oldest is not None else None

        return QuotaSnapshot(
            # ⚠️ 这里是**哪条腿**的读数（显示用），而 used/remaining 是那条腿所属
            # **账号**的。同一个账号的两条腿会印出同一个用量 —— 那不是 bug。
            provider=spec.id,
            window=w.name,
            limit=w.limit,
            used=used,
            reset_at=reset_at,
            source=source,
            confidence=confidence,
        )

    def _official_snapshot(
        self, spec: ProviderSpec, w: WindowSpec, now: float
    ) -> QuotaSnapshot:
        """官方读数在场的窗口。三种情形：

        · 读数在场（无论新旧）→ `used = percent/100 × limit`、`source=official_api`；
          过期只在快照上标 `stale=True`，**不改变数值也不改变准入** —— 一份 30 分钟前
          的官方 percent 仍是官方口径，比本地那本账更可信（刷新周期 5 分钟，
          只有端点持续失败才会 stale）。
        · 读数缺席 → `source=official_unavailable`、`used=0`（⇒ headroom=1.0 ⇒ 不约束）。
          ⛔ 这里**故意不退回本地账本**：本地口径正是本次把 go2/go3 的「月窗还剩 86%」
          判成 draining、把流量推去付费兜底的那一份。真耗尽由上游 429/402 兜住。
        """
        off = self._official.get((spec.ledger_key, w.name))
        # register 的空占位没有任何观测，不能冒充官方已用 0%。
        if not off:
            return QuotaSnapshot(
                provider=spec.id, window=w.name, limit=w.limit, used=0.0,
                reset_at=None, source=UNKNOWN_SOURCE, confidence=0.0, stale=True,
            )

        fetched_at = float(off.get("fetched_at") or 0.0)
        limit_s = (
            spec.usage.stale_after_s
            if spec.usage and spec.usage.stale_after_s is not None
            else self.stale_after_s
        )
        pct = max(0.0, min(100.0, float(off.get("percent") or 0.0)))
        reset_at = off.get("reset_at")
        if reset_at is not None and float(reset_at) <= now:
            # 已经过去的归零点不是归零点（与滚动窗那条同一条纪律：宁可记 None，
            # 也不要印一个 0s/负数出来让人读成「马上重置」）。
            reset_at = None
        return QuotaSnapshot(
            provider=spec.id,
            window=w.name,
            limit=w.limit,
            used=pct / 100.0 * w.limit,
            reset_at=reset_at,
            source=OFFICIAL_SOURCE,
            confidence=0.95,
            official_percent=pct,
            fetched_at=fetched_at or None,
            stale=(now - fetched_at) > limit_s if fetched_at else True,
        )

    def headroom(self, spec: ProviderSpec, now: float | None = None) -> float:
        """最紧窗口的剩余比例 —— 5h 还剩 80% 但周额度只剩 10% 时，答案是 10%。"""
        snaps = self.snapshots(spec, now)
        if not snaps:
            return 1.0
        return min(s.headroom for s in snaps)

    @staticmethod
    def _units(spec: ProviderSpec, estimate_tokens: float) -> float:
        """预估 token ⇒ 额度单位。

        **只此一处**换算。冻结、准入、无 usage 时的回退结算三条路径都必须
        和 window.limit 同单位，分成两处写就会有一处漏掉 —— 实测漏掉的代价是
        整个渠道静默不可用（见 MeterSpec.quote）。
        """
        return spec.meter.quote(estimate_tokens)

    def can_reserve(
        self, spec: ProviderSpec, amount: float, now: float | None = None
    ) -> tuple[bool, str]:
        unavailable = self._official_unavailable.get(spec.ledger_key)
        if unavailable is not None:
            return False, unavailable
        if not spec.windows:
            return True, "no-window-configured"
        now = time.time() if now is None else now
        need = self._units(spec, amount)
        for w in spec.windows:
            snap = self._snapshot(spec, w, now)
            if spec.usage is not None:
                # 官方口径的渠道：判据是**上游自己的 percent**，⛔ 不比 `need` ——
                # `need` 是按本仓 meter 折算的美元估计，拿它和官方分母比大小，
                # 等于把「单价取错一档」这类误差重新塞回闸门里（本次事故的成因之一）。
                if snap.source == UNKNOWN_SOURCE:
                    continue          # 没有读数 ⇒ 不约束（见 _official_snapshot）
                if snap.official_percent is not None and (
                    snap.official_percent >= self.admit_max_percent
                ):
                    return False, (
                        f"window {w.name} 官方已用 {snap.official_percent:.0f}% "
                        f"≥ 准入上限 {self.admit_max_percent:.0f}%"
                        f" (source={snap.source}"
                        + ("，stale" if snap.stale else "")
                        + ")"
                    )
                continue
            if snap.remaining < need:
                return False, (
                    f"window {w.name} 不足：remaining={snap.remaining:.4f} "
                    f"< need={need:.4f}（预估 {amount:.0f} token）"
                    f" (source={snap.source})"
                )
        return True, "ok"

    # ------------------------------------------------------------------ 写

    def reserve(self, spec: ProviderSpec, amount: float, ttl_s: float | None = None) -> str:
        self.ledger.purge_expired()
        # 记在**账本键**上：settle 会从冻结行里把它读回来（见 Ledger.settle），
        # 所以这里换了键，结算侧不用跟着改。
        return self.ledger.reserve(spec.ledger_key, self._units(spec, amount), ttl_s=ttl_s)

    def settle(
        self, rid: str, spec: ProviderSpec, usage: Usage | None, fallback_amount: float
    ) -> float:
        """按实际 usage 结算；拿不到 usage 就用冻结时的估计值。

        回退值也要过 `_units`：它和 amount() 一样落在额度单位上，
        直接用原始 token 数会让「拿不到 usage」那一笔按 1e6 倍的量级入账。
        """
        fallback = self._units(spec, fallback_amount)
        if usage is None or usage.total_tokens() == 0:
            amount = fallback
        else:
            amount = spec.meter.amount(usage)
        self.ledger.settle(rid, amount)
        return amount

    def release(self, rid: str) -> None:
        self.ledger.release(rid)

    # ------------------------------------------------------------------ 外部读数注入

    def clear_official(self, ledger_key: str) -> None:
        """Replace a whole successful pool snapshot without retaining omitted windows."""
        for key in list(self._official):
            if key[0] == ledger_key:
                del self._official[key]
        self._official_unavailable.pop(ledger_key, None)

    def official_unavailable_reason(self, ledger_key: str) -> str | None:
        """Expose inventory/data unavailability to routing and pool diagnostics."""
        return self._official_unavailable.get(ledger_key)

    def set_official_unavailable(self, ledger_key: str, reason: str) -> None:
        """Block admission on explicit missing inventory/data, without claiming exhaustion."""
        self._official_unavailable[ledger_key] = reason

    def note_official(
        self,
        ledger_key: str,
        window: str,
        limit: float,
        used: float,
        reset_at: float | None,
        source: str = OFFICIAL_SOURCE,
        confidence: float = 0.95,
        percent: float | None = None,
        fetched_at: float | None = None,
    ) -> None:
        """注入官方精值。⛔ 第一个参数是**账本键**（`spec.ledger_key`），不是 provider id ——
        上游的额度按账号给，从哪条腿问到的都是同一份额度。

        `percent` 是**上游原样给的百分比**（Optional Go 的 `/v1/usage` 只给这个）。
        声明了 `usage:` 的渠道走 `_official_snapshot`，它只认 `percent`；
        `limit/used` 那两个参数是给未声明 `usage:` 的旧式注入（测试夹具）用的。
        """
        self._official[(ledger_key, window)] = {
            "limit": limit,
            "used": used,
            "reset_at": reset_at,
            "source": source,
            "confidence": confidence,
            "percent": percent,
            "fetched_at": time.time() if fetched_at is None else fetched_at,
        }

    def note_exhausted(
        self, ledger_key: str, window: str, until_ts: float,
        source: str = ERROR_SOURCE,
    ) -> None:
        """把「这个窗口已耗尽」记到**账号**上（不是记到这条腿上）。"""
        cur = self._blocked.get((ledger_key, window))
        if cur is None or until_ts > cur[0]:
            self._blocked[(ledger_key, window)] = (until_ts, source)

    def clear_block(self, ledger_key: str, window: str) -> None:
        self._blocked.pop((ledger_key, window), None)

    def apply_headers(self, spec: ProviderSpec, headers: dict[str, str]) -> list[HeaderReading]:
        """记录**限流**读数。

        ⚠️ 这些是 rate limit（每分钟/每分钟 token），**不是** plan 的 5h/周/月额度；
        两者不可互相冒充，所以单独存在 rate_limits 里，不写进 plan 窗口。
        """
        reads = parse_rate_limit_headers(headers)
        if reads:
            self.rate_limits[spec.id] = reads
        return reads

    def dashboard(self, now: float | None = None) -> dict:
        """机器现算的额度看板 —— 这是「额度初步检测」的读数出口。

        ⛔ 这几个金额字段**不在这里取整**。窗口的单位由渠道的 meter 决定，
        配了真实单价时就是美元，而一次真实调用的花费是 1e-5~1e-3 量级：
        在 `round(x, 3)` 下它们全部印成 `0.0`，剩余额度永远显示 100%，
        直到某一步突然掉下去 —— 一个「一直满、然后突然不满」的看板
        等于没有看板。取整属于**给人看的那一层**（CLI 打印），不属于机器读数。
        """
        now = time.time() if now is None else now
        out: dict[str, dict] = {}
        for pid, spec in sorted(self._specs.items()):
            snaps = self.snapshots(spec, now)
            out[pid] = {
                "billing": spec.billing,
                "cache_domain": spec.cache_domain,
                "headroom": self.headroom(spec, now),
                # ⚠️ `metered=False` 是**必须印出来**的：没有额度窗口的渠道
                # （典型是 CPA/Plus —— 上游按消息数计、不报每 token 价，本仓建不出
                # 窗口）headroom 恒为 1.0，与「额度充足」**逐字相同**。
                # 不标出来，读的人会把「没有读数」当成「还有额度」。
                "metered": bool(spec.windows),
                "note": _unmetered_note(spec),
                "windows": [
                    {
                        "window": s.window,
                        "limit": s.limit,
                        "used": s.used,
                        "remaining": s.remaining,
                        "headroom": s.headroom,
                        # None = 此刻没有归零点（空滚动窗），⛔ 不是 0
                        "reset_in_s": (
                            None if s.reset_at is None
                            else round(max(0.0, s.reset_at - now), 1)
                        ),
                        "source": s.source,
                        "confidence": s.confidence,
                        # 官方原样的百分比（⛔ 不是 used/limit 回推的那个数）。
                        # None 且 source=official_unavailable ⇒ 此刻没有官方读数。
                        "official_percent": s.official_percent,
                        "fetched_at": s.fetched_at,
                        "fetched_age_s": (
                            None if s.fetched_at is None else round(now - s.fetched_at, 1)
                        ),
                        "stale": s.stale,
                    }
                    for s in snaps
                ],
                "rate_limits": [
                    {
                        "bucket": r.bucket,
                        "limit": r.limit,
                        "remaining": r.remaining,
                        "reset_after_s": r.reset_after_s,
                    }
                    for r in self.rate_limits.get(pid, [])
                ],
            }
        return out
