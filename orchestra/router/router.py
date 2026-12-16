"""Routing: Sticky → Plan pool → PAYG fallback.

There is deliberately no request-level round robin. Decision order is fixed and each step explains its reason,
so failures remain answerable: why did this request switch?

Plan selection has a hot path and a cold path (see policy.py and _pick_plan):
if the active upstream accepts new sessions, one memory-pointer read suffices, without ledger queries;
only when it is genuinely unavailable do we calculate provider quota blocks. Complexity stays on the
rare cold path; ordinary requests pay for one comparison.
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

# Score weights (original user wording: “初始不要写得太复杂”).
W_AFFINITY = 100.0
W_UNDERUSE = 30.0
W_HEALTH = 20.0
W_ERROR = 20.0
W_LATENCY = 5.0

# Short fallback when a windowless route reports quota exhaustion without upstream Retry-After.
#
# Normally use upstream readings: Codex 429 Retry-After reports seconds until window reset,
# observed varying values include 1009 / 1288 / 2677 / 3189; this covers only"missing readings"in rare cases.
#
# Never use a full 5h window: the next window starts only after a post-reset call,
# so a longer block delays the next timer and thus actual recovery.
# The gateway must not postpone available quota itself; keep this fallback short.
QUOTA_BLIND_COOLDOWN_S = 600.0

# Breaker cap for channels with live quota readings (`usage.live_readout: true`).
#
# Their true gate is the next reading (`official_refresh_s`, default 300s); the breaker only prevents
# immediate retries. Observed 2026-10-28 on Antigravity: the upstream per-model limit window is
# `actualResetMs: 300000`(5 minutes), while default breaker delays grow 30→60→120→…→900s,
# leaving a route with 100% remaining quota blocked for 15 minutes.
LIVE_READOUT_COOLDOWN_S = 120.0

# Yield duration for upstream capacity shedding: quota remains but exhaustion is reported.
# Observed 2026-10-28 20:21: a concurrency burst gave two Gemini routes 429s; blocking for 60–120s
# would leave the entire `gemini-cc` alias returning 503 even though real inference recovered seconds later.
CAPACITY_SHED_COOLDOWN_S = 1.0
# Claude Code's retry UI rounds sub-second delays to 0s; a visible five-second server hint
# prevents its 10-attempt client loop from hammering both Google model legs during a shed.
CAPACITY_SHED_RETRY_AFTER_S = 5.0

log = logging.getLogger("orchestra.router")

# Only these two role pools consume ordered alias members; other aliases still use tier →
# priority/score. Candidate order is an explicit user preference, not a tier replacement:
# every route still passes full _admissible / _pick_plan / breaker / quota / spending gates.
ROLE_POOL_ALIASES = frozenset({"agentos-superior", "agentos-subordinate"})


class NoProviderAvailable(RuntimeError):
    def __init__(self, reasons: list[str]) -> None:
        self.reasons = list(dict.fromkeys(reasons))
        super().__init__("No provider available:" + "; ".join(self.reasons))


class _Pick(NamedTuple):
    """`_pick()` returns an uncommitted selection.

    It separates choosing a route (pure computation) from committing it (affinity, active pointer,
    and half-open probe acquisition). Commit has side effects, and probe acquisition can fail,
    requiring the whole selection to run again.
    """

    spec: ProviderSpec
    model: ModelSpec
    reason: str                 # Original reason before binding (ASCII for HTTP headers)
    binding: Binding | None     # Binding observed during selection, used by`_commit` when committing
    sticky: bool                # True = first-layer match: same channel, without entering `_bind`
    # When choosing fallback, retain each Plan route rejection verbatim rather than summarizing it.
    # These reasons must reach alerts: the old fallback alert reported only available Plan 9/9,
    # which can coexist with spending cash on this request: 9/9 describes the pool,
    # not the candidate set for this request. Without per-route reasons, available quota appears
    # to be ignored without explaining the blocker. See control.note_request.
    plan_rejections: tuple[str, ...] = ()
    # Safety-net pass: if every other candidate is unavailable, bypass even last_resort own breaker.
    # Such selections do not acquire a half-open probe (`select()` skips `breaker.allow`).
    bypass_breaker: bool = False
    recovery_checked_at: float | None = None


def clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _translates(spec: ProviderSpec, protocol: str) -> bool:
    """Whether this route needs codec translation between allowed differing protocols."""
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
        # Lifecycle is read-only input: routing asks whether a route is usable and never writes its state.
        # Construct the configured default when omitted, keeping existing caller signatures and tests
        # behaviorally identical to explicitly supplying an instance with default configuration.
        self.lifecycle = lifecycle or Lifecycle(quota, breaker, cfg.control)
        self.policy = ActivationPolicy(
            cfg.control.activation_quantum, cfg.control.fragment_floor
        )
        # Active upstream provider ID, not its spec object: reload replaces objects and the dashboard
        # needs this value. One pointer per process keeps requests from all agents on the same upstream,
        # preserving cache locality.
        # Multiple workers each own a pointer: slightly less stickiness, not incorrect routing.
        # The pointer is shared across aliases; aliases with different candidates (gpt vs go pools)
        # may not recognize each other pointer and merely take the cold path once more.
        self._active_plan: str | None = None
        # Count session channel switches: each switch loses the full old-prefix cache on the new account.
        # A measurable counter avoids relying on impressions of excessive switching;
        # previously the `AffinityStore.rebind()` named-rebind hook had no callers.
        self.rebinds = 0
        # Hard quota-exhaustion block expiry by provider ID, as a seconds timestamp.
        # Written only by `on_error` after excluding capacity shedding (`capacity_shed`) from QUOTA_EXHAUSTED.
        # Purpose: `select()` PAYG admission must distinguish quota blocks from temporary 5xx / capacity-shedding failures;
        # lifecycle reports only `status=cooldown` and its string alone cannot distinguish the causes (see quota_rejection).
        self._quota_bans: dict[str, float] = {}

    # ------------------------------------------------------------------ Selection

    def select(self, req: GatewayRequest, now: float | None = None) -> Decision:
        now = time.time() if now is None else now
        reasons: list[str] = []
        # Skip candidates whose half-open probe is already held by another in-flight request.
        blocked: set[str] = set()

        while True:
            pick = self._pick(req, now, blocked, reasons)
            if pick is None:
                raise NoProviderAvailable(reasons or ["Candidate set is empty"])
            # Acquire the probe only for the route actually selected (see breaker module contract).
            # Candidate evaluation uses read-only can_probe(); this is the sole acquisition point.
            # Acquisition failure must never pass a just-opened route through to the request.
            if not pick.bypass_breaker and not self.breaker.allow(pick.spec.id, now, owner=req):
                blocked.add(pick.spec.id)
                reasons.append(
                    f"{pick.spec.id}: half-open probe already occupied by another in-flight probe"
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
        """Pure selection: choose a route without acquiring probes, binding affinity or changing the active pointer.

        Keep all side effects at `select()` the exit after probe acquisition; when acquisition fails,
        reruns this function, so partial affinity/rebind writes would otherwise replay.
        """
        cands = self.cfg.candidates(req.model_alias)
        # Read the sticky binding once; later `_commit` commits it.
        binding = self.affinity.get(scope_key(req.session_id, req.model_alias), now)
        # Whether this alias has any Plan routes, matching the criterion in engine.handle.
        alias_has_plan = any(spec.is_plan for spec, _ in cands)

        # ── Layer one: sticky. Failed bindings retain switch audit but lose dwell protection.
        # Reselection still passes full admission; if no route works, keep reselect for the next request.
        if binding is not None and binding.failed:
            reasons.append(f"{binding.provider_id}: previous call failed; reselect without dwell protection")
        if binding is not None and not binding.failed:
            for spec, model in cands:
                if (spec.id, model.name) != (binding.provider_id, binding.model) or spec.id in blocked:
                    continue
                # Fallback-tier bindings must not stick while this alias has Plan routes:
                # one temporary upstream failure must not turn the rest of the session into cash spending.
                # Observed locally 2026-10-16: a session sent to DeepSeek PAYG stayed there even after CPA /
                # Go recovered (`headroom=0.83`、`accepts_new_session=true`, with new sessions
                # returning to CPA). Every later request stayed on PAYG for the six-hour sticky TTL;
                # restarting the process was then the only way to release it.
                # Returning to Plan pays one more prefix cache miss, but all subsequent tokens move from
                # cash back to subscription quota. If the alias contains only PAYG routes,
                # (`cc` / `deepseek-flash`), there is nowhere else to go, so retain stickiness:
                # that route is not a fallback in the first place.
                # Rollback: remove the entire following if block.
                if not spec.is_plan and alias_has_plan:
                    reasons.append(
                        f"{spec.id}: fallback tier is not sticky; alias has Plan routes, so reselect from Plan pool"
                    )
                    continue
                sticky_reason = f"sticky:{binding.cache_domain}"
                recovery_checked_at: float | None = None
                # Degraded bindings may recover to earlier members using full role-pool selection,
                # including quota thresholds and healthy/half-open order; quota alone never discards a healthy binding.
                # A binding already on its preferred member does not move merely because a user reordered the pool.
                # Recovery pays a new prefix cache miss; give degraded bindings a minimum dwell calculated
                # from bound_at for the current provider/model. A different provider/model restarts dwell,
                # while old degraded_since retains the audit chain.
                # After dwell, throttle checks of all earlier members by recovery_check_interval_s.
                if binding.degraded and not self.cfg.uses_native_backend(req.model_alias):
                    # 完整原生池由会话粘滞持有后继；旧 HTTP-only 池的恢复调度不变。
                    dwell = max(0.0, self.cfg.control.recovery_min_dwell_s)
                    elapsed = max(0.0, now - binding.bound_at)
                    remaining = dwell - elapsed
                    if remaining > 0.0:
                        # reason must remain ASCII because it enters HTTP headers.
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
                                    f"{spec.id}: degraded sticky binding yields; earlier pool member "
                                    f"{preferred.id} is admissible, so reselect from the pool"
                                )
                                continue
                # Existing sessions use continuation criteria: DRAINING / EXPIRING_SOON still pass.
                # Applying new-session criteria here would repeatedly evict active sessions under quota pressure,
                # repaying the cache cost that stickiness is meant to avoid.
                ok, why = self._admissible(spec, model, req, now, new_session=False)
                if ok:
                    return _Pick(
                        spec, model, sticky_reason, binding, True,
                        recovery_checked_at=recovery_checked_at,
                    )
                reasons.append(f"{spec.id}: sticky binding invalid — {why}")

        # ── Layer two: Plan candidates.
        # Ordinary aliases try tiers in ascending order, with priority/score effective only within a tier.
        # Role pools try ordered alias members, retaining the same _admissible /
        # _pick_plan / breaker admission; order controls which is tried first, never bypasses gates.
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
                    # Pool selection assigns a new session and uses strict criteria.
                    ok, why = self._admissible(spec, model, req, now, new_session=True)
                    if ok:
                        plans.append((spec, model))
                    else:
                        rejection = f"{spec.id}: {why}"
                        reasons.append(rejection)
                        plan_rejections.append(rejection)

                # Half-open routes receive only due probes; healthy routes keep priority for new sessions.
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
                            "Half-open routes do not accept new sessions while healthy routes remain:"
                            + ", ".join(
                                sm[0].id for sm in plans
                                if sm not in healthy and sm not in probing
                            )
                        )
                        plans = healthy + probing

                if plans:
                    # Protocol fit follows magpie keyFit order: same-protocol routes are exact candidates,
                    # while translation routes are backups within the same tier. Otherwise a cheaper translated
                    # route could win on score over byte passthrough and unnecessarily discard vendor-specific
                    # fields such as cache_control and thinking signatures.
                    exact = [sm for sm in plans if not _translates(sm[0], req.protocol)]
                    secondary: list[tuple[ProviderSpec, ModelSpec]] = []
                    if exact and len(exact) != len(plans):
                        secondary = [sm for sm in plans if sm not in exact]
                        plans = exact
                    pick, rejected = self._pick_plan(plans, req, now)
                    if pick is None and secondary:
                        # Try translation only after all exact candidates fail quota-block/score selection.
                        reasons.extend(rejected)
                        plan_rejections.extend(rejected)
                        reasons.append(
                            "No same-protocol candidate selected; trying translation routes:"
                            + ", ".join(sm[0].id for sm in secondary)
                        )
                        pick, rejected = self._pick_plan(secondary, req, now)
                    if pick is not None:
                        spec, model, reason = pick
                        return _Pick(spec, model, reason, binding, False)
                    reasons.extend(rejected)
                    plan_rejections.extend(rejected)

        # Failure removes sticky priority, not the original session continuation rights. Once normal Plan
        # candidates fail, the original binding may still qualify (e.g. DRAINING) and retain its reserved quota.
        # Per-request failed-route exclusions, actual quota, manual disablement and breakers remain in _admissible.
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
                reasons.append(f"{spec.id}: original session route unavailable for reselection — {why}")

        # ── Layer three: fallback. Paid PAYG requires confirmed exhaustion of every Plan route;
        # free routes may handle temporary Plan unavailability without turning transient failure into cash spending.
        # Hard Plan quota gates reject only an official admission threshold, insufficient window balance,
        # or EXHAUSTED lifecycle. DRAINING reserves low quota for existing sessions and never triggers PAYG.
        quota_candidates = [
            why for why in plan_rejections
            # These other categories mean the route is not a candidate for this request, regardless of exhaustion.
            # A blacklist of protocol mismatch alone is insufficient: unsupported translation must also be excluded.
            if "Protocol mismatch" not in why and "Unsupported translation" not in why
        ]
        def quota_rejection(why: str) -> bool:
            if (
                "status=exhausted" in why
                or ("window " in why and "insufficient" in why)
                or "Official usage" in why
            ):
                return True
            provider_id = why.split(":", 1)[0]
            # on_error opens a breaker for actual quota exhaustion, so lifecycle reports `status=cooldown`,
            # a state that cannot distinguish quota from 5xx. Only the quota-block expiry explicitly
            # recorded by on_error proves quota rejection. Never treat every cooldown as exhaustion:
            # a 5xx cooldown must not send a new session to paid fallback.
            if self._quota_bans.get(provider_id, 0.0) > now:
                return True
            return (
                "already failed within this request" in why
                and provider_id in req.quota_exhausted
            )

        quota_exhausted = bool(quota_candidates) and all(
            quota_rejection(why) for why in quota_candidates
        )
        transient_plan_failure = (
            bool(blocked)
            or bool(self.transient_cooldowns(req.model_alias, now))
            or any(
                "already failed within this request" in why
                and why.split(":", 1)[0] not in req.quota_exhausted
                for why in plan_rejections
            )
        )
        # True last resort: `free` is free and can handle temporary failures;
        # `last_resort` costs money and requires all Plan routes genuinely unavailable, not transient per-request or shedding failures.
        # Transient Plan failure never enables paid fallback; let engine rescue/retry instead,
        # avoiding conversion of a one-second upstream concurrency shed into actual cash spending.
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
            reasons.append("PAYG disabled: Plan exhaustion unconfirmed or transient failures remain")
            return None
        if payg_blocked:
            reasons.append("Plan candidates temporarily unavailable; trying fallback tier")

        paygs = []
        for spec, model in cands:
            if spec.is_plan or spec.id in blocked:
                continue
            if payg_blocked and not (spec.is_free or (last_resort_admissible and spec.last_resort)):
                reasons.append(f"{spec.id}: PAYG disabled: Plan exhaustion unconfirmed or transient failures remain")
                continue
            # Paid fallback obeys the spending gate; free channels do not count as spending.
            ok, why = self._admissible(spec, model, req, now, new_session=True)
            if ok:
                paygs.append((spec, model))
            else:
                reasons.append(f"{spec.id}: {why}")

        if paygs:
            # Fallback also tries exact protocol matches before translation.
            exact_payg = [sm for sm in paygs if not _translates(sm[0], req.protocol)]
            if exact_payg and not (
                req.model_alias in ROLE_POOL_ALIASES or self.cfg.is_ordered(req.model_alias)
            ):
                paygs = exact_payg
            if req.model_alias in ROLE_POOL_ALIASES or self.cfg.is_ordered(req.model_alias):
                # Multiple PAYG members in role pools use the first admissible alias member;
                # reaching this point already requires legal fallback conditions. Order never enables PAYG
                # early while Plan remains usable.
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

        # Safety net: only when every other candidate is unavailable, bypass its own breaker once.
        # Observed 2026-10-24: Claude Code depends on this gateway, so a gateway 503 leaves no alternate
        # base_url and ends the session; one more upstream attempt may still succeed or return an actual error.
        # A real upstream response is more informative than rejecting the session at the gateway.
        # This path never changes healthy-request behavior.
        for spec, model in cands:
            if not spec.last_resort or spec.id in blocked:
                continue
            # Only a temporary open breaker can be forced through; await any in-flight half-open probe.
            if self.breaker.state(spec.id, now) != OPEN:
                continue
            # The safety net bypasses only its own breaker; an unavailable free route never bypasses paid admission.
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
        """After acquiring a probe: update active pointer, commit affinity and construct Decision.

        All three operations have side effects and must follow successful probe acquisition, which may fail.
        """
        spec = pick.spec
        # Outbound protocol was validated at admission in _admissible; carry it into Decision so
        # the engine can choose byte passthrough or IR translation.
        out = outbound_for(spec, req.protocol)
        # The channel holding this session is the current upstream. Point new sessions there instead of
        # recomputing the cold path. Set this only for quantified routes: unquantified plans have no quota blocks
        # and making them active would leave the next sticky criterion empty.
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
        """Commit affinity, record and count any session channel switch, then return the final reason.

        A switch means an existing binding moved to another provider/model: only when `binding` is nonempty and
        provider/model changed. A new session (binding None) has no old prefix to lose and is not a switch.

        reason appears in `x-gateway-reason` the response header, so use ASCII only.
        """
        if binding is not None and (binding.provider_id, binding.model) != (spec.id, model.name):
            self.rebinds += 1
            reason = f"rebind-from:{binding.provider_id} {reason}"
        degraded = self._is_degraded_pick(req.model_alias, spec.id, model.name)
        # Never reset a degraded chain timer while it stays degraded; clear it on recovery to non-degraded.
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
        """Binding is not on the first ordered pool member; this does not claim earlier members were available then."""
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
        """Reuse actual selection criteria for recovery checks without acquiring probes or committing affinity."""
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
        """Role-pool Plan selection tries alias members strictly in configured order.

        Only trial order differs from ordinary aliases; each member first passes `_admissible`
        (protocol/capability/lifecycle/breaker/quota/manual disablement), then goes to `_pick_plan`
        (quantified blocks, fragment threshold, score). Try the next member only when the earlier one is unavailable or not worth activating;
        putting a member first never bypasses subscription quota or spending gates.

        Stickiness was handled at layer one: healthy bound sessions hit directly and never enter here.
        """
        plans: list[tuple[ProviderSpec, ModelSpec]] = []
        for spec, model in cands:
            if not spec.is_plan or spec.id in blocked:
                continue
            # Pool selection allocates a new session using strict criteria.
            ok, why = self._admissible(spec, model, req, now, new_session=True)
            if ok:
                plans.append((spec, model))
            else:
                rejection = f"{spec.id}: {why}"
                reasons.append(rejection)
                plan_rejections.append(rejection)

        if not plans:
            return None

        # With healthy routes present, allow only due probes while preserving original pool order;
        # otherwise putting probes permanently behind healthy fallback prevents preferred-route recovery.
        healthy = [sm for sm in plans if self.breaker.state(sm[0].id, now) == CLOSED]
        if healthy and len(healthy) != len(plans):
            probing = [
                sm for sm in plans
                if self.breaker.state(sm[0].id, now) != CLOSED
                and self.breaker.probe_due(sm[0].id, now)
            ]
            reasons.append(
                "Half-open routes do not accept new sessions while healthy routes remain:"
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
        """Select from the Plan pool; return (selected, rejection reasons).

        `plans` Candidates already passed `_admissible`(new-session criteria); this function handles only ordering and thresholds.

        Order:

          1. Sticky: if the active upstream still accepts new sessions, use it without reading other ledgers.
             That is the whole hot path: one member comparison. Score no longer moves an already-sticky pool,
             providing all-day cache hits (11791: Stickiness > Load Balancing).
          2. Cold path: only when active is unavailable, calculate blocks and require at least one full block.
          3. Unquantified plans: routes without quantum configuration have no block ledger, are not fragments and use original scores.
          4. Emergency fragments: consider them only when no full block remains and they meet `fragment_floor` blocks.
          5. If none suffice, select nothing and leave PAYG fallback to its gates.

        Step 3 preceding 4 is a design choice absent from the source reference: 9594 describes full blocks → fragments →
        PAYG because every Plan there has a block ledger. This repository permits plans without quantum,
        whose untouched quota is not a fragment. Placing such a route behind a residual fragment
        would be unjustified. The opposite reading (fragments first) is recorded here for reference.

        Thresholds are policy-layer data (`activation_quantum`); Router does not know whether
        Go uses 20/50/100. New subscriptions require configuration changes only.
        """
        quanted: list[tuple[ProviderSpec, ModelSpec, Allocation]] = []
        plain: list[tuple[ProviderSpec, ModelSpec]] = []

        # ── 1. Sticky: use an available pointer before calculating any quota blocks.
        # Ordering matters: evaluating before this loop reads every candidate window ledger,
        # exactly the work the hot path avoids. Observed evaluate calls fell from 2
        # before pointer inspection to 0 after it.
        if self._active_plan is not None:
            for spec, model in plans:
                if spec.id == self._active_plan:
                    return (spec, model, "plan-sticky-active"), []
            # Active is absent from these candidates (another alias or no longer admissible).
            # Do not clear the pointer: aliases would repeatedly erase each other pointer.
            # Retaining it costs one comparison and the next selection overwrites it.

        for spec, model in plans:
            alloc = self.policy.evaluate(spec, self.quota.snapshots(spec, now))
            if alloc is None:
                plain.append((spec, model))
            else:
                quanted.append((spec, model, alloc))

        if not quanted:
            # No quantified channels: behavior is identical to the pre-activation-policy implementation.
            return self._by_score(plans, req, now), []

        # ── 2. Cold path: full blocks only, ordered lexicographically by block ledger.
        full = [t for t in quanted if t[2].activatable]
        if full:
            spec, model, alloc = max(full, key=lambda t: t[2].key)
            return (
                spec,
                model,
                f"plan-activate blocks={alloc.full_blocks} "
                f"future={alloc.future_blocks} cap={alloc.capacity:.4f}",
            ), []

        # ── 3. Unquantified plans use original score; they are not fragments.
        if plain:
            return self._by_score(plain, req, now), []

        # ── 4. Emergency: fragments must meet a threshold to justify cold startup.
        emerg = [t for t in quanted if t[2].emergency_ok]
        if emerg:
            spec, model, alloc = max(emerg, key=lambda t: t[2].key)
            return (
                spec,
                model,
                f"plan-fragment cap={alloc.capacity:.4f} "
                f"floor={alloc.min_fragment:.4f}",
            ), []

        # ── 5. All fragments below threshold: avoid an immediate second switch and consider gated PAYG.
        return None, [
            f"{spec.id}: quantified quota: fragments only, cap={alloc.capacity:.4f} "
            f"< emergency threshold {alloc.min_fragment:.4f}"
            for spec, _, alloc in quanted
        ]

    def _by_score(
        self,
        plans: list[tuple[ProviderSpec, ModelSpec]],
        req: GatewayRequest,
        now: float,
    ) -> tuple[ProviderSpec, ModelSpec, str]:
        """Original max-score selection. Calculate each score once because it queries every window ledger;
        calculating again for the reason would double cold-path cost needlessly.

        `max` Take the first maximum: precomputing scores and then max selects the same candidate as `max(plans, key=score)`
        before, including earlier-member tie breaking, without recalculation.
        """
        best, best_score = max(
            ((sm, self.score(sm[0], sm[1], req, now)) for sm in plans),
            key=lambda t: t[1],
        )
        return best[0], best[1], f"plan-select score={best_score:.2f}"

    def task_admission(self, spec: ProviderSpec, model: ModelSpec,
                       now: float | None = None) -> tuple[bool, str]:
        """Pre-start availability for a complete task, without quota reservations, probe acquisition or usage prediction.

        Every actual CLI HTTP request still passes full admission. Whole-file tasks are not half-open recovery probes;
        fixed single-target calls retain request-level probing, and closed recovery restores new-task preference.
        """
        now = time.time() if now is None else now
        ok, reason = self.message_admission(spec, model, now)
        if not ok:
            return False, reason
        if self.breaker.state(spec.id, now) != CLOSED:
            return False, "Breaker recovering: complete tasks are not half-open request probes"
        return True, "ok (pre-start availability only; every actual request still requires full admission)"

    def message_admission(self, spec: ProviderSpec, model: ModelSpec,
                          now: float) -> tuple[bool, str]:
        """完整池的单次 Messages 请求只读预检；半开探针仍由 select 选中后独占。"""
        if not spec.is_plan and not spec.is_free:
            return False, "Automatic full-pool selection never enables PAYG; users must explicitly select paid targets"
        if not self.cfg.api_key(spec):
            return False, f"Not configured {spec.api_key_env}"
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
        """Protocol → already failed in this request → capability → lifecycle → breaker → quota.

        Order is fixed: first decide whether a route should be used, then whether it can be used. Protocol goes first because
        an Anthropic-formatted request on an OpenAI route is guaranteed to fail and needs no wasted attempt.

        `new_session` Select the lifecycle predicate (see lifecycle.py):
        - True: allocating a channel to a session (pool selection or fallback), using strict criteria;
        - False: session already uses this channel, so apply continuation criteria.

        This is candidate evaluation: select checks all candidates but ultimately uses only one.
        Only inspect the read-only breaker view `can_probe()`; never call `allow()` ——
        allow(), which acquires the single half-open probe. Taking it during evaluation without returning it leaves an unselected route
        stuck in "breaker half_open"(see breaker module observations). Probe acquisition belongs to
        `select()` after a route is selected.
        """
        # Manual disablement is absolute and first: new sessions, old sticky sessions, free/PAYG,
        # last_resort and breaker-bypassing safety net all pass through this function. Reject here
        # so no routing branch can bypass it. Never fabricate exhaustion or change breaker/binding/
        # quota state; re-enabling returns to the original quota/breaker/tier/spending gates.
        if self.quota.ledger.is_provider_disabled(spec.id):
            return False, "Manually disabled (disabled=true)"
        if spec.id in req.exclude:
            return False, "already failed within this request"
        # Windowless PAYG cannot use can_reserve to block exhausted quota; forced fallback must still await recovery.
        quota_ban_until = self._quota_bans.get(spec.id, 0.0)
        if not spec.is_plan and quota_ban_until > now:
            return False, f"Quota exhausted ({ceil(quota_ban_until - now)}s until next probe)"
        try:
            out = outbound_for(spec, req.protocol)
            if out is None:
                return False, reason_for(spec, req.protocol)
        except ValueError as exc:
            return False, str(exc)
        # Translation must preserve semantic constraints: Anthropic Messages has no response_format;
        # dropping json_schema would turn a required schema into a mere preference.
        if (
            out.translates
            and out.protocol == "anthropic"
            and "structured_output" in req.required_capabilities
        ):
            return False, "Unsupported translation: Anthropic Messages cannot express structured-output constraints"
        missing = req.required_capabilities - model.capabilities
        if missing:
            return False, f"Model {model.name} lacks capabilities {sorted(missing)}"
        gate = (
            self.lifecycle.can_accept_new_session
            if new_session
            else self.lifecycle.can_continue_existing_session
        )
        ok, why = gate(spec, now)
        if not ok:
            return False, why
        if not ignore_breaker and not self.breaker.can_probe(spec.id, now):
            return False, f"Breaker {self.breaker.state(spec.id, now)}"
        ok, why = self.quota.can_reserve(spec, req.estimated_usage, now)
        if not ok:
            return False, why
        return True, "ok"

    # ------------------------------------------------------------------ Scoring

    def pacing_debt(self, spec: ProviderSpec, now: float) -> float:
        """Use-it-or-lose-it pressure: elapsed - consumed.

        Meaningful only for fixed windows whose unused weekly/monthly quota expires. Rolling-window elapsed is always 1,
        which would make every plan appear underused, so exclude it.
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

    # ------------------------------------------------------------------ Feedback

    def _cooldown_cap(self, spec: ProviderSpec, error_class: str | None = None) -> float | None:
        """Breaker cap for live-readout channels; return None for others, retaining 30s→900s backoff.

        Observed 2026-10-28: Google per-model limits span tens of seconds to five minutes, while breaker
        backoff grows 30→60→…→900s, leaving a route with 100% remaining quota blocked for 15 minutes
        and falsely appearing unavailable after switching to Gemini.

        ⭐ `rate_limit` Reduce further to `CAPACITY_SHED_COOLDOWN_S` when the upstream is shedding capacity rather than
        the route being broken. Observed 2026-10-28 20:21: a concurrency burst gave two Gemini routes 429s,
        and opening both breakers for 60–120s left the whole `gemini-cc` alias returning 503 and appearing broken,
        although real inference recovered seconds later. Capacity shedding needs only a brief yield.
        """
        usage = spec.usage
        if usage is None or not usage.live_readout:
            return None
        if error_class in (RATE_LIMIT, CAPACITY_SHED):
            return CAPACITY_SHED_COOLDOWN_S
        return LIVE_READOUT_COOLDOWN_S

    def transient_cooldowns(self, alias: str, now: float | None = None) -> set[str]:
        """Alias candidates still inside a capacity-shedding yield window, not ordinary breaker failures."""
        now = time.time() if now is None else now
        return {
            spec.id for spec, _ in self.cfg.candidates(alias)
            if self.breaker.transiently_open(spec.id, now)
        }

    def capacity_shed(self, spec: ProviderSpec, now: float | None = None) -> bool:
        """Whether this failure is upstream capacity shedding rather than an unavailable route/account.

        Criterion: `_live_readout_contradicts` live quota remains but upstream reports exhaustion.
        Yield briefly and switch/retry for these failures; do not apply account-scale breaker blocks.
        """
        return self._live_readout_contradicts(spec, time.time() if now is None else now)

    def _live_readout_contradicts(self, spec: ProviderSpec, now: float) -> bool:
        """Whether live remaining-quota readings explicitly contradict upstream exhaustion.

        Applies only to channels declaring `usage.live_readout: true` , which means
        this endpoint reads current quota, not a cached previous window. Actual readings can therefore
        contradict a 429.

        All three conditions are required:
          1. Channel declares live readings;
          2. At least one window has a fresh reading (`source == official_api` and is not stale);
          3. All officially observed windows are below their admission threshold and therefore have remaining quota.

        Windows not covered by `usage.window_map` do not participate: the endpoint never supplies their readings.
        Treating them as insufficient evidence silently disables this predicate when configuration has 5h + 7d windows
        but the endpoint reports only 5h (observed in E2E on 2026-10-28:
        `capacity_shed` the predicate stayed False and never recognized shedding).

        Err conservatively: return True only when readings affirm remaining quota, shortening the block.
        Stale readings return False and honor upstream blocking; never treat old values as current.

        Exception: `cpa_antigravity` readings aggregate an account pool (`parse_antigravity_limits`:
        maximum remaining ratio among pool accounts, not availability of the currently sticky account).
        Quota on any account does not prove the route that just returned 429 has quota, so aggregation
        cannot contradict its individual 429. Return False and honor the upstream block (subject to `live_readout` its 600s cap).
        Other `live_readout` channels (such as `usage` / `antigravity_limits`) provide per-endpoint live readings;
        retain the stale / unknown / threshold-reached branches below.
        """
        usage = spec.usage
        if usage is None or not usage.live_readout:
            return False
        # Pool aggregates cannot contradict an individual-route 429: any account having quota would otherwise
        # cause endless retries of the same exhausted account (production incident 2026-11-08 21:04).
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
        # Selection is not successful invocation. Failure revokes sticky protection even below breaker thresholds
        # or when all routes become unavailable; the last failed route is never a healthy dwell point.
        # Request errors / empty text from small output budgets are not provider failures and must not affect other sessions.
        if error_class in RETRYABLE:
            self.affinity.invalidate_provider(spec.id)
        # Live remaining quota plus upstream exhaustion means shedding, not route failure.
        # Yield for 1s without breaker failure, exponential backoff or the long QUOTA_EXHAUSTED block.
        # Otherwise one shed across both Gemini routes could open both provider breakers after three requests each,
        # evict sticky sessions and give users only 503s (observed 2026-10-28 20:21).
        if error_class in (RATE_LIMIT, CAPACITY_SHED, QUOTA_EXHAUSTED) and self.capacity_shed(spec, now):
            # `open_for` Return the half-open probe first, then set a 1s yield without adding failure events.
            self.breaker.open_for_transient(spec.id, CAPACITY_SHED_COOLDOWN_S, now)
            log.warning("Live quota remains; upstream shed %s: yielding %.1fs without provider breaker failure",
                        spec.id, CAPACITY_SHED_COOLDOWN_S)
            return
        self.breaker.record_failure(spec.id, error_class, now,
                                    cap_s=self._cooldown_cap(spec, error_class))
        if error_class == QUOTA_EXHAUSTED:
            # Missing/stale readings or readings at exhaustion threshold cannot be optimistically reclassified as shedding.
            # quota exhausted sets this provider usage to the window limit.
            until = now + (retry_after_s if retry_after_s else 3600.0)
            # Record quota exhaustion in `_quota_bans` only when a real hard block was applied (shedding already returned from
            # the capacity_shed branch above).
            if spec.usage is not None:
                # Official quota channels honor precise Retry-After; the first raw 429 may lack it,
                # so briefly back off while background official quota refresh updates actual 5h / 7d percentages.
                # Never write short fallback into long-lived quota accounting: a post-reset first call starts the next timer.
                secs = retry_after_s
                source = "Retry-After"
                if secs is None:
                    # The first raw 429 may lack Retry-After, but a previous CPA management GET may have
                    # cached the 5h reset-at. Use that absolute reset time, never another five hours from now:
                    # the next timer needs a post-reset call, so blocking to exact reset does not delay it.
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
                        source = "Short fallback (no Retry-After / reset-at)"
                if spec.usage.live_readout:
                    # Retry-After on live-readout channels may contradict real inference:
                    # observed 2026-10-28 19:57 on the same account, `/account-limits` reported both Gemini models
                    #    `isRateLimited=true` with reset +2h, yet actual inference
                    #    `/v1/messages` returned 200 for both. This header is not a precise block; cap backoff at 600s
                    # so the next quota refresh/request can revalidate. A two-hour block would reject working routes.
                    secs = min(secs, QUOTA_BLIND_COOLDOWN_S)
                    source += f"(live-readout Retry-After cap {QUOTA_BLIND_COOLDOWN_S:.0f}s)"
                log.warning(
                    "Quota block %s: %.0fs (error_class=%s source=%s retry_after=%r)",
                    spec.id, secs, error_class, source, retry_after_s,
                )
                self.breaker.open_for(spec.id, secs, now)
                quota_ban_until = now + secs
            elif spec.windows:
                for w in spec.windows:
                    # Record under the ledger key: upstream blocks accounts, not protocol routes, and another protocol route
                    # must not reach the same exhausted quota (see types.ProviderSpec.ledger_key).
                    self.quota.note_exhausted(spec.ledger_key, w.name, until)
                quota_ban_until = until
            else:
                # Even without windows, cool down immediately on confirmed exhaustion and reprobe periodically if reset is unknown.
                secs = QUOTA_BLIND_COOLDOWN_S if retry_after_s is None else retry_after_s
                secs = max(1.0, min(secs, self.breaker.MAX_RETRY_AFTER_S))
                self.breaker.open_for(spec.id, secs, now)
                quota_ban_until = now + secs
            self._quota_bans[spec.id] = quota_ban_until
