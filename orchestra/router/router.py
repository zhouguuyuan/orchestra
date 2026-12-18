"""路由：Sticky → Plan 池 → PAYG 兜底。

刻意**不做** request-level 轮询。决策顺序固定，且每一步都必须能说出理由，
否则故障时无法回答「为什么这次切了」。

Plan 池里挑人分成**热路径**与**冷路径**（见 policy.py 与 _pick_plan）：
当前 active upstream 还能接新会话 ⇒ 读一个内存指针就结束，不查任何账本；
只有它真的不能用了，才去算各家的额度块账。复杂度全压在一天发生几次的
那条路上，正常请求只付一次比较。
"""
from __future__ import annotations

import logging
import time
from math import ceil
from typing import NamedTuple

from ..config import GatewayConfig
from ..core.candidates import outbound_for, reason_for
from ..lifecycle import Lifecycle
from ..policy import ActivationPolicy, Allocation
from ..quota.collectors import CAPACITY_SHED, QUOTA_EXHAUSTED, RATE_LIMIT, RETRYABLE, SERVER_ERROR
from ..quota.manager import UNKNOWN_SOURCE, QuotaManager
from ..types import Decision, GatewayRequest, ModelSpec, ProviderSpec
from .affinity import AffinityStore, Binding, scope_key
from .breaker import CLOSED, OPEN, Breaker

# score 权重（对应「初始不要写得太复杂」）
W_AFFINITY = 100.0
W_UNDERUSE = 30.0
W_HEALTH = 20.0
W_ERROR = 20.0
W_LATENCY = 5.0

# 无窗口的腿撞上「额度耗尽」、而**上游没给 Retry-After** 时的短兜底。
#
# 正常路径用的是上游的读数（codex 的 429 稳定自带 Retry-After = 距窗口重置的秒数，
# 实测 1009 / 1288 / 2677 / 3189 都在变），这里只接住"没读数"的少数情况。
#
# ⛔ 别把它写成一个整窗（5h）：额度窗的机制是「**重置之后要有一次调用**，才会开启
#    下一段 5h 计时」（用户口径，实测口径一致）⇒ 封得越久，那段计时开始得越晚，
#    恢复本身就来得越晚 —— 等于网关自己把用户的可用量往后推。兜底宁短勿长。
QUOTA_BLIND_COOLDOWN_S = 600.0

# 带**实时额度读数**的渠道（`usage.live_readout: true`）的熔断封顶。
#
# 那种渠道的真闸门是下一轮读数（`official_refresh_s`，默认 300s），熔断器只负责
# 「别贴脸重试」。实测（2026-10-28，Antigravity）：上游的按模型限流窗口是
# `actualResetMs: 300000`（5 分钟），而熔断器默认会 30→60→120→…→900s 地爬 ⇒
# 一条余量 100% 的腿被自己停了 15 分钟，表现就是「明明有额度，却显示不可用」。
LIVE_READOUT_COOLDOWN_S = 120.0

# 上游**削峰**（读数为「还有余量」却报额度耗尽）的让路时长。
# 实测（2026-10-28 20:21）：一次并发突发让两条 Gemini 腿同时 429；按 60~120s 封
# 会让整个 `gemini-cc` 别名连续 503 —— 而几秒后真实推理就恢复了。
CAPACITY_SHED_COOLDOWN_S = 1.0
# Claude Code's retry UI rounds sub-second delays to 0s; a visible five-second server hint
# prevents its 10-attempt client loop from hammering both Google model legs during a shed.
CAPACITY_SHED_RETRY_AFTER_S = 5.0

log = logging.getLogger("orchestra.router")

# 只有这两个角色池消费 alias 的**有序**成员列表；其它 alias 仍按 tier →
# priority/score 选择。池的顺序是用户在候选里显式维护的偏好，不是 tier 的替代品：
# 每一条仍要走完整的 _admissible / _pick_plan / breaker / 额度 / 钱闸。
ROLE_POOL_ALIASES = frozenset({"agentos-superior", "agentos-subordinate"})


class NoProviderAvailable(RuntimeError):
    def __init__(self, reasons: list[str]) -> None:
        self.reasons = list(dict.fromkeys(reasons))
        super().__init__("没有可用的 provider：" + "; ".join(self.reasons))


class _Pick(NamedTuple):
    """`_pick()` 的产物：一条**还没提交**的选择。

    它刻意把「决定用谁」（纯计算）和「把它落下去」（写 affinity、指 active 指针、
    取半开探针号）分开 —— 后者有副作用，而半开探针号可能取不到，那时整条选择要
    重跑一遍。
    """

    spec: ProviderSpec
    model: ModelSpec
    reason: str                 # 落绑**前**的原始理由（ASCII，要进 HTTP 头）
    binding: Binding | None     # 这次选路看到的绑定，`_commit` 落绑时要用
    sticky: bool                # True = 第一层命中：渠道没换，不进 `_bind`
    # 落到兜底腿时，**每条 plan 腿各自的落选理由**（逐字的，不是概括）。
    # ⛔ 它必须一路带到告警里：兜底告警原本只印「当前可用 Plan 9/9」，而那句
    #    话与「此刻真的落到现金上」并不矛盾（9/9 是**池子**的读数，不是**本次
    #    请求候选集**的读数）⇒ 读告警的人只会看到「还有一堆额度却在烧兜底」，
    #    查不出是谁挡的。见 control.note_request。
    plan_rejections: tuple[str, ...] = ()
    # 安全网放行：其余候选全部不可用时，连 last_resort 自己的熔断也跳过。
    # 这类选择不取半开探针号（`select()` 会跳过 `breaker.allow`）。
    bypass_breaker: bool = False
    recovery_checked_at: float | None = None


def clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _translates(spec: ProviderSpec, protocol: str) -> bool:
    """这条腿是否需要 codec 转换（协议不同但允许翻译）。"""
    out = outbound_for(spec, protocol)
    return bool(out and out.translates)


