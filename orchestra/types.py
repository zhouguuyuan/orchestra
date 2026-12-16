"""Shared data structures: quota windows, provider specifications, requests, and decisions.

Pure dataclasses with no FastAPI or httpx dependency, so tests can construct them directly.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from typing import Literal

Billing = Literal["plan", "payg", "free"]
WindowMode = Literal["rolling", "fixed"]
PaygMode = Literal["availability_first", "cost_first"]


def parse_token_count(value: object) -> int:
    """上游 token 计数只接受非负整数；非法读数由调用方保留为未知。"""
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError("Token count cannot be a boolean")
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Token count is not a finite integer") from exc
    if count < 0 or (isinstance(value, float) and value != count):
        raise ValueError("Token count must be a nonnegative integer")
    return count


def parse_moment(raw: object) -> float | None:
    """Convert ISO 8601 timestamps or epoch seconds to epoch seconds.

    Handle "Z" explicitly rather than relying on `datetime.fromisoformat`:
    this project supports Python >= 3.10, but `fromisoformat` accepts a trailing "Z"
    only from 3.11 onward. A value such as `2026-11-01T00:00:00Z` works on
    the development host's 3.14 but would otherwise fail on a user's 3.10.
    Interpret timestamps without a timezone in the local timezone.

    This is the single timestamp parser: expiry appears in both provider and account-pool
    configuration. Separate parsers could interpret the same `expires_at` differently,
    particularly when a "Z" suffix or timezone offset is present.

    :raises ValueError: The value is not a recognized timestamp literal.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("Boolean values are not timestamps")
    if isinstance(raw, (int, float)):
        try:
            moment = float(raw)
        except OverflowError as exc:
            raise ValueError("Timestamp must be finite epoch seconds") from exc
        if not isfinite(moment):
            raise ValueError("Timestamp must be finite epoch seconds")
        return moment
    text = str(raw).strip()
    if not text or text.lower() in ("none", "null"):
        return None
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text).timestamp()


# --------------------------------------------------------------------------- Configuration

@dataclass(frozen=True)
class WindowSpec:
    """One quota window.

    mode:
      rolling -- a sliding window of `seconds` (for example, a 5h session window)
      fixed   -- a window aligned to a calendar period (such as Monday-start 7d or month-start 30d)
    """

    name: str
    seconds: int
    limit: float
    mode: WindowMode = "rolling"

    def __post_init__(self) -> None:
        if not isfinite(self.limit) or self.limit <= 0:
            raise ValueError(f"window {self.name}: limit must be finite and positive, got {self.limit}")
        if not isfinite(self.seconds) or self.seconds <= 0:
            raise ValueError(f"window {self.name}: seconds must be finite and positive, got {self.seconds}")


@dataclass(frozen=True)
class ModelSpec:
    """A routable model and its capabilities; filter capabilities before routing to avoid silent downgrades."""

    name: str
    capabilities: frozenset[str] = frozenset()
    context: int = 0


@dataclass(frozen=True)
class MeterSpec:
    """Weights for converting tokens to quota units.

    Defaults follow official billing ratios: cached reads ~0.1x, cached writes ~1.25x.
    """

    input: float = 1.0
    output: float = 1.0
    cache_read: float = 0.1
    cache_write: float = 1.25

    def amount(self, usage: "Usage") -> float:
        return (
            usage.input_tokens * self.input
            + usage.output_tokens * self.output
            + usage.cache_read_tokens * self.cache_read
            + usage.cache_write_tokens * self.cache_write
        )

    def quote(self, tokens: float) -> float:
        """Convert estimated tokens to the same quota units as amount().

        Settlement records quota units (USD when actual prices are configured),
        whereas admission receives an `estimated_usage` token count from the engine
        (chars/4 + max_tokens). The conversion keeps these units consistent.
        Comparing tokens directly to money would make any channel priced below 1 per token
        appear unavailable: hundreds of tokens would always exceed a single-digit USD limit,
        and routing could silently fall through without reporting the unit mismatch.

        Use max(input, output): the estimate combines prompt and completion tokens,
        so their proportions cannot be recovered (`inspect` returns est_in + est_out).
        The larger rate can only overestimate usage, stopping early rather than overspending,
        which matches inspect's conservative estimate. With the default meter
        (input=output=1), this is an identity conversion, preserving unpriced behavior.
        """
        return tokens * max(self.input, self.output)


