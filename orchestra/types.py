"""共享数据结构：额度窗口、Provider 规格、请求与决策。

全部为纯数据类，不依赖 FastAPI / httpx，方便单测直接构造。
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
        raise ValueError("token 计数不能是布尔值")
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("token 计数不是有限整数") from exc
    if count < 0 or (isinstance(value, float) and value != count):
        raise ValueError("token 计数须为非负整数")
    return count


def parse_moment(raw: object) -> float | None:
    """ISO 8601 / epoch 秒 → epoch 秒。

    ⚠️ "Z" 是**手写**处理的，不指望 `datetime.fromisoformat` 认它：本仓
    `requires-python >= 3.10`，而 `fromisoformat` 要到 3.11 才接受
    `2026-11-01T00:00:00Z`。在开发机的 3.14 上它恰好能跑 ⇒ 这个洞只会在
    别人的 3.10 上炸，正是最该现在堵掉的那一类。
    没写时区 ⇒ 按本机时区解释（用户写的是他手表上的时间）。

    ⛔ 这一份解析是**唯一**的一份：到期时刻在 provider 与账号池两处都会出现，
    两处各写一个解析器 ⇒ 同一个 `expires_at` 会有两种解释，而差异只在
    带 "Z" 或带时区偏移时显形。

    :raises ValueError: 不是可识别的时间字面量
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("不能是布尔值")
    if isinstance(raw, (int, float)):
        try:
            moment = float(raw)
        except OverflowError as exc:
            raise ValueError("时刻必须是有限 epoch 秒") from exc
        if not isfinite(moment):
            raise ValueError("时刻必须是有限 epoch 秒")
        return moment
    text = str(raw).strip()
    if not text or text.lower() in ("none", "null"):
        return None
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text).timestamp()


# --------------------------------------------------------------------------- 配置侧

@dataclass(frozen=True)
class WindowSpec:
    """一个额度窗口。

    mode:
      rolling —— 任意长 seconds 的滑动窗（如 Claude 的 5h 会话窗）
      fixed   —— 对齐自然周期的定窗（如周一开始的 7d、每月 1 号的 30d）
    """

    name: str
    seconds: int
    limit: float
    mode: WindowMode = "rolling"

    def __post_init__(self) -> None:
        if not isfinite(self.limit) or self.limit <= 0:
            raise ValueError(f"window {self.name}: limit 必须是有限正数，实得 {self.limit}")
        if not isfinite(self.seconds) or self.seconds <= 0:
            raise ValueError(f"window {self.name}: seconds 必须是有限正数，实得 {self.seconds}")


@dataclass(frozen=True)
class ModelSpec:
    """一个可路由的模型及其能力。能力用于**先过滤再路由**，避免静默降级。"""

    name: str
    capabilities: frozenset[str] = frozenset()
    context: int = 0