class Router:
    def __init__(
        self,
        cfg: GatewayConfig,
        quota: QuotaManager,
        affinity: AffinityStore,
        breaker: Breaker,
        lifecycle: Lifecycle | None = None,
    ) -> None:
        self.cfg = cfg
        self.quota = quota
        self.affinity = affinity
        self.breaker = breaker
        # 生命周期是**只读**输入：路由问它「能不能用」，绝不反过来写它。
        # 没传就按配置默认造一个 —— 这样既有调用方（含测试）不用改签字，
        # 而行为与显式传一个默认配置造的实例逐位相同。
        self.lifecycle = lifecycle or Lifecycle(quota, breaker, cfg.control)
        self.policy = ActivationPolicy(
            cfg.control.activation_quantum, cfg.control.fragment_floor
        )
        # 当前 active upstream 的 **provider id**（不是 spec 对象：配置重载会换对象，
        # 而且这个值要看板/快照里读得到）。全进程一个指针 ⇒ 所有 agent 的请求
        # 都往同一条上游上粘，这正是缓存 locality 要的东西。
        # ⚠️ 多 worker 部署时每个 worker 各有一个指针 ⇒ 只是少一点粘滞，不会错。
        # ⚠️ 指针**跨别名共享**：候选集不同的别名（gpt 池 vs go 池）会互相看不见
        # 对方的指针，代价只是多走一次冷路径。
        self._active_plan: str | None = None
        # 「这条会话换过渠道」的次数。换 = 一次**全额 cache miss**（老前缀在新账号上
        # 不复用），所以它必须是一个可数的读数 —— 否则「怎么老在换」只能靠感觉，
        # 而 `AffinityStore.rebind()` 那个「点名记录」的钩子此前**没有任何调用方**。
        self.rebinds = 0
        # 「这条腿因**真实额度耗尽**被硬封」的到期时刻（provider id → 秒级时间戳）。
        # 只由 `on_error` 在已排除容量削峰（`capacity_shed`）的 QUOTA_EXHAUSTED 上写入。
        # 用途：`select()` 的 PAYG 闸门要分清「额度封禁」与「5xx / 削峰等临时故障」——
        # 生命周期只报 `status=cooldown`，字符串上分不出两者（见 quota_rejection）。
        self._quota_bans: dict[str, float] = {}

    # ------------------------------------------------------------------ 选择

    def select(self, req: GatewayRequest, now: float | None = None) -> Decision:
        now = time.time() if now is None else now
        reasons: list[str] = []
        # 发不到半开探针号的候选：本轮不再考察它（号在别人手上，换一个试）。
        blocked: set[str] = set()

        while True:
            pick = self._pick(req, now, blocked, reasons)
            if pick is None:
                raise NoProviderAvailable(reasons or ["候选集为空"])
            # ⭐ 号只发给**真的要用的这一条**（契约见 breaker 模块 docstring）。
            #   考察路径用的是只读的 can_probe()；这里才是唯一的取号点。
            #   ⛔ 发不到号不许直接放行 —— 那等于让一个刚熔断的腿去接这一发。
            if not pick.bypass_breaker and not self.breaker.allow(pick.spec.id, now, owner=req):
                blocked.add(pick.spec.id)
                reasons.append(
                    f"{pick.spec.id}: 半开探针号已被占用（另有探测在飞）"
                )
                continue
            return self._commit(pick, req, now)

    def _pick(
        self,
        req: GatewayRequest,
        now: float,
        blocked: set[str],
        reasons: list[str],
    ) -> "_Pick | None":
        """纯选择：只回答「该用谁」，⛔ 不取号、⛔ 不落绑、⛔ 不动 active 指针。

        副作用全部留在 `select()` 的出口（取号成功之后）：发不到号时本函数会被
        重跑一次，写了一半的 affinity / rebinds 计数会跟着重放。
        """
        cands = self.cfg.candidates(req.model_alias)
        # 粘滞要用的绑定：只读一次，随后由 `_commit` 落绑。
        binding = self.affinity.get(scope_key(req.session_id, req.model_alias), now)
        # 本别名**本来有没有 plan 可走**，与 engine.handle 里那条同名判据同义。
        alias_has_plan = any(spec.is_plan for spec, _ in cands)

        # ── 第一层：粘滞。失败绑定保留换腿审计，但不再享有驻留保护。
        # 重新选择仍须走完整准入；全腿不可用时保持 reselect，下一请求从头再选。
        if binding is not None and binding.failed:
            reasons.append(f"{binding.provider_id}: 上次调用失败，重新择路（不受驻留限制）")
        if binding is not None and not binding.failed:
            for spec, model in cands:
                if (spec.id, model.name) != (binding.provider_id, binding.model) or spec.id in blocked:
                    continue
                # ⭐⭐ 兜底档**不许粘**：别名里有 plan 腿时，粘在一条 payg 腿上等于
                # 把「上游抖一下、临时兜底一次」变成「这条会话后半辈子都在烧现金」。
                # 实测（2026-10-16 本机）：某会话一旦落到 deepseek PAYG，即便 CPA /
                # Go 早已恢复（`headroom=0.83`、`accepts_new_session=true`、新会话
                # 全部落回 CPA），它仍然每次请求都留在 PAYG —— 粘滞 TTL 是 6 小时，
                # 这期间唯一解得开的手段是重启进程。
                # 代价：回 plan 那一次要重付一遍 prefix 的 cache miss。收益：从那
                # 之后每个 token 都从**现金**变回**套餐**。⛔ 别名里**只有** payg 腿
                # 时（`cc` / `deepseek-flash`）没有别处可去，粘滞照旧 —— 那本来
                # 就不算兜底。
                # 回退 = 把下面这个 if 整段删掉。
                if not spec.is_plan and alias_has_plan:
                    reasons.append(
                        f"{spec.id}: 兜底档不粘（本别名有 plan 腿 ⇒ 回 plan 池重选）"
                    )
                    continue
                sticky_reason = f"sticky:{binding.cache_domain}"
                recovery_checked_at: float | None = None
                # 降级绑定允许恢复到更靠前的成员；恢复考察复用完整的角色池选择，
                # 包括量化门槛及健康/半开排序，不能仅凭额度准入就丢弃健康绑定。
                # 原本首选上的绑定不因人工重排而搬家。
                # ⭐ 回切要重付一遍 prefix 的 cache miss。给降级绑定一段最小粘滞，
                #    以当前 provider/model 绑定 bound_at 计算驻留时间（换到另一个
                #    provider/model 重新起算，旧 degraded_since 保留链审计）。
                #    满 dwell 后按 recovery_check_interval_s 节流检查所有更靠前级。
                if binding.degraded and not self.cfg.uses_native_backend(req.model_alias):
                    # 完整原生池由会话粘滞持有后继；旧 HTTP-only 池的恢复调度不变。
                    dwell = max(0.0, self.cfg.control.recovery_min_dwell_s)
                    elapsed = max(0.0, now - binding.bound_at)
                    remaining = dwell - elapsed
                    if remaining > 0.0:
                        # reason 是 ASCII：这个值要进 HTTP 头
                        sticky_reason += f" recovery-dwell remaining={remaining:.1f}s"
                        reasons.append(
                            f"{spec.id}: recovery-dwell remaining={remaining:.1f}s"
                            " (keep sticky; no preferred-plan check yet)"
                        )
                    else:
                        interval = max(0.0, self.cfg.control.recovery_check_interval_s)
                        check_due = (
                            binding.last_recovery_check_at is None
                            or interval <= 0.0
                            or (now - binding.last_recovery_check_at) >= interval
                        )
                        if not check_due:
                            remaining_interval = interval - max(
                                0.0, now - binding.last_recovery_check_at
                            )
                            sticky_reason += f" recovery-interval remaining={remaining_interval:.1f}s"
                            reasons.append(
                                f"{spec.id}: recovery-interval remaining={remaining_interval:.1f}s"
                                " (keep sticky; throttled preferred-plan check)"
                            )
                        else:
                            recovery_checked_at = now
                            preferred = self._preferred_ordered_plan(
                                cands, (binding.provider_id, binding.model), req, now, blocked
                            )
                            if preferred is not None:
                                reasons.append(
                                    f"{spec.id}: 降级粘滞让位（池里更靠前的 "
                                    f"{preferred.id} 已可准入 ⇒ 回池重选）"
                                )
                                continue
                # 老会话用**继续**判据：DRAINING / EXPIRING_SOON 仍然放行。
                # 这里换成新会话判据 = 每次额度吃紧就把在跑的会话赶走重付一次
                # 缓存，正好是粘滞要避免的事。
                ok, why = self._admissible(spec, model, req, now, new_session=False)
                if ok:
                    return _Pick(
                        spec, model, sticky_reason, binding, True,
                        recovery_checked_at=recovery_checked_at,
                    )
                reasons.append(f"{spec.id}: sticky 失效 —— {why}")

        # ── 第二层：Plan 候选。
        # 普通 alias：按 tier 升序逐档尝试，priority / score 只在同档内生效。
        # 角色池：按 alias 的**有序成员**逐个尝试（仍走同一套 _admissible /
        # _pick_plan / breaker 准入）；顺序只决定「先试谁」，不绕过任何闸门。
        plan_rejections: list[str] = []
        if req.model_alias in ROLE_POOL_ALIASES or self.cfg.is_ordered(req.model_alias):
            picked = self._pick_role_plan(
                cands, req, now, blocked, reasons, plan_rejections
            )
            if picked is not None:
                spec, model, reason = picked
                return _Pick(spec, model, reason, binding, False)
        else:
            plan_tiers = sorted({spec.tier for spec, _ in cands if spec.is_plan})
            for tier in plan_tiers:
                plans = []
                for spec, model in cands:
                    if not spec.is_plan or spec.tier != tier or spec.id in blocked:
                        continue
                    # 池里挑人 = 分配一个**新**会话，用严格判据
                    ok, why = self._admissible(spec, model, req, now, new_session=True)
                    if ok:
                        plans.append((spec, model))
                    else:
                        rejection = f"{spec.id}: {why}"
                        reasons.append(rejection)
                        plan_rejections.append(rejection)

                # 半开的腿只接到期探针；健康腿存在时，不让半开腿抢新会话。
                if len(plans) > 1:
                    healthy = [
                        sm for sm in plans
                        if self.breaker.state(sm[0].id, now) == CLOSED
                    ]
                    if healthy and len(healthy) != len(plans):
                        probing = [
                            sm for sm in plans
                            if self.breaker.state(sm[0].id, now) != CLOSED
                            and self.breaker.probe_due(sm[0].id, now)
                        ]
                        reasons.append(
                            "半开腿不接新会话（健康腿还在）："
                            + ", ".join(
                                sm[0].id for sm in plans
                                if sm not in healthy and sm not in probing
                            )
                        )
                        plans = healthy + probing

                if plans:
                    # 协议贴合度（magpie 的 keyFit 次序）：同协议是**精确**候选，
                    # 需要翻译的候选在同一档内只作为后备。否则一个便宜的翻译腿
                    # 会仅凭 score 抢走本来可以字节直通的请求 —— 白白丢掉厂商
                    # 私有字段（cache_control、thinking 签名……）。
                    exact = [sm for sm in plans if not _translates(sm[0], req.protocol)]
                    secondary: list[tuple[ProviderSpec, ModelSpec]] = []
                    if exact and len(exact) != len(plans):
                        secondary = [sm for sm in plans if sm not in exact]
                        plans = exact
                    pick, rejected = self._pick_plan(plans, req, now)
                    if pick is None and secondary:
                        # 精确候选全体落选（碎片门槛/分数）⇒ 才轮到翻译腿
                        reasons.extend(rejected)
                        plan_rejections.extend(rejected)
                        reasons.append(
                            "同协议候选均未入选，改试翻译腿："
                            + ", ".join(sm[0].id for sm in secondary)
                        )
                        pick, rejected = self._pick_plan(secondary, req, now)
                    if pick is not None:
                        spec, model, reason = pick
                        return _Pick(spec, model, reason, binding, False)
                    reasons.extend(rejected)
                    plan_rejections.extend(rejected)

        # 失败撤销的是粘滞优先权，不是原会话的继续资格。正常 Plan 全落选后，
        # 仍可重选原绑定（如 DRAINING）；不能因此把剩余额度保留给旧会话的腿封死。
        # 同圈失败排除、真实额度、人工停用和熔断仍由 _admissible 统一执行。
        if binding is not None and binding.failed:
            for spec, model in cands:
                if (
                    not spec.is_plan or spec.id in blocked
                    or (spec.id, model.name) != (binding.provider_id, binding.model)
                ):
                    continue
                ok, why = self._admissible(spec, model, req, now, new_session=False)
                if ok:
                    return _Pick(
                        spec, model, f"retry-existing:{binding.cache_domain}", binding, False,
                    )
                reasons.append(f"{spec.id}: 原会话重选不可用 —— {why}")

        # ── 第三层：兜底。付费 PAYG 只在所有 Plan **确实额度耗尽**时启用；
        # 免费渠道可在 Plan 暂不可用时接手，不会把临时故障变成现金消耗。
        # Plan 额度被硬闸挡住时，拒绝原因只会是官方已达准入上限、窗口余额不足，
        # 或生命周期的 EXHAUSTED；DRaining（保留低额度给已运行会话）也不触发 PAYG。
        quota_candidates = [
            why for why in plan_rejections
            # 这两类都表示「这条腿对本次请求根本不可选」，与额度是否耗尽无关。
            # ⛔ 不能只黑名单「协议不匹配」：新加的「翻译不支持」会否决整个 PAYG 兜底。
            if "协议不匹配" not in why and "翻译不支持" not in why
        ]
        def quota_rejection(why: str) -> bool:
            if (
                "status=exhausted" in why
                or ("window " in why and "不足" in why)
                or "官方已用" in why
            ):
                return True
            provider_id = why.split(":", 1)[0]
            # on_error 对**真实**额度耗尽会开熔断，生命周期于是报 `status=cooldown`，
            # 字符串上看不出这是额度还是 5xx。只有 on_error 亲笔记下的额度封禁到期
            # 时刻能证明它属于额度类拒绝。⛔ 不许把任何 cooldown 都当耗尽：否则一次
            # 5xx 冷却就会让新会话掉到付费兜底烧现金。
            if self._quota_bans.get(provider_id, 0.0) > now:
                return True
            return (
                "本次请求内已失败过" in why
                and provider_id in req.quota_exhausted
            )

        quota_exhausted = bool(quota_candidates) and all(
            quota_rejection(why) for why in quota_candidates
        )
        # `req.quota_exhausted` 只代表真实上游额度耗尽；CPA 账号在进入
        # `account_unavailable` 前已全部由此集合确认时，不能再被本地冷却理由覆盖。
        cpa_quota_only = bool(req.quota_exhausted) and all(
            any(spec.id == provider_id and spec.is_plan for spec, _ in cands)
            for provider_id in req.quota_exhausted
        )
        if cpa_quota_only:
            quota_exhausted = True
        transient_plan_failure = (
            bool(blocked)
            or bool(self.transient_cooldowns(req.model_alias, now))
            or any(
                "本次请求内已失败过" in why
                and why.split(":", 1)[0] not in req.quota_exhausted
                for why in plan_rejections
            )
        )
        # 真·最后一格：`free` 侧不花钱，可在临时故障时接手；
        # `last_resort` 侧花钱，只在 Plan 确实全不可用（非本请求内或削峰中的瞬时抖动）时启用。
        # ⛔ 瞬时故障（transient_plan_failure）绝不上付费兜底，交由 engine 救援重试，
        #    避免把 1 秒的上游并发削峰变成真金白银的现金消耗。
        free_available = any(
            not spec.is_plan and spec.is_free
            for spec, _ in cands
        )
        last_resort_admissible = (
            not transient_plan_failure
            and any(not spec.is_plan and spec.last_resort for spec, _ in cands)
        )
        payg_blocked = alias_has_plan and (transient_plan_failure or not quota_exhausted)
        if payg_blocked and not (free_available or last_resort_admissible):
            reasons.append("PAYG 未启用：Plan 额度未确认耗尽或仍有临时故障")
            return None
        if payg_blocked:
            reasons.append("Plan 候选暂不可用：尝试兜底档")

        paygs = []
        for spec, model in cands:
            if spec.is_plan or spec.id in blocked:
                continue
            if payg_blocked and not (spec.is_free or (last_resort_admissible and spec.last_resort)):
                reasons.append(f"{spec.id}: PAYG 未启用：Plan 额度未确认耗尽或仍有临时故障")
                continue
            # 付费兜底受钱闸约束；免费渠道不计入消费。
            ok, why = self._admissible(spec, model, req, now, new_session=True)
            if ok:
                paygs.append((spec, model))
            else:
                reasons.append(f"{spec.id}: {why}")

        if paygs:
            # 兜底档同样先精确后翻译
            exact_payg = [sm for sm in paygs if not _translates(sm[0], req.protocol)]
            if exact_payg and not (
                req.model_alias in ROLE_POOL_ALIASES or self.cfg.is_ordered(req.model_alias)
            ):
                paygs = exact_payg
            if req.model_alias in ROLE_POOL_ALIASES or self.cfg.is_ordered(req.model_alias):
                # 角色池内多个 PAYG 按 alias 列表顺序取第一个可准入的；
                # 能走到这里说明原合法兜底条件已经满足，顺序本身不会让 PAYG
                # 在 Plan 仍可用时提前越权。
                spec, model = paygs[0]
            else:
                spec, model = max(
                    paygs,
                    key=lambda sm: (
                        -sm[0].tier, sm[0].priority, self.score(sm[0], sm[1], req, now)
                    ),
                )
            if spec.is_free:
                reason = "free-fallback"
            elif spec.last_resort:
                reason = "last-resort"
            else:
                reason = "payg-fallback"
            return _Pick(spec, model, reason, binding, False, tuple(reasons))

        # ── 安全网：真·最后一格。其余候选**全部**不可用时，连它自己的熔断也跳过，
        #   仍然放行一次。理由（实测 2026-10-24）：客户端（Claude Code）是**依赖本
        #   网关**的 —— 网关回 503 时它没有第二个 base_url 可换，整个会话当场死；
        #   而「再撞一次上游、拿到一个真实的上游错误」至少还有机会成功。
        #   ⛔ 只在其余候选全不可用时走到这里，健康路径不受影响。
        for spec, model in cands:
            if not spec.last_resort or spec.id in blocked:
                continue
            # 仅临时开路可强制放行；半开探针已经在飞时等它的结果。
            if self.breaker.state(spec.id, now) != OPEN:
                continue
            # 安全网只可略过自己的熔断；不能因存在不可用的免费腿绕过付费准入。
            if payg_blocked and not (spec.is_free or last_resort_admissible):
                continue
            ok, why = self._admissible(spec, model, req, now, new_session=True,
                                       ignore_breaker=True)
            if ok:
                return _Pick(spec, model, "last-resort-forced", binding, False,
                             tuple(reasons), True)
            reasons.append(f"{spec.id}: {why}")

        return None

    def _commit(self, pick: "_Pick", req: GatewayRequest, now: float) -> Decision:
        """取号之后才做的三件事：指 active 指针、落绑、拼 Decision。

        顺序上它**必须**在取号成功之后：这三件都有副作用，而取号可能失败。
        """
        spec = pick.spec
        # 出口协议在**准入时**已经判过（_admissible），这里只把它带进 Decision：
        # 引擎靠它决定「字节直通」还是「走 IR 转换」。
        out = outbound_for(spec, req.protocol)
        # 这条会话正粘着的渠道就是「当前 upstream」。把指针指过去，新会话才会跟着它，
        # 而不是掉回冷路径重新算一遍（只对参与量化的渠道设：非量化 plan 没有块账，
        # 让它当 active 只会把下一轮的 sticky 判据一直判空）。
        if self.policy.quantum_of(spec) > 0:
            self._active_plan = spec.id
        if pick.sticky:
            if pick.recovery_checked_at is not None and pick.binding is not None:
                pick.binding.last_recovery_check_at = pick.recovery_checked_at
            return Decision(
                provider=spec, model=pick.model.name,
                reason=pick.reason, stuck_to_session=True,
                protocol=out.protocol if out else None,
                base_url=out.base_url if out else None,
            )
        reason = self._bind(pick.binding, spec, pick.model, req, pick.reason, now)
        return Decision(
            provider=spec, model=pick.model.name, reason=reason,
            plan_rejections=pick.plan_rejections,
            protocol=out.protocol if out else None,
            base_url=out.base_url if out else None,
        )

    def _bind(
        self,
        binding,
        spec: ProviderSpec,
        model: ModelSpec,
        req: GatewayRequest,
        reason: str,
        now: float,
    ) -> str:
        """落绑，并在**这条会话换过渠道**时点名 + 计数，返回最终的 reason。

        判据是「**本来粘着谁**、现在落到了别人身上」：只有 `binding` 非空且
        provider/model 变了才算换。新会话（binding 为 None）不算 —— 它没有旧前缀可丢。

        reason 会被印进 `x-gateway-reason` 响应头，所以这里只放 ASCII。
        """
        if binding is not None and (binding.provider_id, binding.model) != (spec.id, model.name):
            self.rebinds += 1
            reason = f"rebind-from:{binding.provider_id} {reason}"
        degraded = self._is_degraded_pick(req.model_alias, spec.id, model.name)
        # 降级链不重置计时：仍是 degraded 就沿用旧起点；恢复成非降级时清空。
        degraded_since = None
        if degraded:
            if binding is not None and binding.degraded:
                # A valid origin may be 0.0. Legacy bindings use the same bound_at
                # fallback as the recovery check, including across another downgrade.
                degraded_since = (
                    binding.degraded_since
                    if binding.degraded_since is not None
                    else binding.bound_at
                )
            else:
                degraded_since = now
        self.affinity.bind(
            scope_key(req.session_id, req.model_alias),
            spec.id, spec.cache_domain, model.name, now,
            degraded=degraded, degraded_since=degraded_since,
            last_recovery_check_at=None,
        )
        return reason

    def _is_degraded_pick(self, alias: str, provider_id: str, model: str) -> bool:
        """有序池中未落到首位的绑定；不声称前面的成员当时可用。"""
        if not (self.cfg.is_ordered(alias) or alias in ROLE_POOL_ALIASES):
            return False
        cands = self.cfg.candidates(alias)
        return bool(cands) and (cands[0][0].id, cands[0][1].name) != (provider_id, model)

    def _preferred_ordered_plan(
        self,
        cands: list[tuple[ProviderSpec, ModelSpec]],
        current: tuple[str, str],
        req: GatewayRequest,
        now: float,
        blocked: set[str],
    ) -> ProviderSpec | None:
        """复用真实选择判据考察恢复，不领取探针号、不落绑。"""
        earlier = set()
        for spec, model in cands:
            if (spec.id, model.name) == current:
                break
            earlier.add((spec.id, model.name))
        else:
            return None
        pick = self._pick_role_plan(cands, req, now, blocked, [], [])
        if pick is not None and (pick[0].id, pick[1].name) in earlier:
            return pick[0]
        return None

    def _pick_role_plan(
        self,
        cands: list[tuple[ProviderSpec, ModelSpec]],
        req: GatewayRequest,
        now: float,
        blocked: set[str],
        reasons: list[str],
        plan_rejections: list[str],
    ) -> tuple[ProviderSpec, ModelSpec, str] | None:
        """角色池的 Plan 选择：**严格按 alias 成员顺序**逐个尝试。

        与普通 alias 的区别只有「先试谁」：每个成员仍先过 `_admissible`
        （协议/能力/生命周期/熔断/额度/人工停用），再交给 `_pick_plan`
        （量化块账、碎片门槛、score）。前一个不可用/不值得激活时才看下一个；
        不存在「移到第一位就绕过套餐额度或钱闸」的捷径。

        粘滞在第一层已经处理：健康且已绑定的会话直接命中，不进入这里。
        """
        plans: list[tuple[ProviderSpec, ModelSpec]] = []
        for spec, model in cands:
            if not spec.is_plan or spec.id in blocked:
                continue
            # 池里挑人 = 分配一个**新**会话，用严格判据。
            ok, why = self._admissible(spec, model, req, now, new_session=True)
            if ok:
                plans.append((spec, model))
            else:
                rejection = f"{spec.id}: {why}"
                reasons.append(rejection)
                plan_rejections.append(rejection)

        if not plans:
            return None

        # 健康腿存在时仅允许到期探针参与；保留有序池的原顺序，
        # 否则把探针永远排在健康兜底之后，首选就再也没有恢复机会。
        healthy = [sm for sm in plans if self.breaker.state(sm[0].id, now) == CLOSED]
        if healthy and len(healthy) != len(plans):
            probing = [
                sm for sm in plans
                if self.breaker.state(sm[0].id, now) != CLOSED
                and self.breaker.probe_due(sm[0].id, now)
            ]
            reasons.append(
                "半开腿不接新会话（健康腿还在）："
                + ", ".join(
                    sm[0].id for sm in plans if sm not in healthy and sm not in probing
                )
            )
            plans = [sm for sm in plans if sm in healthy or sm in probing]

        for plan in plans:
            pick, rejected = self._pick_plan([plan], req, now)
            if pick is not None:
                return pick
            reasons.extend(rejected)
            plan_rejections.extend(rejected)
        return None

    def _pick_plan(
        self,
        plans: list[tuple[ProviderSpec, ModelSpec]],
        req: GatewayRequest,
        now: float,
    ) -> tuple[tuple[ProviderSpec, ModelSpec, str] | None, list[str]]:
        """Plan 池里挑人。返回 (选中, 落选理由)。

        `plans` 已经过 `_admissible`（新会话判据），这里只管**排序与门槛**。

        顺序：

          ① 粘滞 —— 当前 active 还能接新会话，就用它，**别人的账本一个都不查**。
             这是热路径的全部：一次成员比较。代价是「谁分高」不再影响已粘住的池，
             得到的是一整天的缓存命中（11791：Stickiness > Load Balancing）。
          ② 冷路径 —— 当前 active 不能用了，才算块账，只挑**至少还有一整管**的。
          ③ 非量化 plan —— 没有块账的渠道（没配 quantum），不是碎片，按原 score 排。
          ④ 应急碎片 —— 连一整管都凑不齐了，碎片够 `fragment_floor` 管才考虑。
          ⑤ 都不够 ⇒ 不挑，交给 PAYG 兜底。

        ⚠️ ③ 在 ④ 之前是**判断**，出处里没有这一档：9594 只写了「完整块 → 碎片 →
        PAYG」，因为它的世界里每个 Plan 都有块账。本仓允许「不声明 quantum 的
        plan」存在，而那种渠道没有块账 ⇒ 它不是「碎片」，把一整块都没动过的
        渠道排到一个残渣后面说不过去。反向的读法（碎片优先）保留在此处备查。

        ⚠️ 阈值本身是 policy 层的数据（`activation_quantum`），Router 不知道
        Go 是 20/50/100。以后加别的订阅只改配置。
        """
        quanted: list[tuple[ProviderSpec, ModelSpec, Allocation]] = []
        plain: list[tuple[ProviderSpec, ModelSpec]] = []

        # ── ① 粘滞：指针还在可用候选里就直接用它，⛔ 在此之前**一个块账都不算**。
        # 顺序很要紧：把 evaluate 放在这个循环之前，热路径就得为每个候选查一遍
        # 窗口账本 —— 那正好是这里要省掉的东西（实测：先算账的热路径 evaluate
        # 调用数是 2，挪到指针之后是 0）。
        if self._active_plan is not None:
            for spec, model in plans:
                if spec.id == self._active_plan:
                    return (spec, model, "plan-sticky-active"), []
            # active 不在这批候选里（别的别名、或它已经不 admissible 了）。
            # ⛔ 这里**不清指针**：清掉会让两个别名轮流把对方的指针擦掉。
            # 留着只多花一次比较，而且下一轮选出来的人会覆盖它。

        for spec, model in plans:
            alloc = self.policy.evaluate(spec, self.quota.snapshots(spec, now))
            if alloc is None:
                plain.append((spec, model))
            else:
                quanted.append((spec, model, alloc))

        if not quanted:
            # 一个量化渠道都没有 ⇒ 与加这个模块之前**逐位相同**
            return self._by_score(plans, req, now), []

        # ── ② 冷路径：只挑有完整块的，按块账字典序
        full = [t for t in quanted if t[2].activatable]
        if full:
            spec, model, alloc = max(full, key=lambda t: t[2].key)
            return (
                spec,
                model,
                f"plan-activate blocks={alloc.full_blocks} "
                f"future={alloc.future_blocks} cap={alloc.capacity:.4f}",
            ), []

        # ── ③ 非量化 plan 按原 score（它们不是碎片）
        if plain:
            return self._by_score(plain, req, now), []

        # ── ④ 应急：碎片也要够一档才值得冷启动
        emerg = [t for t in quanted if t[2].emergency_ok]
        if emerg:
            spec, model, alloc = max(emerg, key=lambda t: t[2].key)
            return (
                spec,
                model,
                f"plan-fragment cap={alloc.capacity:.4f} "
                f"floor={alloc.min_fragment:.4f}",
            ), []

        # ── ⑤ 碎片都在门槛以下 ⇒ 不碰（吃了它就得马上再切一次），直接去 PAYG
        return None, [
            f"{spec.id}: 量化：只剩碎片 cap={alloc.capacity:.4f} "
            f"< 应急门槛 {alloc.min_fragment:.4f}"
            for spec, _, alloc in quanted
        ]

    def _by_score(
        self,
        plans: list[tuple[ProviderSpec, ModelSpec]],
        req: GatewayRequest,
        now: float,
    ) -> tuple[ProviderSpec, ModelSpec, str]:
        """原来的那一档：max score。score 只算一次 —— 它内部要查每个窗口的账本，
        调两遍（一遍挑人、一遍拼理由）等于把冷路径的成本白翻一倍。

        `max` 取**第一个**最大者：先算分再取 max 与原来 `max(plans, key=score)`
        选出的是同一个（并列时都取靠前者），只是分数不再重算。
        """
        best, best_score = max(
            ((sm, self.score(sm[0], sm[1], req, now)) for sm in plans),
            key=lambda t: t[1],
        )
        return best[0], best[1], f"plan-select score={best_score:.2f}"

    def task_admission(self, spec: ProviderSpec, model: ModelSpec,
                       now: float | None = None) -> tuple[bool, str]:
        """完整任务的启动前可用性，不预留额度、不取探针号，也不预测任务用量。

        实际 CLI 的每次 HTTP 请求仍经过完整准入。完整文件任务不充当半开恢复探针；
        固定单目标调用保留原有请求级探测能力，恢复为 closed 后新任务重新优先选择。
        """
        now = time.time() if now is None else now
        ok, reason = self.message_admission(spec, model, now)
        if not ok:
            return False, reason
        if self.breaker.state(spec.id, now) != CLOSED:
            return False, "熔断恢复中：完整任务不作为半开请求探针"
        return True, "ok（仅启动前可用性；每次真实请求仍须完整准入）"

    def message_admission(self, spec: ProviderSpec, model: ModelSpec,
                          now: float) -> tuple[bool, str]:
        """完整池的单次 Messages 请求只读预检；半开探针仍由 select 选中后独占。"""
        if not spec.is_plan and not spec.is_free:
            return False, "自动完整池不启用 PAYG；付费目标须由用户明确选择"
        if not self.cfg.api_key(spec):
            return False, f"未配置 {spec.api_key_env}"
        req = GatewayRequest(model_alias="", session_id="", protocol="anthropic")
        return self._admissible(spec, model, req, now, new_session=True)

    def _admissible(
        self,
        spec: ProviderSpec,
        model: ModelSpec,
        req: GatewayRequest,
        now: float,
        *,
        new_session: bool,
        ignore_breaker: bool = False,
    ) -> tuple[bool, str]:
        """协议 → 本次已失败 → 能力 → 生命周期 → 熔断 → 额度。

        顺序固定：先判「该不该用」，再判「能不能用」。协议放最前面是因为
        拿 anthropic 格式的请求去撞 openai 渠道，注定 100% 失败，没必要浪费一次尝试。

        `new_session` 决定用哪个生命周期谓词（见 lifecycle.py）：
        - True  —— 这是给会话**分配**渠道（池里挑人、兜底），走严格判据；
        - False —— 会话已经在这条渠道上，走「能不能继续」判据。

        ⚠️ 本函数是**考察**路径：一轮 select 会把每个候选都过一遍，最终只用其中一个。
        所以这里只能读熔断器的**只读**视图 `can_probe()`，⛔ 绝不能调 `allow()` ——
        allow() 是取号（半开只放一个），考察时取走又不归还，会让没被选中的腿永久
        停在 "熔断 half_open"（见 breaker 模块 docstring 里的实测）。号由
        `select()` 在确定选中之后才发。
        """
        # ⭐ 人工停用是**绝对**闸门，必须放在最前面：新会话、老粘滞、free/PAYG、
        #    last_resort、以及连熔断都跳过的安全网，全部经过本函数 —— 所以在这里
        #    统一拒绝，任何选路分支都绕不过去。⛔ 不伪造额度耗尽、不动熔断/绑定/
        #    额度：取消停用后仍按原来的 quota/breaker/tier/花钱闸门走。
        if self.quota.ledger.is_provider_disabled(spec.id):
            return False, "人工停用（disabled=true）"
        if spec.id in req.exclude:
            return False, "本次请求内已失败过"
        # PAYG 无窗口时不能靠 can_reserve 拦截欠费；强制兜底也须等待额度恢复。
        quota_ban_until = self._quota_bans.get(spec.id, 0.0)
        if not spec.is_plan and quota_ban_until > now:
            return False, f"额度耗尽（{ceil(quota_ban_until - now)}s 后重新探测）"
        try:
            out = outbound_for(spec, req.protocol)
            if out is None:
                return False, reason_for(spec, req.protocol)
        except ValueError as exc:
            return False, str(exc)
        # 翻译不能悄悄丢语义约束：Anthropic Messages 没有 response_format，
        # 把 json_schema 丢掉等于把「必须符合 schema」变成「希望它符合」。
        if (
            out.translates
            and out.protocol == "anthropic"
            and "structured_output" in req.required_capabilities
        ):
            return False, "翻译不支持：Anthropic Messages 无法表达结构化输出约束"
        missing = req.required_capabilities - model.capabilities
        if missing:
            return False, f"模型 {model.name} 缺能力 {sorted(missing)}"
        gate = (
            self.lifecycle.can_accept_new_session
            if new_session
            else self.lifecycle.can_continue_existing_session
        )
        ok, why = gate(spec, now)
        if not ok:
            return False, why
        if not ignore_breaker and not self.breaker.can_probe(spec.id, now):
            return False, f"熔断 {self.breaker.state(spec.id, now)}"
        ok, why = self.quota.can_reserve(spec, req.estimated_usage, now)
        if not ok:
            return False, why
        return True, "ok"

    # ------------------------------------------------------------------ 打分

    def pacing_debt(self, spec: ProviderSpec, now: float) -> float:
        """use-it-or-lose-it 压力：elapsed - consumed。

        只对 **fixed** 窗有意义（周/月额度不用完就浪费）。滚动窗 elapsed 恒为 1，
        算进来会让所有 plan 看起来都「欠用」，故排除。
        """
        fixed = [w for w in spec.windows if w.mode == "fixed"]
        if not fixed:
            return 0.0
        from ..quota.windows import elapsed_fraction

        debts = []
        for w in fixed:
            snap = self.quota._snapshot(spec, w, now)
            debts.append(elapsed_fraction(w, now) - snap.used_fraction)
        return clamp(sum(debts) / len(debts))

    def score(
        self, spec: ProviderSpec, model: ModelSpec, req: GatewayRequest, now: float | None = None
    ) -> float:
        now = time.time() if now is None else now
        affinity = 1.0 if req.cache_domain_hint == spec.cache_domain else 0.0
        return (
            W_AFFINITY * affinity
            + W_UNDERUSE * self.pacing_debt(spec, now)
            + W_HEALTH * self.quota.headroom(spec, now)
            - W_ERROR * self.breaker.error_rate(spec.id, now)
            - W_LATENCY * self.breaker.latency_penalty(spec.id, now)
            + 0.01 * spec.priority
        )

    # ------------------------------------------------------------------ 结果回灌

    def _cooldown_cap(self, spec: ProviderSpec, error_class: str | None = None) -> float | None:
        """实时读数渠道的熔断封顶；其余渠道返回 None（照旧走 30s→900s 的退避）。

        2026-10-28 实测：Google 的按模型限流是**几十秒到 5 分钟**的窗口，而熔断器
        会按 30→60→…→900s 爬升 ⇒ 一条余量 100% 的腿被自己停 15 分钟，用户看到的
        就是「gemini 明明有额度，切过去却说不可用」。

        ⭐ `rate_limit` 再压到 `CAPACITY_SHED_COOLDOWN_S`：那是**上游在削峰**，不是
        这条腿坏了。实测（2026-10-28 20:21）一次并发突发让两条 Gemini 腿同时 429，
        熔断器把两条一起开 60~120s ⇒ 整个 `gemini-cc` 别名连续 503，看起来像「坏了」，
        而几秒后真实推理就恢复了。削峰只需要**几秒**的让路。
        """
        usage = spec.usage
        if usage is None or not usage.live_readout:
            return None
        if error_class in (RATE_LIMIT, CAPACITY_SHED):
            return CAPACITY_SHED_COOLDOWN_S
        return LIVE_READOUT_COOLDOWN_S

    def transient_cooldowns(self, alias: str, now: float | None = None) -> set[str]:
        """alias 候选里仍处在**削峰让路**窗口的渠道（不是正常 breaker 故障）。"""
        now = time.time() if now is None else now
        return {
            spec.id for spec, _ in self.cfg.candidates(alias)
            if self.breaker.transiently_open(spec.id, now)
        }

    def capacity_shed(self, spec: ProviderSpec, now: float | None = None) -> bool:
        """这次失败是不是**上游在削峰**（而不是这条腿/这个账号真不可用）。

        判据就是 `_live_readout_contradicts`：实时余量明明有，上游却报「额度耗尽」。
        对这类失败，正确处置是「让路几秒 + 换腿/重试」，⛔ 不是「封号级别的熔断」。
        """
        return self._live_readout_contradicts(spec, time.time() if now is None else now)

    def _live_readout_contradicts(self, spec: ProviderSpec, now: float) -> bool:
        """实时余量读数是否**明确反驳**上游那句「额度耗尽」。

        只对声明了 `usage.live_readout: true` 的渠道生效 —— 那个标志的意思是
        「这个端点读的是**此刻**的余量，不是缓存的上一个窗口」。它以真实读数为准，
        所以有资格推翻一条 429。

        三条都要满足，缺一不可：
          ① 该渠道声明了实时读数；
          ② **至少有一个窗口**有新鲜读数（`source == official_api` 且未 stale）；
          ③ 这些**有官方读数的**窗口，官方已用都低于准入上限，即确有剩余。

        ⚠️ 没有被 `usage.window_map` 覆盖的窗口**不参与**这个判断：它们对这个端点
        本来就没有读数，把它们算成「证据不足」会让这条判据在「配了 5h + 7d 但端点只
        报 5h」的配置里**静默失效**（实测 2026-10-28：E2E 里就是这个形状，
        `capacity_shed` 恒 False，削峰判据一次都没生效）。

        报错方向：只在「读数说还行」时返回 True（把封禁降级成短冷却）。
        读数过期时返回 False（照上游封）—— 宁可多封一次，也不要拿旧数当新数。

        ⛔ 例外：`cpa_antigravity` 的读数是**账号池级聚合**（`parse_antigravity_limits`：
        「账号池内至少一个账号的最高剩余比例，不代表当前粘滞账号可用」）。池里任一
        账号有余量并不构成「刚吃 429 的这条腿还有余量」的证据，故它不能反驳单腿的
        429 —— 直接返回 False，照上游封（该渠道仍受 `live_readout` 的 600s 封顶）。
        其余 `live_readout` 渠道（如 `usage` / `antigravity_limits`）是单端点实时读数，
        保留下面的 stale / unknown / 已达阈值三条分支不变。
        """
        usage = spec.usage
        if usage is None or not usage.live_readout:
            return False
        # ⛔ 池级聚合读数不能反驳单腿的 429：池里任一账号有余量 ⇒ 旧判据恒判「仍有
        #    剩余」⇒ 同一个已耗尽账号被无限重试（2026-11-08 21:04 生产事故）。
        if usage.format == "cpa_antigravity":
            return False
        snaps = self.quota.snapshots(spec, now)
        if not snaps:
            return False
        checked = 0
        for s in snaps:
            if s.source == UNKNOWN_SOURCE or s.source == "local_ledger" or s.stale:
                continue
            checked += 1
            pct = s.official_percent
            if pct is None or pct >= self.quota.admit_max_percent:
                return False
        return checked > 0

    def on_success(self, spec: ProviderSpec, latency_s: float) -> None:
        self.breaker.record_success(spec.id, latency_s)

    def on_error(
        self, spec: ProviderSpec, error_class: str, retry_after_s: float | None = None,
        now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        # 选择并不等于调用成功。错误必须撤销粘滞保护，即便尚未达到熔断阈值，
        # 或随后全腿不可用，也不能把最后失败的位置当作健康驻留点。
        # 请求本身错误/小输出预算造成的空文本不代表 provider 故障，不能连坐其它会话。
        if error_class in RETRYABLE:
            self.affinity.invalidate_provider(spec.id)
        # ⭐ 实时余量仍在、上游却说 quota exhausted ⇒ 它只是**削峰**，不是这条腿故障。
        # 只让路 1s，不记熔断失败、不指数退避、不触发 QUOTA_EXHAUSTED 的长封禁。
        # 否则两条 Gemini 腿同一波被削峰时，各自三次请求就能被 provider breaker
        # 一起封住；粘滞会话永远被赶走，用户只收到 503（2026-10-28 20:21 实测）。
        if error_class in (RATE_LIMIT, CAPACITY_SHED, QUOTA_EXHAUSTED) and self.capacity_shed(spec, now):
            # `open_for` 先归还半开探针票，再设置 1s 让路；不追加失败事件。
            self.breaker.open_for_transient(spec.id, CAPACITY_SHED_COOLDOWN_S, now)
            log.warning("实时余量仍有剩余，%s 被上游削峰：让路 %.1fs，不计 provider 熔断失败",
                        spec.id, CAPACITY_SHED_COOLDOWN_S)
            return
        self.breaker.record_failure(spec.id, error_class, now,
                                    cap_s=self._cooldown_cap(spec, error_class))
        if error_class == QUOTA_EXHAUSTED:
            # 实时读数缺失/过期，或读数本身已达耗尽阈值 ⇒ 不得把它乐观改判成削峰。
            # quota exhausted = 本窗口内这个 provider 等于别人的 limit
            until = now + (retry_after_s if retry_after_s else 3600.0)
            # CPA 的 QUOTA_EXHAUSTED 已在 `_invoke_cpa()` 按 prefix/model 记录，
            # 此处只说明「本次 provider 内账号都失败」，不能把一个账号的 Retry-After
            # 再投影成整条多账号 provider 的 breaker / `_quota_bans`。
            # 账号池下一次选择由 CpaAccountAffinity 和官方逐账号读数负责。
            if spec.cliproxy is not None:
                log.warning(
                    "CPA 账号池 %s 本次耗尽：保留账号级冷却，不设置 provider 额度封禁 "
                    "（retry_after=%r）",
                    spec.id, retry_after_s,
                )
                return
            # 只有**真的落了硬封**的额度耗尽才记进 `_quota_bans`（削峰已在上面的
            # capacity_shed 分支提前 return，不会走到这里）。
            if spec.usage is not None:
                # 官方额度渠道：用 Retry-After 精确封；首个「原始 429」可能没有该头，
                # 此时只短暂退避，让后台 official quota refresh 更新 5h / 7d 的真实百分比。
                # ⛔ 不把短兜底写进长期额度账：窗口重置后需首次调用才启动下一段计时。
                secs = retry_after_s
                source = "Retry-After"
                if secs is None:
                    # 首个原始 429 可能没有 Retry-After，但 CPA 前一轮 management GET
                    # 已缓存 5h reset-at。用这个**绝对重置时刻**，⛔ 不是「从现在再等 5h」：
                    # 重置后需一次调用才会启动下一段计时，封到准确重置点不会推迟它。
                    primary = spec.usage.window_map.get("primary")
                    primary_snap = next(
                        (s for s in self.quota.snapshots(spec, now) if s.window == primary),
                        None,
                    )
                    if primary_snap and primary_snap.reset_at and primary_snap.reset_at > now:
                        secs = primary_snap.reset_at - now
                        source = "CPA 5h reset-at"
                    else:
                        secs = QUOTA_BLIND_COOLDOWN_S
                        source = "短兜底（无 Retry-After / reset-at）"
                if spec.usage.live_readout:
                    # ⭐ 额度读数渠道的 Retry-After 可能和真实推理相矛盾：
                    #    2026-10-28 19:57 同一账号的 `/account-limits` 报两个 Gemini 模型
                    #    `isRateLimited=true`、reset +2h，但我们对两个模型各发真实
                    #    `/v1/messages` 都得到 200。故这个头不能当精确封禁；最多短退避 600s，
                    #    让下一轮配额读取/新请求重新验证。长期 2h 不可用会错误挡住已工作的腿。
                    secs = min(secs, QUOTA_BLIND_COOLDOWN_S)
                    source += f"（实时读数渠道 Retry-After 封顶 {QUOTA_BLIND_COOLDOWN_S:.0f}s）"
                log.warning(
                    "额度封禁 %s：%.0fs（error_class=%s source=%s retry_after=%r）",
                    spec.id, secs, error_class, source, retry_after_s,
                )
                self.breaker.open_for(spec.id, secs, now)
                quota_ban_until = now + secs
            elif spec.windows:
                for w in spec.windows:
                    # 记到**账本键**上：上游是按**账号**封的，记在腿上会给同一个账号的
                    # 另一条协议腿留一条通向已耗尽额度的路（见 types.ProviderSpec.ledger_key）
                    self.quota.note_exhausted(spec.ledger_key, w.name, until)
                quota_ban_until = until
            else:
                # 无窗口也要在第一次明确耗尽时立即冷却，缺少重置时刻则定时重探。
                secs = QUOTA_BLIND_COOLDOWN_S if retry_after_s is None else retry_after_s
                secs = max(1.0, min(secs, self.breaker.MAX_RETRY_AFTER_S))
                self.breaker.open_for(spec.id, secs, now)
                quota_ban_until = now + secs
            self._quota_bans[spec.id] = quota_ban_until