@dataclass(frozen=True)
class PaygLimits:
    """Spending controls for the final fallback tier.

    The default `availability_first` mode treats both soft and hard limits as alerts,
    not request rejections. This keeps the fallback available when every Plan is unavailable.
    `cost_first` is an explicit alternative for deployments that prefer stopping
    to exceeding the spending cap; it is not the default.

    Both limits accumulate over the local calendar day, in the channel meter's units:
    USD when actual prices are configured.
    """

    daily_soft_limit_usd: float | None = None
    daily_hard_limit_usd: float | None = None
    mode: PaygMode = "availability_first"

    def __post_init__(self) -> None:
        for name in ("daily_soft_limit_usd", "daily_hard_limit_usd"):
            value = getattr(self, name)
            if value is not None and (not isfinite(value) or value < 0):
                raise ValueError(f"payg.{name} must be finite and nonnegative, or None")

    def blocks(self, spend_today: float) -> tuple[bool, str]:
        """Whether the hard limit rejects admission; soft limits only alert and never reject."""
        if self.mode != "cost_first" or self.daily_hard_limit_usd is None:
            return False, "ok"
        if spend_today >= self.daily_hard_limit_usd:
            # Use .6g: actual per-call amounts around 1e-5 to 1e-3 would print as 0.0 in fixed-point format.
            return True, (
                f"PAYG daily spend ${spend_today:.6g} >= hard limit "
                f"${self.daily_hard_limit_usd:.6g} (mode=cost_first)"
            )
        return False, "ok"


@dataclass(frozen=True)
class ControlConfig:
    """Control-plane settings for Plan lifecycle and notifications, all with defaults.

    Two defaults deliberately change previous behavior:
    `drain_headroom=0.10`: Plans below 10% quota stop accepting new sessions, but existing sessions continue.
    `recovery_min_dwell_s=300.0`: a downgraded ordered-pool binding stays for at least five minutes
    before considering recovery, avoiding a wasted prefix-cache miss during transient recovery.
    Set each value to 0 to restore its previous behavior.
    """

    drain_headroom: float = 0.10
    # Hysteresis: new sessions resume above recover. Must be >= drain, or DRAINING cannot recover.
    recover_headroom: float = 0.20
    expiring_soon_s: float = 86400.0
    # Alert when fewer than this many Plans are available.
    pool_capacity_low: int = 2
    tick_s: float = 60.0
    # Warning lead time for a predicted pool-capacity shortfall.
    forecast_horizon_s: float = 259200.0
    # Expiry warning bands in seconds: 7d / 3d / 24h / 1h, each sent once.
    expiry_warn_s: tuple[float, ...] = (604800.0, 259200.0, 86400.0, 3600.0)
    # Quantized activation (see policy.py): switching to a new Plan requires one full quota block.
    # 0.0 disables it by default and restores score-only selection, preserving existing configuration behavior.
    # A provider can override this with its identically named field (Go uses 0.20).
    activation_quantum: float = 0.0
    # Emergency tier: fragments must reach floor*quantum to justify a cold cache when no full block is available.
    fragment_floor: float = 0.5
    # With official readings, new-session admission uses upstream percent and considers quota exhausted only at 100%.
    # Estimated or rounded usage can reach 95% early; a 95% threshold would reject accounts with quota remaining.
    # Upstream 429/402 responses provide the final exhaustion confirmation.
    admit_max_percent: float = 100.0
    # Official reading freshness in seconds. Expiry marks readings stale; values and admission remain unchanged here.
    official_stale_s: float = 1800.0
    # Official quota refresh interval in seconds. Five minutes: /v1/usage reads account state without using inference quota.
    # More frequent polling is unnecessary: local-ledger estimates at confidence 0.6 no longer govern admission
    # once official readings are available, and a ten-minute-old percent usually differs by only a few points.
    official_refresh_s: float = 300.0
    # Minimum ordered-pool dwell time before considering recovery, in seconds from the current provider/model binding.
    # Reset on an actual tier switch; a failed current tier bypasses this delay. 0 considers recovery immediately.
    recovery_min_dwell_s: float = 300.0
    # Recovery-check interval after minimum dwell, in seconds; 0 checks whenever eligible.
    recovery_check_interval_s: float = 60.0
    payg: PaygLimits = field(default_factory=PaygLimits)
    notify_desktop: bool = False
    notify_telegram: bool = False
    telegram_token_env: str = "LLM_GATEWAY_TELEGRAM_BOT_TOKEN"
    telegram_chat_id_env: str = "LLM_GATEWAY_TELEGRAM_CHAT_ID"
    # Telegram is external: local egress on this host requires a proxy because direct access fails.
    # Use an explicit address rather than depending on inherited environment variables.
    notify_proxy: str | None = None