@dataclass(frozen=True)
class MeterSpec:
    """把 token 折算成「额度单位」的权重。

    默认值取官方计费口径：缓存读 ~0.1x、缓存写 ~1.25x。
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
        """把**预估 token 数**折成和 amount() 相同的额度单位。

        必须有这一步，否则单位会在渠道边界上拧掉：结算按 amount() 记的是
        「额度单位」（配了真实单价时就是美元），而 admission 拿到的
        `estimated_usage` 是引擎算出来的 token 数（chars/4 + max_tokens）。
        两者直接比大小 ⇒ 任何单价低于 1 的渠道（现实里全部），
        `need=几百 token` 永远大过 `limit=个位数美元` ⇒ **该渠道恒不可用**，
        请求被静默降级到兜底档。这个失效是静默的：路由只是不选它，不报错。

        换算率取 max(input, output)：预估里 prompt 和 completion 是加在一起的，
        拆不出比例（`inspect` 返回的是 est_in + est_out）。取较大者 ⇒ 只会
        高估，即**只会提前收手，不会超发**。与 inspect 自己的口径一致
        （「宁可高估」）。默认 meter（input=output=1）下是恒等变换 ⇒
        没有配单价的配置行为逐位不变。
        """
        return tokens * max(self.input, self.output)


@dataclass(frozen=True)
class PaygLimits:
    """兜底档的钱闸。

    ⛔ 默认 `availability_first`：软/硬上限**都只产生告警，不拒绝请求**。
    这与本仓的取向一致 —— 兜底档存在的全部意义就是「Plan 全挂了也别停」，
    一个默认会拒绝的闸等于把兜底自己废掉。`cost_first` 是可选项：选它的人
    明确表达了「宁可停机也不超支」，那是另一个取舍，不是默认。

    两个上限都是**当日**（本地日界）累计，单位是渠道 meter 的单位 ——
    配了真实单价时就是美元。
    """

    daily_soft_limit_usd: float | None = None
    daily_hard_limit_usd: float | None = None
    mode: PaygMode = "availability_first"

    def __post_init__(self) -> None:
        for name in ("daily_soft_limit_usd", "daily_hard_limit_usd"):
            value = getattr(self, name)
            if value is not None and (not isfinite(value) or value < 0):
                raise ValueError(f"payg.{name} 必须是有限非负数或 None")

    def blocks(self, spend_today: float) -> tuple[bool, str]:
        """硬上限是否**拒绝**放行。软上限永远不拒绝（只告警）。"""
        if self.mode != "cost_first" or self.daily_hard_limit_usd is None:
            return False, "ok"
        if spend_today >= self.daily_hard_limit_usd:
            # 金额一律用 .6g：一次真实调用是 1e-5~1e-3 量级，定点格式会印成 0.0
            return True, (
                f"PAYG 当日消费 ${spend_today:.6g} ≥ 硬上限 "
                f"${self.daily_hard_limit_usd:.6g}（mode=cost_first）"
            )
        return False, "ok"


@dataclass(frozen=True)
class ControlConfig:
    """控制面（Plan 生命周期 + 通知）的全部旋钮。都有默认值。

    ⚠️ 两处默认值**改变**了既有行为，且都是刻意的：
    `drain_headroom=0.10` ⇒ 额度低于 10% 的 Plan **不再接新会话**（老会话照跑）；
    `recovery_min_dwell_s=300.0` ⇒ 有序池的降级绑定至少粘滞 5 分钟才考察回切，
    避免首选短暂恢复又抖动时白付一次 prefix cache miss。
    要分别退回旧行为，把它们设成 0。
    """

    drain_headroom: float = 0.10
    # 滞回：回到 recover 之上才恢复接新会话。必须 ≥ drain，否则 DRAINING 是死状态
    recover_headroom: float = 0.20
    expiring_soon_s: float = 86400.0
    # 可用 Plan 少于这个数就报「池容量不足」
    pool_capacity_low: int = 2
    tick_s: float = 60.0
    # 预测到「池子撑不住」的提前量
    forecast_horizon_s: float = 259200.0
    # 到期预警档（秒）：7d / 3d / 24h / 1h，每档只发一次
    expiry_warn_s: tuple[float, ...] = (604800.0, 259200.0, 86400.0, 3600.0)
    # 量化激活（见 policy.py）：切进一个新 Plan 至少要凑够「一个完整额度块」。
    # 0.0 = **关闭**（默认）⇒ 退回纯 score 选人，既有配置逐位不变。
    # 单个 provider 可以用同名的 provider 级字段覆盖（Go 是 0.20）。
    activation_quantum: float = 0.0
    # 应急档：一块都凑不齐时，碎片至少要有 floor×quantum 才值得为它冷启动一次缓存
    fragment_floor: float = 0.5
    # 官方读数在场时，**新会话准入**看上游自己的 percent；只在 100% 时视为耗尽。
    # usage percent 的估算/取整可能提前到 95%，由此设 95% 会把仍有额度的账号全挡掉。
    # 最终耗尽由上游 429/402 确认。
    admit_max_percent: float = 100.0
    # 官方读数的保鲜期（秒）。超期只标 stale，数值与准入都照旧。
    official_stale_s: float = 1800.0
    # 官方额度刷新周期（秒）。5 分钟：`/v1/usage` 是纯账户态读取、不耗额度，
    # 但也没必要更密 —— 本地账本那 0.6 置信度的数不再参与准入，官方一旦到位，
    # 十分钟前的 percent 与此刻的差别只在个位数百分点量级。
    official_refresh_s: float = 300.0
    # 有序池当前级至少粘滞多久才考察回切（秒）。从本次 provider/model
    # 绑定起算，实际换级后重计；当前级故障不受此限制。0 = 立即考察。
    recovery_min_dwell_s: float = 300.0
    # 最小粘滞满足后，按此间隔考察回切（秒）；0 = 每次可检查时都考察。
    recovery_check_interval_s: float = 60.0
    payg: PaygLimits = field(default_factory=PaygLimits)
    notify_desktop: bool = False
    notify_telegram: bool = False
    telegram_token_env: str = "LLM_GATEWAY_TELEGRAM_BOT_TOKEN"
    telegram_chat_id_env: str = "LLM_GATEWAY_TELEGRAM_CHAT_ID"
    # Telegram 是外网站点：本机所有出网都必须走代理（直连不通），
    # 所以它不能靠环境变量碰运气，必须是显式的一个地址。
    notify_proxy: str | None = None


@dataclass(frozen=True)
class UsageEndpointSpec:
    """渠道的**官方额度端点**声明（见 quota/official.py）。

    为什么是配置而不是写死：上游窗口名各家不同（OpenCode Go 是
    rolling/weekly/monthly，本仓窗口叫 5h/7d/30d），而「哪个上游窗口对应哪个本仓
    窗口」是**渠道知识**，属于配置。没写这一段 ⇒ 该渠道完全按旧行为（纯本地账本），
    与 `activation_quantum` 同一条「缺省即旧行为」的纪律。
    """

    path: str = "/v1/usage"
    auth: str = "bearer"          # bearer | x-api-key | webui-password
    format: str = "usage"         # usage | cpa_management | antigravity_limits | cpa_antigravity
    auth_file: str | None = None   # Management API 专用密钥文件（仅 cpa_management）
    # 凭据取自哪个环境变量。None ⇒ 用渠道自己的 `api_key_env`。
    # 有它是因为**额度端点的凭据可能与推理端点不是同一把**：Antigravity 代理的
    # `/v1/messages` 认 `API_KEY`，而 `/account-limits` 认 `WEBUI_PASSWORD`。
    auth_env: str | None = None
    # 这个端点是**实时余量读数**：它显示还有余量时，上游那句「额度耗尽」可能是容量削峰。
    # 实测（2026-10-28，本机 Antigravity 代理）把 Google 的容量 429（"Resource has been
    # exhausted (e.g. check quota)"）翻译成 "You have exhausted your capacity on …
    # Quota will reset after 2h0m0s."。`modelRateLimits.isRateLimited` 缓存标志甚至
    # 曾报 +2h，但真实推理同一时刻仍是 200，因此只用 `limits[].remainingFraction`
    # 判准入；容量误报改成 RATE_LIMIT，1s 让路且不计 provider breaker failure。
    # ⛔ 别在这里恢复 2h cooldown：连续并发错误会把所有模型腿一起熔断成 503。
    live_readout: bool = False
    # 上游窗口名 -> 本仓 WindowSpec.name
    window_map: dict[str, str] = field(default_factory=dict)
    # 官方读数超过这么久没刷新就算 stale（秒）。None ⇒ 用 QuotaManager 的默认值。
    stale_after_s: float | None = None

    def mapped(self, upstream_name: str) -> str | None:
        """上游窗口名 → 本仓窗口名。⛔ 未映射的一律丢弃，不做同名兜底 ——
        上游加一个新窗口时，「悄悄按同名塞进本仓窗口」比丢掉更难查。"""
        return self.window_map.get(upstream_name)


@dataclass(frozen=True)
class DiscoverySpec:
    """从 CPA 管理接口镜像账号的声明（见 cpa_accounts.py）。

    ``provider`` 匹配管理接口 ``files[].provider``；``model`` 用于按账号的
    ``excluded_models`` 过滤（缺省时取该 group 内唯一模型，多个模型则不按模型过滤）。
    """

    provider: str
    model: str | None = None


@dataclass(frozen=True)
class CliproxySpec:
    """CPA 路由声明：一个组内共享一组 prefix → CPA 认证文件名的映射。

    ⛔ `accounts` 是手工层的**唯一来源**：prefix 不是额度账本键，也不复制到
    usage 里。组代表同一份上游账户池（例如 Gemini 与 Opus 共享同一个 Google 组），
    同组各 provider 的映射必须一致。

    `discover` 非空时，运行期以 CPA 管理接口的 auth-files 为准做**双向镜像**：
    新增账号加入、删除/禁用账号移除；手工 `accounts` 只在文件仍存在且未禁用时
    作为补充生效。见 `orchestra/cpa_accounts.py`。
    """

    group: str
    # prefix（非空安全单段）-> CPA 认证文件名（basename，不含目录）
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
    # 账号池展开出来的**内联 key**（见 pool.py）。默认 None ⇒ 走 api_key_env。
    # 配置文件**写不出**这个字段（`_parse_provider` 不读它）：配置里永远只有变量名。
    # 它只被 pool.build_variants 填，且填的时候 key 已经在仓库外的 0600 文件里了。
    api_key: str | None = None
    # **额度账本的主键**（默认空 ⇒ 退回 `id`，见 `ledger_key`）。
    # 池展开时填**账号 slug**：同一个账号可能有多条协议腿（openai 的
    # `/v1/chat/completions` 与 anthropic 的 `/v1/messages`），而上游给的是
    # **同一份额度** ⇒ 两条腿必须共用一本账，否则各自只看得见自己那条腿的用量、
    # 双双低估（实测：账号 opencode-go2 的 anthropic 腿记 0.2566、openai 腿记
    # 0.0000，而真实消耗是两者之和）。
    # ⛔ 它**只影响记账**：粘滞 / 熔断 / 排除集 /「选谁」仍然按 `id`（那是「哪条腿」）。
    quota_key: str = ""
    billing: Billing = "plan"
    # 路由等级，正整数且越小越优先；同级内才比较 priority / score。
    tier: int = 99
    # 真·最后一格：Plan 候选**不论因何**全不可用（含临时 cooldown、未确认耗尽）时，
    # 这条腿仍可被选中。默认 False ⇒ 付费 PAYG 照旧受「Plan 未确认耗尽就不花钱」的
    # 闸门保护。
    # ⚠️ 它只解除路由层的**准入**，不解除钱闸：`payg` 的当日上限、成本记账、
    #    兜底告警全部照常生效。把它当「免费」用是错的。
    last_resort: bool = False
    priority: int = 0
    timeout_s: float = 600.0
    models: dict[str, ModelSpec] = field(default_factory=dict)
    windows: tuple[WindowSpec, ...] = ()
    meter: MeterSpec = field(default_factory=MeterSpec)
    # 探测用：默认请求最多 1024 token，须有可见回复才算推理通过
    probe_model: str | None = None
    # 该渠道专用的出网代理。实测逼出来的：同一台机器上 OpenAI 直连不通、必须走代理，
    # 而国内的渠道和本地假上游直连才通。一个全局开关会同时坑掉两边，
    # 所以它只能是**按渠道**的。None ⇒ 用 settings.proxy（再没有就直连）。
    proxy: str | None = None
    # 订阅到期时刻（epoch 秒）。None ⇒ 不参与生命周期判定。
    # 池展开时可以被账号自己的到期时刻覆盖（见 pool.build_variants）——
    # 两个账号的到期日不必相同，继承模板值只是**没有更好信息时**的默认。
    expires_at: float | None = None
    # 该渠道的**激活量子**（见 policy.py）：一整块额度有多大，单位与 windows 的
    # limit 同尺度（写 0.20 = 最大窗口满额的 1/5）。None ⇒ 用 control 里的全局值。
    # 两个都是 0 ⇒ 这个渠道不参与量化调度，退回纯 score 选人。
    activation_quantum: float | None = None
    # 应急档：连一块都凑不齐时，碎片至少要有 floor×quantum 才值得为它冷启动一次缓存
    fragment_floor: float | None = None
    # 该渠道要求的额外出站头。值里的 `{session_id}` 会在出站时替换成本次会话 id。
    # 逼出来的：OpenCode Go 要求每个会话带 `x-opencode-session`，否则 400
    # MissingSessionID（它靠这个做路由与 prompt 缓存优化）。
    # ⛔ 这里只放**协议要求**的头，不放凭据 —— key 永远走 api_key_env。
    headers: dict[str, str] = field(default_factory=dict)
    # Anthropic-compatible upstream 是否支持 `inline-tools-2026-09-15` 的
    # `tool_addition.tool_definition` 内容块。False 时 adapter 将 inline 定义
    # 提升到本次请求的顶层 `tools`，并把消息块降为 `tool_reference`。
    supports_inline_tool_additions: bool = True
    # Anthropic-compatible upstream 是否**要求**把上一轮 assistant 的 thinking
    # 回传：thinking 模式下最后一轮 assistant 带 tool_use 却没有 thinking 块时，
    # DeepSeek 的 `/anthropic` 端点直接 400（实测 2026-10-29，见
    # providers/anthropic.py::repair_thinking_history）。True 时 adapter 在缺块
    # 的那一轮补一个**空** thinking 占位块 —— 只补回传块，不伪造推理内容。
    thinking_echo_required: bool = False
    # 官方额度端点（见 quota/official.py）。None ⇒ 该渠道不做官方采集。
    usage: "UsageEndpointSpec | None" = None
    # 可选 CPA 路由声明（见 config._parse_cliproxy）。None ⇒ 旧行为，不做 CPA 出站。
    cliproxy: "CliproxySpec | None" = None
    # **同一把 key / 同一份额度**在各协议上的原生入口（协议名 → base_url）。
    # 有了它，一个账号不必为了两个入口写成两个 provider（旧基础里
    # cliproxy_codex / cliproxy_codex_anthropic 就是这么分裂的）。
    # ⛔ 空 = 旧行为：只有 `adapter` 那一种协议。
    protocols: dict[str, str] = field(default_factory=dict)
    # 允许把**别的协议**的请求翻译成 `adapter` 协议送上来（经 core.ir + codec）。
    # ⛔ 默认 False：既有配置的路由结果逐位不变；开了才是新增的候选。
    translate: bool = False

    @property
    def is_plan(self) -> bool:
        return self.billing == "plan"

    @property
    def is_free(self) -> bool:
        return self.billing == "free"

    @property
    def ledger_key(self) -> str:
        """**额度账本的主键**。`quota_key` 非空就用它（池展开＝账号 slug），
        否则退回 `id`（单腿渠道：一个 provider 就是一份额度）。

        ⛔ 只有 `QuotaManager` 记账/读账时该用它；别拿它当 provider 身份用。
        """
        return self.quota_key or self.id


# --------------------------------------------------------------------------- 运行侧

@dataclass
class Usage:
    """一次上游调用实际消耗。字段名对齐两家官方 usage 语义。"""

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
    """某个 provider 某个窗口在某一刻的读数。

    source / confidence 是**必须**的：官方 API 给的是精值，本地账本是估计值，
    两者不能混成一个裸 remaining。
    """

    provider: str
    window: str
    limit: float
    used: float
    # None = **这个窗口此刻没有归零点**。只出现在「滚动窗 + 窗内一笔都没有」：
    # 滚动窗的归零点由窗内最早那笔推出，没有那笔就没有归零点。填 0 或 now 会
    # 印出一个看起来像「马上就要重置」的数，那是假的。
    reset_at: float | None
    source: str
    confidence: float
    # 官方读数在场时**原样带上上游的 percent**：`used` 是按本仓 limit 折算出来的
    # （`used = percent/100 × limit`），是**派生量**；任何与官方对账的地方都必须比
    # `official_percent`，⛔ 不能拿 `used/limit` 回推 —— 那会把 limit 这个自填常数
    # 带回结论里（实测：同一批 charges 上官方 weekly 29% 而 monthly 86%，
    # 本地 98.6% / 49.3%，方向相反 ⇒ 反推必错）。
    official_percent: float | None = None
    # 官方读数的**取数时刻**（本机时钟）。None = 这条不是官方读数。
    fetched_at: float | None = None
    # 官方读数太旧：仍然显示，但**不参与准入判定**（见 QuotaManager.can_reserve）。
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
    """整次客户端请求的发送事实（非当前 CPA leg）。

    跨 replace/换账号/换渠道共享；只在新客户端请求创建时归零。
    进入 HTTP 发送边界即算 attempt，包括建连失败；仅用于诊断，不参与控制决策。
    """

    upstream_attempted: bool = False


@dataclass(frozen=True)
class GatewayRequest:
    """面向网关的请求视图，与上游协议解耦。"""

    model_alias: str
    session_id: str
    required_capabilities: frozenset[str] = frozenset()
    estimated_usage: float = 0.0
    stream: bool = False
    cache_domain_hint: str | None = None
    protocol: str = "openai"
    # 入站请求的 **query string**（原样，不含 "?"），出站时原样带上。
    # ⛔ 必须透传：客户端拿 query 开上游的 beta 功能 —— Claude Code 发的就是
    # `POST /v1/messages?beta=true`。适配器只拼 `base_url + path` 时这一截会被
    # **静默**吃掉（2026-10-07 实测：全仓没有一处读 `request.url.query`），
    # 表现是「某个功能悄悄没了」，不是报错。
    query: str = ""
    # 本次请求内已经失败过的 provider —— 重试时要绕开。
    exclude: frozenset[str] = frozenset()
    # 本次请求内已由上游明确报额度耗尽的 Plan。区别于 5xx/鉴权等暂时性或配置故障，
    # 这类失败允许继续检查剩余 Plan；所有 Plan 都耗尽时才可进入 PAYG。
    quota_exhausted: frozenset[str] = frozenset()
    # 网关为**一次客户端请求**生成的 uuid4 hex。重试共用同一个值，便于把一次
    # 客户端请求与它在上游的多次尝试串起来；⛔ 不接受客户端自报的 ID。
    request_id: str = ""
    # 可选的 AgentOS 归因（project/mission/task/run/role）。只用于审计追溯，
    # 不参与授权、不改路由；值在 HTTP 入口按安全字符集校验后才落进来。
    request_context: dict[str, str] = field(default_factory=dict)
    # 由引擎在发送边界置位；不从 HTTP body/headers 接收此值。
    diagnostics: RequestDiagnostics = field(
        default_factory=RequestDiagnostics, compare=False, repr=False,
    )
    # 仅当前请求的 CPA 缓存身份，不用于账号粘滞、归因或日志。
    claude_cache_headers: tuple[tuple[str, str], ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True)
class Decision:
    """路由决策。reason 用于可观测性，必须能解释「为什么切」。"""

    provider: ProviderSpec
    model: str
    reason: str
    stuck_to_session: bool = False
    # 落到 payg 腿时，每条 plan 腿各自的落选理由（路由层原样带上来，见 router._Pick）。
    # 落到 plan 腿时为空 —— 它的理由已经在 `reason` 里了。
    plan_rejections: tuple[str, ...] = ()
    # 出口协议（None = 与入口相同，旧行为）。与入口不同时，引擎用 IR 转换。
    protocol: str | None = None
    # 该出口协议的原生 base_url（provider 声明了 protocols 时）；None = spec.base_url
    base_url: str | None = None