@dataclass(frozen=True)
class UsageEndpointSpec:
    """A provider's official quota endpoint declaration (see quota/official.py).

    Window names vary by upstream: OpenCode Go uses rolling/weekly/monthly,
    while this project uses 5h/7d/30d. Mapping between the two is provider-specific
    configuration knowledge. Omitting this section keeps local-ledger-only behavior,
    following the same backward-compatible opt-in rule as `activation_quantum`.
    """

    path: str = "/v1/usage"
    auth: str = "bearer"          # bearer | x-api-key | webui-password
    format: str = "usage"         # usage | cpa_management | antigravity_limits | cpa_antigravity
    auth_file: str | None = None   # Management API key file, only for cpa_management.
    # Environment variable containing credentials; None uses the provider's api_key_env.
    # Quota and inference endpoints may require different credentials: the Antigravity proxy's
    # /v1/messages accepts API_KEY, while /account-limits accepts WEBUI_PASSWORD.
    auth_env: str | None = None
    # This endpoint reports live remaining quota. If quota remains, an upstream exhaustion message may reflect capacity shedding.
    # Observed on the local Antigravity proxy (2026-10-28): Google's capacity 429, "Resource has been
    # exhausted (e.g. check quota)", was translated to "You have exhausted your capacity on ...
    # Quota will reset after 2h0m0s." Even modelRateLimits.isRateLimited once cached
    # a +2h reset while real inference returned 200. Use only limits[].remainingFraction
    # for admission. Classify capacity false positives as RATE_LIMIT, yield for 1s, and do not increment provider breaker failures.
    # Do not restore a 2h cooldown here: concurrent errors would trip every model leg and cause 503 responses.
    live_readout: bool = False
    # Upstream window name -> WindowSpec.name in this project.
    window_map: dict[str, str] = field(default_factory=dict)
    # Mark official readings stale after this many seconds; None uses QuotaManager's default.
    stale_after_s: float | None = None

    def mapped(self, upstream_name: str) -> str | None:
        """Map an upstream window name to a local name; discard unmapped names.
        Never silently map by identical name: upstream additions would be harder to diagnose than explicit omissions."""
        return self.window_map.get(upstream_name)


@dataclass(frozen=True)
class DiscoverySpec:
    """Declare account mirroring from the CPA management API (see cpa_accounts.py).

    `provider` matches files[].provider; `model` filters each account's excluded_models.
    When omitted, use the group's sole model; groups with several models skip model filtering.
    """

    provider: str
    model: str | None = None


@dataclass(frozen=True)
class CliproxySpec:
    """CPA routing declaration: one group shares a prefix-to-auth-filename mapping.

    `accounts` is the sole manual mapping source. Prefixes are not quota-ledger keys
    and are not copied into usage. A group represents one upstream account pool
    (for example, Gemini and Opus share a Google group); all providers in a group must use the same mapping.

    With `discover`, the CPA management API's auth-files are mirrored in both directions:
    new accounts are added; removed or disabled accounts are removed. Manual accounts supplement
    discovery only while their files exist and are enabled. See orchestra/cpa_accounts.py.
    """

    group: str
    # Nonempty, safe single-segment prefix -> CPA auth filename (basename only, no directory).
    accounts: dict[str, str]
    discover: "DiscoverySpec | None" = None

    @property
    def discovers_codex(self) -> bool:
        return self.discover is not None and self.discover.provider.casefold() == "codex"


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    adapter: str
    base_url: str
    api_key_env: str
    cache_domain: str
    # Inline key created by account-pool expansion (see pool.py); None uses api_key_env.
    # Configuration cannot set this field (_parse_provider does not read it); config stores variable names only.
    # Only pool.build_variants fills it, after the key has been stored outside the repo in a 0600 file.
    api_key: str | None = None
    # Quota-ledger primary key; empty uses id (see ledger_key).
    # Pool expansion sets the account slug: one account can have multiple protocol legs,
    # such as OpenAI /v1/chat/completions and Anthropic /v1/messages, sharing the same
    # upstream quota. Both legs must use one ledger or each will underestimate total usage.
    # Observed: account opencode-go2 recorded 0.2566 on its Anthropic leg and 0.0000 on its OpenAI leg,
    # while actual usage was the sum of both legs.
    # This affects accounting only: stickiness, breakers, exclusions, and selection still use id to identify the leg.
    quota_key: str = ""
    billing: Billing = "plan"
    # Routing rank: positive integers, smaller first; priority and score compare candidates only within a rank.
    tier: int = 99
    # Final-resort leg: it remains eligible when every Plan candidate is unavailable for any reason,
    # including temporary cooldowns or unconfirmed exhaustion. False by default, retaining the
    # guard that prevents paid PAYG use until Plan exhaustion is confirmed.
    # This relaxes routing admission only, not spending controls: PAYG daily caps, accounting,
    # and fallback alerts still apply. It must not be treated as free usage.
    last_resort: bool = False
    priority: int = 0
    timeout_s: float = 600.0
    models: dict[str, ModelSpec] = field(default_factory=dict)
    windows: tuple[WindowSpec, ...] = ()
    meter: MeterSpec = field(default_factory=MeterSpec)
    # Probe request default: at most 1024 tokens; inference passes only with a visible response.
    probe_model: str | None = None
    # Provider-specific egress proxy. On the same host, OpenAI required a proxy while domestic
    # providers and local mock upstreams required direct connections. A global switch cannot serve both,
    # so this is per-provider. None uses settings.proxy, or direct access if that is also unset.
    proxy: str | None = None
    # Subscription expiry in epoch seconds; None excludes it from lifecycle decisions.
    # During pool expansion, each account can override the template expiry (see pool.build_variants).
    # Accounts can expire on different dates; inherit the template only when no better information is available.
    expires_at: float | None = None
    # Provider activation quantum (see policy.py), in the same units as window limits:
    # 0.20 is one fifth of the largest full window. None uses the global control value.
    # When both are 0, this provider uses score-only selection without quantized scheduling.
    activation_quantum: float | None = None
    # Emergency tier: fragments must reach floor*quantum to justify a cold cache when no full block is available.
    fragment_floor: float | None = None
    # Additional outbound headers required by this provider. Substitute {session_id} with the current session ID.
    # OpenCode Go requires x-opencode-session per session and otherwise returns 400 MissingSessionID;
    # the upstream uses it for routing and prompt-cache optimization.
    # Protocol-required headers only: never credentials. Keys always use api_key_env.
    headers: dict[str, str] = field(default_factory=dict)
    # Whether an Anthropic-compatible upstream accepts inline-tools-2026-09-15
    # tool_addition.tool_definition content blocks. Otherwise the adapter lifts inline definitions
    # into top-level tools for this request and reduces the message block to tool_reference.
    supports_inline_tool_additions: bool = True
    # Whether the Anthropic-compatible upstream requires the previous assistant's thinking to be sent back.
    # With thinking enabled, a final assistant tool_use turn without a thinking block causes
    # DeepSeek's /anthropic endpoint to return 400 (observed 2026-10-29; see
    # providers/anthropic.py::repair_thinking_history). When True, the adapter adds an empty
    # thinking placeholder only to that missing turn; it never fabricates reasoning content.
    thinking_echo_required: bool = False
    # Official quota endpoint (see quota/official.py); None disables official collection for this provider.
    usage: "UsageEndpointSpec | None" = None
    # Optional CPA routing declaration (see config._parse_cliproxy); None preserves behavior without CPA outbound routing.
    cliproxy: "CliproxySpec | None" = None
    # Native protocol endpoints sharing the same key and quota, mapped by protocol name to base_url.
    # This avoids defining two providers for an account's two endpoints, as happened with
    # the old cliproxy_codex / cliproxy_codex_anthropic split.
    # Empty preserves the previous single-adapter protocol behavior.
    protocols: dict[str, str] = field(default_factory=dict)
    # Allow translating requests from other protocols to the adapter protocol via core.ir and codec.
    # False by default to preserve existing routing decisions; enable explicitly to add these candidates.
    translate: bool = False

    @property
    def is_plan(self) -> bool:
        return self.billing == "plan"

    @property
    def is_free(self) -> bool:
        return self.billing == "free"

    @property
    def ledger_key(self) -> str:
        """Quota-ledger primary key: quota_key when set (account slug after pool expansion),
        otherwise id (a single-leg provider has one quota allocation).

        Only QuotaManager should use this for ledger reads/writes; it is not the provider's routing identity.
        """
        return self.quota_key or self.id


# --------------------------------------------------------------------------- Runtime

@dataclass
class Usage:
    """Actual usage from an upstream call, with fields matching official usage semantics."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )


@dataclass(frozen=True)
class QuotaSnapshot:
    """One provider window's reading at a given time.

    Source and confidence are required: official APIs report precise values while the local ledger
    reports estimates; the two must not be reduced to an unqualified remaining value.
    """

    provider: str
    window: str
    limit: float
    used: float
    # None means this window currently has no reset point, only for rolling windows with no charges.
    # Rolling resets derive from the earliest charge in the window; without a charge, no reset exists.
    # Using 0 or now would falsely make the window look as though it resets immediately.
    reset_at: float | None
    source: str
    confidence: float
    # Preserve the upstream percent in official readings. Used is derived from the configured limit
    # as used = percent/100 * limit. Reconciliation with upstream must compare official_percent,
    # never infer it from used/limit, which would reintroduce a manually configured constant.
    # Observed on the same charges: official weekly/monthly were 29%/86%, while local
    # values were 98.6%/49.3%, pointing in opposite directions; reverse inference is invalid.
    official_percent: float | None = None
    # Collection time of the official reading, in the local clock; None means this is not an official reading.
    fetched_at: float | None = None
    # Stale official readings remain visible but do not govern admission (see QuotaManager.can_reserve).
    stale: bool = False

    @property
    def remaining(self) -> float:
        return max(0.0, self.limit - self.used)

    @property
    def headroom(self) -> float:
        return self.remaining / self.limit if self.limit else 0.0

    @property
    def used_fraction(self) -> float:
        return min(1.0, self.used / self.limit) if self.limit else 1.0


@dataclass
class RequestDiagnostics:
    """Send facts for the entire client request, not only the current CPA leg.

    Shared across replacements, account switches, and provider switches; reset only for a new client request.
    Entering the HTTP-send boundary counts as an attempt, including connection failures; diagnostic only, not a control input.
    """

    upstream_attempted: bool = False


@dataclass(frozen=True)
class GatewayRequest:
    """Gateway-facing request view, independent of the upstream protocol."""

    model_alias: str
    session_id: str
    required_capabilities: frozenset[str] = frozenset()
    estimated_usage: float = 0.0
    stream: bool = False
    cache_domain_hint: str | None = None
    protocol: str = "openai"
    # Inbound query string without '?'; pass it through unchanged to the upstream.
    # This is required for beta features: for example, a client sends
    # POST /v1/messages?beta=true. Adapters that only concatenate base_url + path
    # silently lose the query (observed 2026-10-07: no code read request.url.query),
    # making a feature disappear rather than returning an error.
    query: str = ""
    # Providers that already failed within this request; avoid them on retry.
    exclude: frozenset[str] = frozenset()
    # Plans whose upstream explicitly reported quota exhaustion during this request. Unlike transient 5xx,
    # authentication, or configuration failures, this allows checking remaining Plans, then PAYG once all Plans are exhausted.
    quota_exhausted: frozenset[str] = frozenset()
    # Gateway-generated uuid4 hex for one client request; shared across retries to correlate
    # the client request with upstream attempts. Never accept a client-provided value here.
    request_id: str = ""
    # Optional AgentOS attribution (project/mission/task/run/role), for audit only.
    # It grants no authorization and does not affect routing; the HTTP entry validates its safe character set first.
    request_context: dict[str, str] = field(default_factory=dict)
    # Set by the engine at the send boundary, never taken from the HTTP body or headers.
    diagnostics: RequestDiagnostics = field(
        default_factory=RequestDiagnostics, compare=False, repr=False,
    )
    # 仅当前请求的 CPA 缓存身份，不用于账号粘滞、归因或日志。
    claude_cache_headers: tuple[tuple[str, str], ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True)
class Decision:
    """Routing decision; reason must explain why a switch occurred for observability."""

    provider: ProviderSpec
    model: str
    reason: str
    stuck_to_session: bool = False
    # When choosing a PAYG leg, preserve each Plan leg's rejection reason from router._Pick.
    # Empty for a Plan selection, whose explanation is already in reason.
    plan_rejections: tuple[str, ...] = ()
    # Outbound protocol; None preserves the inbound protocol. When different, the engine converts through IR.
    protocol: str | None = None
    # Native base_url for this outbound protocol when declared by provider.protocols; None uses spec.base_url.
    base_url: str | None = None
