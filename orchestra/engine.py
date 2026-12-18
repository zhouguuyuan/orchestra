"""网关核心：解析 → 路由 → 冻结额度 → 调上游 → 结算 → 回灌健康度。

与 HTTP 框架解耦，方便单测直接喂 body 进来跑完整条链。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, AsyncIterator

import anyio
import httpx

from .cliproxy_affinity import AccountState, CpaAccountAffinity, SHORT_COOLDOWN_MAX_S
from .cpa_accounts import (
    CpaAccountsError,
    eligible_accounts,
    ensure_codex_prefix,
    fetch_inventory,
    load_cache,
    resolve_accounts,
    save_cache,
)
from .config import GatewayConfig
from .control import ControlPlane
from .core import sessions as core_sessions
from .core import tools as core_tools
from .core.fidelity import describe as describe_losses, losses as fidelity_losses
from .core.ir import Collector, Event, Usage as IRUsage
from .core.usage import to_ledger as usage_to_ledger
from .core.middleware import Chain as MiddlewareChain
from .core.middleware import Context as MiddlewareContext
from .core.protocols import codec_for
from .core.stream import SSESplitter, StreamTranslator, stream_terminal as _stream_terminal
from .events import EventBus, build_notifiers
from .lifecycle import Lifecycle
from .providers import PROTOCOL_ANTHROPIC, PROTOCOL_OPENAI, PROTOCOL_RESPONSES, REGISTRY, build as build_adapter
from .providers.responses import ResponsesStreamState, validate_request as validate_responses_request
from .quota.collectors import (
    EMPTY_TEXT,
    FATAL_CLIENT,
    QUOTA_EXHAUSTED,
    RATE_LIMIT,
    RETRYABLE,
    SERVER_ERROR,
    TIMEOUT,
    UNKNOWN,
    AUTH,
    REGION_BLOCKED,
    CAPACITY_SHED,
    classify_error,
    header_usage,
    retry_after_from_text,
    parse_rate_limit_headers,
)
from .quota.ledger import Ledger
from .quota.manager import QuotaManager
from .router.affinity import AffinityStore, scope_key
from .router.breaker import Breaker
from .router.router import (
    CAPACITY_SHED_RETRY_AFTER_S,
    NoProviderAvailable,
    Router,
)
from .types import Decision, GatewayRequest, ProviderSpec, Usage

CHARS_PER_TOKEN = 4.0
MAX_STREAM_CAPTURE = 8 * 1024 * 1024
MIN_STREAM_REASONING_MAX_TOKENS = 1024

# 「整条链都不可用」是**唯一**会把 503 直接交到客户端手上的路径，而客户端只有本网关
# 一个 base_url ⇒ 一次几秒的抖动就等于整个会话卡死。所以给**刚才失败的那几条腿**
# 有限次救援：只救瞬时类失败（5xx/超时/限流/未知）；鉴权、额度、模型下架重试只是白等。
# 有界（2 轮、最多 ~1.5 s），不会把一次真故障拖成长挂起。
RESCUE_RETRIES = 2
RESCUE_BACKOFF_S = 0.5
_RESCUE_CLASSES = frozenset({SERVER_ERROR, TIMEOUT, RATE_LIMIT, UNKNOWN})

# 这些 `_Retryable.reason` 不是「某个 CPA 账号坏了」：本地推理凭据缺失、
# 网关自己的预占拒绝、请求预算导致的空文本。换号只会重复同一个错误，
# 甚至把健康账号写进 cooldown ⇒ 直接交回原外层。
_CPA_NO_ACCOUNT_FAILOVER = frozenset({
    "missing_credential", "quota_reserved_away", "empty_text",
})

log = logging.getLogger("orchestra.engine")

# 传输层异常的**全集**：httpx 一族 ＋ 系统/SSL 错误 ＋ anyio 的流错误。
#
# 逼出来的（2026-10-16 实测，有完整 traceback）：`ssl.SSLError:
# [SSL: SSLV3_ALERT_BAD_RECORD_MAC]` 从 anyio 的 TLS 流里**直接**冒到
# `client.post()` 外面，而它**不是** `httpx.HTTPError` ⇒ 只 catch 后者的写法会让它
# 穿过 `handle()` 一路抛到 FastAPI，客户端拿到的是框架的裸 500（body 是
# `Internal Server Error` 而不是 JSON）—— 一次**上游坏了**被报成了**网关坏了**。
#
# ⛔ 这里刻意放宽：在这个边界上，任何传输层异常的含义都只有一句「这条腿没通」，
# 正确处置是记一次失败、换下一条腿，而不是把 5xx 甩给客户端。
_TRANSPORT_ERRORS = (
    httpx.HTTPError,          # 含 ConnectError / ReadTimeout / RemoteProtocolError
    OSError,                  # 含 ssl.SSLError（本次那个）、ConnectionError
    anyio.EndOfStream,
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
)


class _StreamFailure(RuntimeError):
    """已锁定的流失败；只在内部传递固定分类，不记录原始上游内容。"""

    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage


class GatewayError(RuntimeError):
    def __init__(
        self, status: int, code: str, message: str, *, retry_after_s: float | None = None,
        diagnostic_code: str | None = None, source: str | None = None,
        upstream_attempted: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        # 给客户端的退避提示（秒）。削峰/限流必须带它：客户端没有这个头时要么
        # 立刻重试（把突发放大），要么干脆放弃（整段会话卡死）。
        self.retry_after_s = retry_after_s
        # 独立于 code（内部控制分类），仅供 HTTP 门面呈现已验证的本地诊断。
        self.diagnostic_code = diagnostic_code
        self.source = source
        self.upstream_attempted = upstream_attempted


class _ActiveStream:
    def __init__(self, stream: Any, on_close: Any) -> None:
        self._stream = stream
        self._on_close = on_close
        self._closed = False

    def _trigger_close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._on_close()
            except Exception:
                pass

    def __aiter__(self) -> "_ActiveStream":
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._stream.__anext__()
        except BaseException:
            self._trigger_close()
            raise

    async def aclose(self) -> None:
        try:
            aclose_fn = getattr(self._stream, "aclose", None)
            if callable(aclose_fn):
                await self._stream.aclose()
        finally:
            self._trigger_close()


_ROLE_NAMES = {
    "super": "super", "superior": "super",
    "sub": "sub", "subordinate": "sub",
}


def _request_role(req: GatewayRequest) -> str | None:
    """规范角色：super / sub。头归因优先，其次从别名名（superior/subordinate）推断。

    仅用于 super/sub 的额度选择方向，不限制同账号并发，也不参与准入。
    """
    raw = str(req.request_context.get("role") or "").strip().lower()
    if raw in _ROLE_NAMES:
        return _ROLE_NAMES[raw]
    alias = req.model_alias.lower()
    for suffix, role in (("superior", "super"), ("subordinate", "sub")):
        if alias == suffix or alias.endswith(("-" + suffix, "_" + suffix, "." + suffix)):
            return role
    return None


@dataclass
class EngineResult:
    status: int
    body: dict | None = None
    stream: AsyncIterator[bytes] | None = None
    headers: dict[str, str] = field(default_factory=dict)
    provider_id: str | None = None
    model: str | None = None
    decision_reason: str | None = None
    account: str | None = None


@dataclass
class RequestRecord:
    ts: float
    session_id: str
    alias: str
    provider: str
    model: str
    status: int
    error_class: str
    latency_s: float
    usage: dict
    amount: float
    reason: str
    # 归因字段只在内存最近请求里展示；持久流水由 _log 同步写 ledger。
    request_id: str = ""
    project_id: str | None = None
    mission_id: str | None = None
    task_id: str | None = None
    run_id: str | None = None
    role: str | None = None
    account: str | None = None
    usage_known: bool = True


class Gateway:
    def __init__(
        self,
        cfg: GatewayConfig,
        ledger_path: str | Path,
        *,
        max_attempts: int = 3,
        retry_backoff_s: float = 0.2,
        client: httpx.AsyncClient | None = None,
        cpa_affinity: CpaAccountAffinity | None = None,
    ) -> None:
        self.cfg = cfg
        from .native_messages import NativeMessages

        self.native_messages = NativeMessages(self)
        self.max_attempts = max_attempts
        self.retry_backoff_s = retry_backoff_s
        # CPA 的逐账号粘滞库。只在**有渠道声明 cliproxy 时**才建/打开 ——
        # 旧配置不该因为升级多出一个 .sqlite3 文件（见 _cpa_affinity_path）。
        self._cpa_affinity: CpaAccountAffinity | None = None
        self._owns_cpa_affinity = False
        self._cpa_reads: dict[tuple[str, str], Any] = {}
        # CPA 账号镜像（见 cpa_accounts.py）。`_cpa_mirror` 每轮成功同步后**整体
        # 替换** —— 这就是删除同步；`_cpa_usable` 是仍然存在且未禁用的文件集合，
        # 手工层只在其中生效。`_cpa_sync_status` 是给人看的状态词。
        self._cpa_mirror: dict[str, dict[str, str]] = {}
        # 每个组各自的「仍存在且未禁用」文件集合：不同组可能来自不同 CPA。
        self._cpa_usable: dict[str, set[str]] = {}
        self._cpa_sync_status: dict[str, str] = {}
        self._cpa_accounts_changed_at: float | None = None
        self._cpa_sync_lock = asyncio.Lock()
        self._cpa_cache_path: str | None = None
        if ledger_path is not None and str(ledger_path) != ":memory:":
            self._cpa_cache_path = str(
                Path(ledger_path).parent / "cpa-accounts.cache.json"
            )
        if self._cpa_discovery_groups():
            # 上一轮成功同步的镜像：CPA 暂时不可达时仍有可用账号，状态标 cached。
            mirrors, usable = load_cache(self._cpa_cache_path)
            if mirrors:
                self._cpa_mirror = mirrors
                self._cpa_usable = usable
                for group in mirrors:
                    self._cpa_sync_status[group] = "cached"
        self._usage_reads: dict[str, Any] = {}
        self._official_refresh_lock = asyncio.Lock()
        self._official_refresh_generation = 0
        if any(spec.cliproxy is not None for spec in cfg.providers.values()):
            if cpa_affinity is not None:
                # 注入的对象归调用方所有；aclose 只关自己打开的那一个。
                self._cpa_affinity = cpa_affinity
            else:
                self._cpa_affinity = CpaAccountAffinity(
                    _cpa_affinity_path(ledger_path)
                )
                self._owns_cpa_affinity = True
        self.ledger = Ledger(ledger_path)
        self.quota = QuotaManager(
            self.ledger,
            admit_max_percent=cfg.control.admit_max_percent,
            stale_after_s=cfg.control.official_stale_s,
        )
        self.affinity = AffinityStore()
        self.breaker = Breaker()
        for spec in cfg.providers.values():
            self.quota.register(spec)
        # 控制面 / 通知面。它们只**读**额度与熔断状态，产物只有事件 ⇒
        # 出问题也不会让请求走错渠道（见 control.py 的模块说明）。
        self.lifecycle = Lifecycle(self.quota, self.breaker, cfg.control)
        self.notifiers, self.notifier_skipped = build_notifiers(
            cfg.control, cfg.settings.get("proxy") or None
        )
        self.events = EventBus(self.notifiers)
        self.control = ControlPlane(cfg, self.lifecycle, self.events, cfg.control)
        self.router = Router(cfg, self.quota, self.affinity, self.breaker, self.lifecycle)
        # 请求/回复改写钩子。空链时每一步都是直通（见 core.middleware.Chain）。
        self.middleware = MiddlewareChain.from_config(getattr(cfg, "middleware", ()))
        # 注入的 client 只在单测里用；真跑时按 proxy 各建一个并复用。
        self._injected = client
        # proxy_url(None = 直连) -> AsyncClient
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        if client is not None:
            self._clients[None] = client
        self.records: deque[RequestRecord] = deque(maxlen=2000)
        self._active_calls: dict[str, dict[str, Any]] = {}
        # 官方额度采集的**结果词**（账本键 -> "ok(3 窗)" / "auth: ..."），给看板用。
        # ⛔ 只记状态，不在这里断言「额度够不够」—— 那是 QuotaManager 的事。
        self.official_status: dict[str, str] = {}
        self.official_last_refresh: float | None = None

    # ------------------------------------------------------------------ CPA 账号镜像

    def _cpa_discovery_groups(self) -> dict[str, tuple[ProviderSpec, Any]]:
        """配了 `cliproxy.discover` 的组 ⇒ (代表 provider, 发现规则)。"""
        out: dict[str, tuple[ProviderSpec, Any]] = {}
        for spec in self.cfg.providers.values():
            cp = spec.cliproxy
            if cp is None or cp.discover is None:
                continue
            out.setdefault(cp.group, (spec, cp.discover))
        return out

    def _cpa_group_model(self, group: str) -> str | None:
        """组内唯一模型 ⇒ 用它过滤 `excluded_models`；多模型组无法共用一份排除集。"""
        models = {
            model
            for spec in self.cfg.providers.values()
            if spec.cliproxy is not None and spec.cliproxy.group == group
            for model in spec.models
        }
        return next(iter(models)) if len(models) == 1 else None

    def _cpa_accounts(self, spec: ProviderSpec) -> dict[str, str]:
        """当前实际可用的账号映射：手工层 + CPA 镜像，删除同步后手工项也剔除。"""
        cp = spec.cliproxy
        if cp is None:
            return {}
        if cp.discover is None:
            return dict(cp.accounts)
        effective, _dropped = resolve_accounts(
            cp.accounts,
            self._cpa_mirror.get(cp.group, {}),
            self._cpa_usable.get(cp.group),
        )
        return effective

    async def _fetch_cpa_inventory(
        self, spec: ProviderSpec
    ) -> tuple[list[Any], Path]:
        """读一轮 CPA auth-files；auth_dir 由管理密钥文件位置派生。"""
        usage = spec.usage
        if usage is None or not usage.auth_file:
            raise CpaAccountsError("缺少 usage.auth_file，无法定位 CPA runtime")
        key_path = Path(usage.auth_file).expanduser()
        try:
            key = key_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise CpaAccountsError(f"管理密钥不可读：{key_path}（{type(exc).__name__}）") from exc
        if not key:
            raise CpaAccountsError(f"管理密钥为空：{key_path}")
        client = await self._client_for(spec)
        files = await fetch_inventory(
            client, base_url=spec.base_url, path=usage.path, management_key=key
        )
        auth_dir = key_path.parent / "auth"
        if spec.cliproxy is not None and spec.cliproxy.discovers_codex:
            for item in files:
                if item.provider.casefold() == "codex" and not item.disabled:
                    await ensure_codex_prefix(
                        client, base_url=spec.base_url, management_key=key,
                        auth_dir=auth_dir, filename=item.filename,
                    )
        return files, auth_dir

    async def refresh_cpa_accounts(self) -> dict[str, str]:
        """按 CPA auth-files 做一轮双向镜像。返回 {group: 状态词}。

        成功 ⇒ **整体替换**该组镜像（新增加入、删除/禁用移除），并写 last-known
        缓存；失败 ⇒ 保留上一轮镜像/缓存，只更新状态词。⛔ 网络失败不等于账号被删。
        """
        groups = self._cpa_discovery_groups()
        if not groups:
            return {}
        async with self._cpa_sync_lock:
            status: dict[str, str] = {}
            any_ok = False
            changed = False
            for group, (spec, discovery) in groups.items():
                try:
                    files, auth_dir = await self._fetch_cpa_inventory(spec)
                    model = (discovery.model if discovery.model is not None
                             else self._cpa_group_model(group))
                    accounts = eligible_accounts(
                        files, auth_dir=auth_dir,
                        provider=discovery.provider, model=model,
                    )
                    # 手工层不得复活已被模型排除或 provider 不匹配的文件。
                    usable = set(accounts.values())
                except Exception as exc:   # noqa: BLE001 —— 单组失败不许拖垮其它组
                    status[group] = f"error: {type(exc).__name__}: {exc}"
                    self._cpa_sync_status[group] = status[group]
                    continue
                if accounts != self._cpa_mirror.get(group):
                    changed = True
                self._cpa_mirror[group] = accounts
                self._cpa_usable[group] = usable
                any_ok = True
                status[group] = f"ok({len(accounts)})"
                self._cpa_sync_status[group] = status[group]
            now = time.time()
            if any_ok:
                self._cpa_accounts_changed_at = now
                save_cache(self._cpa_cache_path, self._cpa_mirror,
                           self._cpa_usable, now=now)
            if changed:
                # 下一次官方额度采集会按新集合重新过滤；旧读数不再有资格。
                self._cpa_reads.clear()
            return status

    def cpa_accounts_snapshot(self) -> list[dict[str, Any]]:
        """给管理端点看的状态：只含 prefix，⛔ 不返回文件名（可能含邮箱）。"""
        out: list[dict[str, Any]] = []
        for group, (spec, discovery) in self._cpa_discovery_groups().items():
            effective = self._cpa_accounts(spec)
            declared = spec.cliproxy.accounts if spec.cliproxy is not None else {}
            mirror = self._cpa_mirror.get(group, {})
            out.append({
                "group": group,
                "provider": discovery.provider,
                "model": (discovery.model if discovery.model is not None
                          else self._cpa_group_model(group)),
                "status": self._cpa_sync_status.get(group, "pending"),
                "declared": sorted(declared),
                "discovered": sorted(mirror),
                "effective": sorted(effective),
                "dropped": sorted(prefix for prefix in declared
                                  if prefix not in effective),
                "updated_at": self._cpa_accounts_changed_at,
            })
        return out

    # ------------------------------------------------------------------ 官方额度

    def usage_providers(self) -> dict[str, ProviderSpec]:
        """声明了官方额度端点的渠道，**按账本键去重**。

        去重是承重的：一个 Go 账号有 openai/anthropic 两条协议腿，而额度按**账号**给
        ⇒ 不去重就是同一个账号问两遍、写两遍（`note_official` 的键是 ledger_key，
        两遍写的是同一格，不会算错，纯属白花一次往返）。
        """
        out: dict[str, ProviderSpec] = {}
        for spec in self.cfg.providers.values():
            if spec.usage is not None:
                out.setdefault(spec.ledger_key, spec)
        return out

    async def refresh_official_quota(self, now: float | None = None) -> dict[str, str]:
        """合并并发的定时／手动刷新，不重复向同一账户查询。"""
        generation = self._official_refresh_generation
        async with self._official_refresh_lock:
            if generation != self._official_refresh_generation:
                return dict(self.official_status)
            result = await self._refresh_official_quota(now)
            self._official_refresh_generation += 1
            return result

    async def _refresh_official_quota(self, now: float | None = None) -> dict[str, str]:
        """拉一轮官方额度并**注入** QuotaManager。返回 {账本键: 结果词}。

        ⛔ 失败不抛：一个账号的额度端点挂了，不该让整轮刷新停摆，更不该碰到请求路径。
        失败原样落在结果词里，由 `/admin/quota` 显示。

        注入口**沿用** `QuotaManager.note_official`（`quota/manager.py`），不新开一个 ——
        「官方 > 响应头 > 本地账本」的优先级本来就在那一处实现。
        """
        from .quota.cliproxy import fetch_antigravity_usage
        from .quota.official import (
            OfficialUsageError,
            fetch_antigravity_limits,
            fetch_cpa_management_reads,
            fetch_usage,
        )

        # 账号镜像先于额度采集：新增账号要立刻进入本轮可用集合，删除的账号
        # 不能再用上一轮的读数「复活」。同步失败只留状态词，不影响额度采集。
        await self.refresh_cpa_accounts()
        now = time.time() if now is None else now
        out: dict[str, str] = {}
        for key, spec in self.usage_providers().items():
            try:
                client = await self._client_for(spec)
                if spec.usage.format == "cpa_management":
                    # 账本按账号去重，但 selector 按 (group, model) 消费，不得漏掉同组后继。
                    models = dict.fromkeys(spec.models)
                    if spec.cliproxy is not None:
                        for peer in self.cfg.providers.values():
                            if (peer.ledger_key == key and peer.cliproxy is not None
                                    and peer.cliproxy.group == spec.cliproxy.group
                                    and peer.usage is not None and peer.usage.format == "cpa_management"):
                                models.update(dict.fromkeys(peer.models))
                    reads = await fetch_cpa_management_reads(
                        client,
                        base_url=spec.base_url,
                        api_key=(
                            Path(spec.usage.auth_file or "").expanduser()
                            .read_text(encoding="utf-8").strip()
                        ),
                        path=spec.usage.path,
                        now=now,
                        admit_max_percent=self.cfg.control.admit_max_percent,
                        accounts=self._cpa_accounts(spec) if spec.cliproxy else None,
                        models=tuple(models),
                        stale_after_s=(spec.usage.stale_after_s if spec.usage.stale_after_s is not None
                                       else self.cfg.control.official_stale_s),
                    )
                    read = reads[next(iter(spec.models))]
                    self._usage_reads[key] = read
                    if spec.cliproxy is not None:
                        for model in models:
                            self._cpa_reads[(spec.cliproxy.group, model)] = reads[model]
                elif spec.usage.format == "antigravity_limits":
                    # 凭据来自 `usage.auth_env`（⛔ 不是渠道的 api_key_env）：这个上游的
                    # 推理端点认 API_KEY、额度端点认 WEBUI_PASSWORD，两把不是同一把。
                    if spec.usage.auth_env:
                        secret = os.environ.get(spec.usage.auth_env) or ""
                    else:
                        secret = (
                            Path(spec.usage.auth_file or "").expanduser()
                            .read_text(encoding="utf-8").strip()
                        )
                    read = await fetch_antigravity_limits(
                        client,
                        base_url=spec.base_url,
                        password=secret,
                        model=next(iter(spec.models)),
                        path=spec.usage.path,
                        now=now,
                    )
                elif spec.usage.format == "cpa_antigravity":
                    cp = spec.cliproxy
                    if cp is None:
                        # 配置层已拒绝；这里只是防止手工构造的 cfg 绕过校验。
                        raise OfficialUsageError(
                            "config", "cpa_antigravity 缺少 provider.cliproxy"
                        )
                    # 管理凭据只认 usage.auth_env / usage.auth_file：
                    # ⛔ 不能用推理 key（cfg.api_key）冒充 CPA management key。
                    if spec.usage.auth_env:
                        management_key = os.environ.get(spec.usage.auth_env) or ""
                    else:
                        management_key = (
                            Path(spec.usage.auth_file or "").expanduser()
                            .read_text(encoding="utf-8").strip()
                        )
                    model = next(iter(spec.models))
                    read = await fetch_antigravity_usage(
                        client,
                        base_url=spec.base_url,
                        management_key=management_key,
                        accounts=self._cpa_accounts(spec),
                        model=model,
                        now=now,
                    )
                    # 逐 (group, model) 保存**真实**读数供选账号消费。取值只在
                    # 成功返回后发生：失败时旧读数（连同旧 fetched_at）原样留着，
                    # 由 _cpa_states 按 stale 规则降级成 unknown，⛔ 不刷成新时间。
                    self._cpa_reads[(cp.group, model)] = read
                else:
                    read = await fetch_usage(
                        client,
                        base_url=spec.base_url,
                        api_key=self.cfg.api_key(spec),
                        path=spec.usage.path,
                        auth=spec.usage.auth,
                        # 只透传渠道声明的 User-Agent：有的上游按它放行（实测缺了会被
                        # Cloudflare 1010 挡掉），但会话头那种**推理侧**的头不带给额度查询
                        headers={k: v for k, v in spec.headers.items()
                                 if k.lower() == "user-agent"},
                        now=now,
                    )
            except OfficialUsageError as exc:
                if spec.usage.format == "cpa_management" and exc.kind in {
                    "no_accounts", "no_observation",
                }:
                    self.quota.clear_official(key)
                    self.quota.set_official_unavailable(
                        key, f"CPA unavailable ({exc.kind}): {exc.message}"
                    )
                out[key] = f"{exc.kind}: {exc.message}"
                continue
            except Exception as exc:   # 取 key / 建 client 之类的意外也兜住
                out[key] = f"error: {type(exc).__name__}: {exc}"
                continue

            # A successful CPA response replaces one coherent account snapshot.
            # Network/shape failures above retain the previous real observation.
            if spec.usage.format == "cpa_management":
                self.quota.clear_official(key)
            mapped = 0
            mapped_windows: set[str] = set()
            for up_name, win in read.windows.items():
                local = spec.usage.mapped(up_name)
                if local is None:
                    continue   # 配置没映射的上游窗口：丢弃，⛔ 不做同名兜底
                limit = next((w.limit for w in spec.windows if w.name == local), None)
                if limit is None:
                    continue   # 本仓没有这个窗口（映射写错了）—— 同样丢弃并记账
                self.quota.note_official(
                    spec.ledger_key, local,
                    limit=limit,
                    used=win.used_fraction * limit,
                    reset_at=win.reset_at,
                    percent=win.percent,
                    fetched_at=win.observed_at if win.observed_at is not None else read.fetched_at,
                )
                mapped += 1
                mapped_windows.add(local)
            if spec.usage.format == "cpa_management":
                missing = {window.name for window in spec.windows} - mapped_windows
                if missing and not read.availability_confirmed:
                    reason = "CPA unavailable (missing_windows): " + ", ".join(sorted(missing))
                    self.quota.set_official_unavailable(key, reason)
                    out[key] = reason
                    continue
                if missing:
                    # 官方实时 allowed=true 是准入证据；缺失百分比仍保持 unknown，
                    # 不能把显式无第二窗口的账号伪造成两个窗口都 0% 的满额账号。
                    out[key] = "ok(live availability confirmed; unknown windows: " + ", ".join(sorted(missing)) + ")"
                    continue
            out[key] = f"ok({mapped}/{len(read.windows)} 窗)" if mapped else (
                f"unmapped: 上游 {sorted(read.windows)} 与本仓窗口对不上"
            )
        self.official_status = out
        self.official_last_refresh = now
        return out

    # ------------------------------------------------------------------ 生命周期

    async def _client_for(self, spec: ProviderSpec) -> httpx.AsyncClient:
        """按**渠道**取出网 client。

        代理必须是按渠道的：同一台机器上 OpenAI 直连不通、必须走代理，而国内渠道
        和本地假上游直连才通。用全局代理会让后两者被推去撞代理。

        出网配置**显式**给出，不继承 shell 环境：环境里一个畸形的 all_proxy
        （例如 httpx 不认的 socks://）会让构造 client 本身就炸，而这种失败在
        运行期极难定位。要继承环境就显式开 settings.trust_env。
        """
        proxy = spec.proxy or None
        if self._injected is not None:
            return self._injected
        client = self._clients.get(proxy)
        if client is None:
            client = httpx.AsyncClient(
                timeout=httpx.Timeout(600.0, connect=15.0),
                trust_env=bool(self.cfg.settings.get("trust_env", False)),
                proxy=proxy,
            )
            self._clients[proxy] = client
        return client

    async def aclose(self) -> None:
        await self.native_messages.aclose()
        for proxy, client in list(self._clients.items()):
            if client is self._injected:
                continue
            await client.aclose()
            self._clients.pop(proxy, None)
        # 只关自己建的粘滞库；注入对象的所有权在调用方（测试可能跨 Gateway 复用）。
        if self._cpa_affinity is not None and self._owns_cpa_affinity:
            self._cpa_affinity.close()
            self._cpa_affinity = None
            self._owns_cpa_affinity = False

    # ------------------------------------------------------------------ 请求解析

    @staticmethod
    def derive_session_id(
        body: dict, protocol: str, explicit: str | None = None
    ) -> str:
        """会话 id：显式头 > 原生会话头 > 稳定前缀哈希。

        判据已收进 `core/sessions.py`（粘滞/用量/路由共用同一份）。这里保留
        方法签名，是为了既有调用方与测试不用改签字。
        """
        headers = {"x-session-id": explicit} if explicit else None
        return core_sessions.derive(body, protocol, headers)

    @staticmethod
    def inspect(body: dict, protocol: str) -> tuple[frozenset[str], float]:
        """(所需能力, 预估额度用量)。

        预估只是给 admission 用的一道闸，最终按上游 usage 结算 —— 所以这里
        宁可高估（chars/4 已偏保守）。
        """
        caps: set[str] = set()
        if body.get("tools") or body.get("functions"):
            caps.add("tool_calling")
        tools = body.get("tools")
        if isinstance(tools, list):
            for t in tools:
                if isinstance(t, dict):
                    t_type = t.get("type")
                    if isinstance(t_type, str) and (t_type == "web_search" or t_type.startswith("web_search_")):
                        caps.add("web_search")
        if protocol == PROTOCOL_OPENAI and isinstance(body.get("response_format"), dict):
            if body["response_format"].get("type") in ("json_schema", "json_object"):
                caps.add("structured_output")
        if protocol == PROTOCOL_ANTHROPIC and isinstance(body.get("thinking"), dict):
            if body["thinking"].get("type") == "enabled":
                caps.add("reasoning")

        chars = len(_text_of(body.get("system")))
        if protocol == PROTOCOL_RESPONSES:
            # 完整 input 包括函数结果、图像与推理块；不按 Chat messages 误计为零。
            chars += len(json.dumps(body.get("input"), ensure_ascii=False))
            chars += len(_text_of(body.get("instructions")))
            if body.get("reasoning"):
                caps.add("reasoning")
            items = body.get("input")
            if isinstance(items, list) and (_has_image(items) or any(
                isinstance(item, dict) and _has_image(item.get("content")) for item in items
            )):
                caps.add("vision")
            fmt = (body.get("text") or {}).get("format")
            if isinstance(fmt, dict) and fmt.get("type") in {"json_schema", "json_object"}:
                caps.add("structured_output")
        for m in body.get("messages") or []:
            if isinstance(m, dict):
                chars += len(_text_of(m.get("content")))
                if _has_image(m.get("content")):
                    caps.add("vision")
        if body.get("tools"):
            chars += len(json.dumps(body["tools"], ensure_ascii=False))

        est_in = chars / CHARS_PER_TOKEN
        output_budget = body.get("max_completion_tokens") if protocol == PROTOCOL_OPENAI else None
        if protocol == PROTOCOL_RESPONSES:
            output_budget = body.get("max_output_tokens")
        if output_budget is None:
            output_budget = body.get("max_tokens")
        est_out = float(output_budget or 1024)
        if est_in + est_out > 200_000:
            caps.add("long_context")
        return frozenset(caps), est_in + est_out

    # ------------------------------------------------------------------ 主流程

    async def handle(
        self,
        protocol: str,
        body: dict,
        headers: dict[str, str] | None = None,
        query: str = "",
        *,
        request_id: str | None = None,
        request_context: dict[str, str] | None = None,
        _http_pool: bool = False,
    ) -> EngineResult:
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        # request_id 是**内部** kw-only 参数：HTTP 入口生成后传进来，绝不读取
        # 客户端自报的 x-gateway-request-id。直接调 handle 的调用方缺省自产。
        request_id = request_id or uuid.uuid4().hex
        context = dict(request_context or {})
        alias = body.get("model") or ""
        if not alias:
            raise GatewayError(400, "invalid_request", "缺少 model 字段")
        choice = body.get("tool_choice")
        required = (isinstance(choice, dict) and choice.get("type") in ("any", "tool")
                    if protocol == PROTOCOL_ANTHROPIC else choice == "required")
        if required and not body.get("tools"):
            raise GatewayError(400, "invalid_request", "强制工具调用需要非空工具目录；未启动模型")
        if protocol == PROTOCOL_RESPONSES:
            try:
                validate_responses_request(body)
            except (TypeError, ValueError) as exc:
                raise GatewayError(400, "invalid_request", str(exc)) from exc
        if isinstance(alias, str) and alias in self.cfg.model_pools and not self.cfg.uses_native_backend(alias) and all(
            self.cfg.execution_targets[item].native_session_only
            for item in self.cfg.model_pools[alias]
        ):
            raise GatewayError(409, "native_session_required",
                               "该池只有官方原生会话目标；请在渠道页面认证并使用 super --target ID 启动")
        if not _http_pool and self.cfg.uses_native_backend(alias):
            return await self.native_messages.handle(
                protocol, body, headers, query, request_id, request_context,
            )

        # 会话身份：原生会话头（x-session-id / x-conversation-id / x-opencode-session）
        # > Anthropic metadata.user_id > 稳定前缀哈希。见 core/sessions.py。
        try:
            session_id = core_sessions.derive(body, protocol, headers)
            caps, est = self.inspect(body, protocol)
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            raise GatewayError(400, "invalid_request", f"请求字段类型非法：{exc}") from exc

        try:
            cands = self.cfg.candidates(alias)
        except Exception as exc:
            raise GatewayError(400, "invalid_request", str(exc)) from exc

        if "web_search" in caps and not any("web_search" in m.capabilities for _, m in cands):
            raise GatewayError(
                400,
                "unsupported_server_tool",
                "当前模型别名没有声明 web_search 原生搜索能力；请配置支持该服务端工具的上游，或使用受支持的搜索服务。",
            )

        # 「是不是兜底」在 router 层判不出来：别名里**只有** payg 腿时，它的兜底层
        # 恰好就是唯一层，reason 照样是 `payg-fallback`（实测 `cc` 别名 —— 它是
        # `~/.claude/settings.json` 里 haiku 角色的落点，于是每一次后台调用都在报
        # 「已进入兜底档」，而同一行自己印着「当前可用 Plan 9/9」）。
        # 真正的判据是**这个别名本来有没有 plan 可走**：有 plan 却落到 payg 才算兜底。
        alias_has_plan = any(spec.is_plan for spec, _ in cands)

        req = GatewayRequest(
            model_alias=alias,
            session_id=session_id,
            required_capabilities=caps,
            estimated_usage=est,
            stream=bool(body.get("stream")),
            cache_domain_hint=headers.get("x-cache-domain"),
            protocol=protocol,
            query=query,
            request_id=request_id,
            request_context=context,
            claude_cache_headers=core_sessions.claude_cache_headers(headers) if protocol == "anthropic" else (),
        )

        attempts: list[str] = []
        tried: set[str] = set()
        failed_class: dict[str, str] = {}
        upstream_retryable_classes: set[str] = set()
        quota_exhausted: set[str] = set()
        # 当前请求只要出现真实 capacity shed，付费下沉必须保持关闭；
        # 这条证据优先于此前缓存的 Plan quota 状态，避免混合失败顺序改变计费决策。
        capacity_seen = False
        last_status, last_class = 502, "upstream_failed"
        # 鉴权失败要**压过**后来的瞬时失败作为最终状态码：它是唯一需要人动手换 key 的一类，
        # 报成 500/502 会把排查方向带到「网络/上游抖动」上去。救援成功后照样回 200，
        # 只有全灭时才用它。⛔ 不要改成「取最后一次尝试的状态码」——实测（2026-10-25）
        # 救援重试把 plan_a 的 500 放到最后，客户端读到 500 而真因是 plan_b 的 401。
        auth_status: int | None = None
        last_failure: _Retryable | None = None

        def terminal_error(
            status: int, code: str, message: str, *, retry_after_s: float | None = None,
        ) -> GatewayError:
            # 一条腿的账号失败不能把另一条腿的真实 429 变成整个别名的
            # 403 /login。保留逐腿鉴权告警，但让客户端按实际可重试失败退避。
            # 只有 5xx + AUTH 时仍保留原有鉴权优先，避免掩盖坏凭据。
            # 有可重试的真实削峰时，不能由最后一条腿的参数错误或本地冷却决定结果。
            if CAPACITY_SHED in upstream_retryable_classes:
                status, code, retry_after_s = 429, CAPACITY_SHED, CAPACITY_SHED_RETRY_AFTER_S
            elif RATE_LIMIT in upstream_retryable_classes and code in (
                AUTH, QUOTA_EXHAUSTED, "account_unavailable", "invalid_request",
            ):
                status, code = 429, RATE_LIMIT
            elif code == AUTH and QUOTA_EXHAUSTED in upstream_retryable_classes:
                status, code = 429, QUOTA_EXHAUSTED
            elif code in (QUOTA_EXHAUSTED, "account_unavailable") and "invalid_request" in upstream_retryable_classes:
                status, code = 400, "invalid_request"
            elif code == QUOTA_EXHAUSTED and "account_unavailable" in failed_class.values():
                status, code = 429, "account_unavailable"
            # 只信结构化来源与发送事实，绝不从上游/用户可控文本推断本地冷却。
            # 曾经发送过任何一条腿（含连接失败/SSE 首包前失败）都不能宣称未尝试上游。
            local_cooldown = (
                not req.diagnostics.upstream_attempted
                and auth_status is None
                and status == 429 and code == "account_unavailable"
                and last_failure is not None
                and last_failure.diagnostic_code == "local_account_cooldown"
                and last_failure.source == "gateway"
            )
            return GatewayError(
                status, code, message, retry_after_s=retry_after_s,
                diagnostic_code="local_account_cooldown" if local_cooldown else None,
                source="gateway" if local_cooldown else None,
                upstream_attempted=(req.diagnostics.upstream_attempted
                                    if code in {"account_unavailable", "no_provider_available"} else None),
            )

        # 每圈每 provider 至多一次，由排除集自然收敛到 NoProviderAvailable。
        # 不再另设 8 次截断：否则长链反复重试前缀，健康末腿始终不可达。
        round_tried: set[str] = set()
        # max_attempts<=1 保留单圈语义：仍可顺延其它腿，但不新增救援轮。
        # 默认 max_attempts=3 仍允许最多 RESCUE_RETRIES 个救援轮。
        rescue_left = RESCUE_RETRIES if self.max_attempts > 1 else 0
        # 这些失败在本请求内不可安全重撞：AUTH/真实额度/本请求削峰。
        # 其它 provider 在新一轮重新走完整路由准入；每一轮仍由 round_tried 保证至多一次。
        no_retry: set[str] = set()

        while True:
            # 每轮重选都把「本轮已失败的」排除掉；不可安全重撞的 provider
            # 跨轮保留排除。这样每轮每 provider 至多一次，同时新一轮会从路由
            # 入口重新检查协议、额度、钱闸、disabled 与 breaker。
            req = replace(
                req,
                exclude=frozenset(round_tried | no_retry),
                quota_exhausted=frozenset(quota_exhausted),
            )
            try:
                decision = self.router.select(req)
            except NoProviderAvailable as exc:
                all_reasons = attempts + list(exc.reasons)
                # 救援：选不出腿 = 其余全在冷却，而刚失败的那几条被本轮排除在外。
                # 若其中是**瞬时类**失败，此刻重选一次很可能就通（事故形态就是全链 503，
                # 而抖动本身只有几百毫秒）。只救瞬时类，轮数有界，不会拖成长挂起。
                transient = {
                    pid for pid, cls in failed_class.items()
                    if cls in _RESCUE_CLASSES and pid not in no_retry
                }
                transient_cooldowns = self.router.transient_cooldowns(req.model_alias)
                # 本请求已经试过并确认被削峰的腿：不要在同一个请求里再重撞它们。
                # 若是**新请求**碰上前一个请求留下的短冷却（failed_class 为空），则仍
                # 等待冷却后救援，避免将临时让路误报成 503。
                failed_capacity = {
                    pid for pid, cls in failed_class.items() if cls == CAPACITY_SHED
                }
                transient_cooldowns -= failed_capacity
                transient_cooldowns -= no_retry
                had_capacity_shed = bool(transient_cooldowns)
                transient.update(transient_cooldowns)
                if rescue_left and transient:
                    delay = RESCUE_BACKOFF_S * (2 ** (RESCUE_RETRIES - rescue_left))
                    rescue_left -= 1
                    round_tried.clear()
                    log.warning(
                        "全链不可用，%.1fs 后救援 %s alias=%s session=%s: %s",
                        delay, ",".join(sorted(transient)), req.model_alias,
                        req.session_id, (" | ".join(all_reasons))[:600],
                    )
                    await asyncio.sleep(delay)
                    continue
                # 让 503 能在 journal 里被查到：此前它只回给客户端，日志里只有一行
                # 访问记录的「503 Service Unavailable」，看不出是谁挡的。
                log.warning("无可用渠道 alias=%s session=%s: %s",
                            req.model_alias, req.session_id,
                            (" | ".join(all_reasons))[:1000])
                final_class = AUTH if auth_status else (
                    CAPACITY_SHED if had_capacity_shed and not tried else (
                        last_class if tried else "no_provider_available"
                    )
                )
                # 被削峰的腿已经全部试过了（`tried` 非空、last_class=capacity_shed）时，
                # `had_capacity_shed` 是被刻意清掉的 —— 但**对客户端**仍然是「等 1 秒再来」，
                # 所以退避提示要按**最终类别**给，不能只按「还没试过的短冷却」给。
                shed_for_client = final_class == CAPACITY_SHED or had_capacity_shed
                raise terminal_error(
                    auth_status or (429 if shed_for_client else (last_status if tried else 503)),
                    final_class,
                    " | ".join(all_reasons),
                    # 削峰时给一个**短**提示：上游的「2h」是投影，实测几秒后就恢复。
                    retry_after_s=CAPACITY_SHED_RETRY_AFTER_S if shed_for_client else None,
                ) from exc

            # 控制面：只在落到兜底档时才有 O(1) 的记账动作（首次进入立刻告警，
            # 之后每 30 分钟补一次）。⛔ 这里不做任何网络/磁盘 IO —— 它跑在请求路径上。
            self.control.note_request(
                decision.provider,
                is_fallback=alias_has_plan and not decision.provider.is_plan,
                # 为什么没能留在 plan 上 —— 逐字带上，⛔ 不要在这里概括成
                # 「额度不足」之类：那正是这条告警此前读不出病因的原因。
                plan_rejections=decision.plan_rejections,
            )

            try:
                result = await self._invoke(decision, protocol, body, req)
            except _Retryable as exc:
                last_failure = exc
                tried.add(decision.provider.id)
                round_tried.add(decision.provider.id)
                failed_class[decision.provider.id] = exc.error_class
                if exc.source != "gateway" and exc.reason != "quota_reserved_away":
                    upstream_retryable_classes.add(exc.error_class)
                if exc.error_class == CAPACITY_SHED:
                    capacity_seen = True
                    quota_exhausted.clear()
                other_plan_pending = any(
                    spec.is_plan
                    and spec.id != decision.provider.id
                    and spec.id not in (round_tried | no_retry)
                    for spec, _ in self.router.cfg.candidates(req.model_alias)
                )
                if decision.provider.is_plan and not capacity_seen and not other_plan_pending and (
                    exc.all_accounts_exhausted
                    or (
                        exc.error_class == QUOTA_EXHAUSTED
                        and not exc.account_scoped
                    )
                ):
                    # CPA 的 all_accounts_exhausted 是结构化的全池额度证据；
                    # 即使本次只是在本地命中已知 quota cooldown，也要把证据
                    # 传给 Router，但保留 account_unavailable/local diagnostic，
                    # 这样没有 PAYG 时不会伪装成已发出上游请求的 429。
                    quota_exhausted.add(decision.provider.id)
                # 只有明确的瞬时类允许跨轮再探；鉴权、真实额度、削峰以及
                # 请求/响应本身的问题都留在本请求的 no_retry 集合中。
                if exc.error_class not in _RESCUE_CLASSES:
                    no_retry.add(decision.provider.id)
                attempts.append(_attempt_reason(decision.provider.id, exc))
                # CPA 的单账号失败已在账号亲和层记录；即使账号池最终耗尽，
                # 也不能把该账号的 Retry-After / breaker 语义提升到整个 provider。
                if not exc.account_scoped and exc.reason != "quota_reserved_away":
                    self.router.on_error(
                        decision.provider, exc.error_class, exc.retry_after_s
                    )
                if exc.error_class == AUTH:
                    # 鉴权失败单列：它不计入熔断（换 key 才行），最容易被静默吞掉 ——
                    # 一次「谁都没报错、请求全 401」的事故就是这么来的。
                    auth_status = exc.status
                    self.control.note_auth_failure(decision.provider, exc.reason)
                last_status, last_class = exc.status, exc.error_class
                # 继续本圈；全圈耗尽只在 NoProviderAvailable 出口处理一次。
                # 长链的腿间退避封顶，不能随候选数量无限指数增长。
                await asyncio.sleep(self.retry_backoff_s * (2 ** min(len(round_tried) - 1, 3)))
                continue
            except _Fatal as exc:
                # 只有「请求本身错」走到这里 —— 换谁都没用，直接还回去
                raise GatewayError(exc.status, exc.error_class, exc.reason) from exc

            result.decision_reason = decision.reason
            # 跨协议时把「翻过」这件事写进 reason 头：排障时要能一眼看出
            # 这次不是字节直通（字段名都变了，日志里的上游报文会完全不同）。
            if decision.protocol and decision.protocol != protocol:
                result.decision_reason += (
                    f" translate:{protocol}->{decision.protocol}"
                )
            result.provider_id = decision.provider.id
            # 三个诊断头缺一不可：别名背后的**真实模型名**只有这里知道 ——
            # 客户端发的是 "smart"，排障时要知道它到底打到了哪个模型。
            result.model = decision.model
            return result

    # ------------------------------------------------------------------ 单次调用

    async def _invoke(
        self, decision: Decision, protocol: str, body: dict, req: GatewayRequest
    ) -> EngineResult:
        """单条腿的调用入口。

        未声明 `cliproxy` 的渠道**原样**走 `_invoke_once`（旧行为逐位不变）；
        声明了的则先在同一 provider 内选一个 CPA 账号，再把 `prefix/model` 作为
        **wire model** 交给执行体。Decision / provider / 公开 model / 记账身份
        全部保持路由选出来的那一个，⛔ 不为了传 prefix 去改 Decision。
        """
        token = uuid.uuid4().hex
        req.request_context.pop("_cpa_account", None)
        entry = {
            "request_context": req.request_context,
            "request_id": req.request_id,
            "session_id": req.session_id,
            "model_alias": req.model_alias,
            "provider_id": decision.provider.id,
            "model": decision.model,
            "reason": decision.reason,
            "started_at": time.time(),
            "_monotonic_start": time.monotonic(),
            "stream": req.stream,
            "phase": "requesting",
        }
        if decision.provider.cliproxy is not None:
            entry["cpa_group"] = decision.provider.cliproxy.group
        self._active_calls[token] = entry

        def finish_call():
            self._active_calls.pop(token, None)
            # 成功/失败已经结算探针；取消、未迭代或提前退出只归还本次持有的号。
            self.breaker.release_owned_probe(decision.provider.id, req)

        deferred = False
        try:
            if decision.provider.cliproxy is None:
                result = await self._invoke_once(decision, protocol, body, req)
            else:
                result = await self._invoke_cpa(decision, protocol, body, req)
            if result.stream is not None:
                entry["phase"] = "streaming"
                result.stream = _ActiveStream(result.stream, finish_call)
                deferred = True
            return result
        finally:
            if not deferred:
                finish_call()

    async def _invoke_cpa(
        self, decision: Decision, protocol: str, body: dict, req: GatewayRequest
    ) -> EngineResult:
        """在同一 provider 的 CPA 账号间做**有界**选择与必要换号。

        失败只记到账号（AUTH 账号级、其余模型级，由 CpaAccountAffinity 负责），
        `Decision.provider` 不变 ⇒ 外层看到的仍是同一条腿。已知耗尽或长冷却直接换号；
        普通短暂限流／服务故障可在同一绑定有界等待；容量削峰则本请求内直接换号，
        不能在同一账号的短冷却内反复重撞。
        """
        spec = decision.provider
        cp = spec.cliproxy
        assert cp is not None
        affinity = self._cpa_affinity
        if affinity is None:  # 配置层保证有 cliproxy ⇒ 必然存在，仅防御手工构造
            raise _Retryable(
                "cpa_affinity_missing", AUTH, None,
                f"{spec.id}: 未初始化 CPA 粘滞库", status=500,
            )

        deadline = time.time() + max(0.0, float(spec.timeout_s))
        max_failures = max(1, len(self._cpa_accounts(spec)))
        failures = 0
        tried_prefixes: set[str] = set()
        exhausted_prefixes: set[str] = set()
        session_key = scope_key(req.session_id, req.model_alias)
        role = _request_role(req)
        last_exc: _Retryable | None = None

        while True:
            now = time.time()
            # deadline 不只约束「等冷却」：换号之间也要检查，否则 N 个账号
            # 各自再吃一次完整 timeout ⇒ 单次客户端请求可拖到 N × timeout。
            if failures and now >= deadline:
                if last_exc is not None:
                    raise last_exc
                raise _Retryable(
                    "cpa_deadline", TIMEOUT, None,
                    f"{spec.id}: 换号总时长超过渠道超时 {spec.timeout_s:.0f}s",
                    status=504,
                )
            states = self._cpa_states(spec, decision.model, now)
            # 从现有请求生命周期取实时负载；到写入本次选择前不让出事件循环。
            if role == "super":
                for call in self._active_calls.values():
                    if call.get("cpa_group") == cp.group:
                        current = call["request_context"].get("_cpa_account")
                        if current in states:
                            states[current].live_calls += 1
            choice = affinity.select(
                session_key, cp.group, decision.model, states,
                now=now, attempt=failures, excluded=tried_prefixes,
                prefer_low_quota=(role == "sub"), prefer_few_bindings=(role == "super"),
            )

            if choice.prefix is None:
                if choice.all_accounts_exhausted:
                    # 所有账号都有明确 quota 证据时，不能把长冷却伪装成
                    # account_unavailable；这是唯一允许外层打开 PAYG 闸门的 CPA
                    # 本地判定。capacity/rate-limit/unknown 不会设置此字段。
                    exhausted = _Retryable(
                        "cpa_all_accounts_exhausted", "account_unavailable",
                        choice.wait_s if choice.wait_s > 0.0 else None,
                        f"{spec.id}: 所有 CPA 账号额度均已明确耗尽",
                        status=429,
                        diagnostic_code="local_account_cooldown", source="gateway",
                        account_scoped=True,
                    )
                    exhausted.all_accounts_exhausted = True
                    raise exhausted
                if choice.wait_s > 0.0:
                    # 短冷却（<=120s）由 affinity 返回 wait_s 而不是换号；
                    # 等到期后重选，仍是同一绑定。等待有截止，不把请求挂死。
                    if now + choice.wait_s > deadline:
                        if last_exc is not None:
                            raise last_exc
                        # 纯冷却挡住、本次请求一次都没打出去 ⇒ 这条腿在本次超时内
                        # 不可用。⛔ 不能报 RATE_LIMIT：它在救援类别里，外层会把它
                        # 从 tried 移除后**再撞同一条腿**（实测 2026-11-09：Opus 的
                        # 额度 5.6 天后重置，每个请求都先在这里空转 0.5~1s 才换腿）。
                        # 本地冷却不可重撞，也不是允许付费下沉的额度证据。
                        raise _Retryable(
                            "cpa_wait_timeout", "account_unavailable",
                            choice.wait_s,
                            f"{spec.id}: 账号冷却 {choice.wait_s:.1f}s 超过渠道超时，"
                            "按本请求不可用换下一条腿",
                            status=429,
                            diagnostic_code="local_account_cooldown", source="gateway",
                            account_scoped=True,
                        )
                    await asyncio.sleep(choice.wait_s)
                    continue
                if last_exc is not None:
                    # 真实账号错误仍交给外层择路，不制造本地占位故障。
                    raise last_exc
                auth_blocked = bool(states) and all(
                    state.disabled or state.invalid for state in states.values()
                )
                raise _Retryable(
                    "no_cpa_account", AUTH if auth_blocked else "account_unavailable", None,
                    f"{spec.id}: 没有可用 CPA 账号（禁用、耗尽或模型不可用）",
                    status=401 if auth_blocked else 429,
                    source="gateway", account_scoped=True,
                )

            prefix = choice.prefix
            req.request_context["_cpa_account"] = prefix
            try:
                result = await asyncio.wait_for(
                    self._invoke_once(
                        decision, protocol, body, req,
                        wire_model=f"{prefix}/{decision.model}",
                    ),
                    timeout=max(0.0, deadline - time.time()),
                )
            except asyncio.TimeoutError as exc:
                raise _Retryable(
                    "cpa_deadline", TIMEOUT, None,
                    f"{spec.id}: 换号总时长超过渠道超时 {spec.timeout_s:.0f}s",
                    status=504,
                ) from exc
            except _Retryable as exc:
                # 本地凭据缺失 / 网关自己的预占拒绝 / 空文本都不是账号问题：
                # 换号只会把同一把错误 key 重试 N 次，还可能污染账号冷却。
                if exc.reason in _CPA_NO_ACCOUNT_FAILOVER:
                    raise
                exc.account_scoped = True
                if exc.error_class == QUOTA_EXHAUSTED:
                    exhausted_prefixes.add(prefix)
                    exc.all_accounts_exhausted = len(exhausted_prefixes) == max_failures
                # 末账号的额度错误不能覆盖同池另一账号的可恢复削峰。
                if last_exc is None or last_exc.error_class != CAPACITY_SHED:
                    last_exc = exc
                # 请求截止只限制本次等待，不改变上游真实的账户恢复时间。
                cooldown_until = affinity.note_failure(
                    cp.group, prefix, decision.model, exc.error_class,
                    exc.retry_after_s,
                )
                transient_wait = (
                    exc.error_class in {RATE_LIMIT, SERVER_ERROR}
                    and cooldown_until - time.time() <= SHORT_COOLDOWN_MAX_S
                )
                # CAPACITY_SHED 表示该账号当前并发槽被上游削峰；即使 CPA 给出的
                # 冷却很短，也不能在同一请求内等待后再次撞同一账号。外层路由已经
                # 将这种失败定义为「本轮不可重撞」，这里必须把语义传递到账号层，
                # 否则单个健康账号会连续等 15s 重试，最终把 429 误放大为 503。
                if (not transient_wait or exc.error_class == CAPACITY_SHED
                        or exc.error_class in {QUOTA_EXHAUSTED, AUTH, REGION_BLOCKED}):
                    tried_prefixes.add(prefix)
                failures += 1
                if failures >= max_failures:
                    raise last_exc
                req.request_context.pop("_cpa_account", None)
                continue

            result.account = prefix
            if result.stream is None:
                affinity.note_success(cp.group, prefix, decision.model)
                return result
            # 流式：_invoke_stream 只 prime 了首包，**整流是否成功**要等消费结束。
            # ⛔ 打开流就 note_success 会把「半截断开」误记成账号健康。
            result.stream = self._note_cpa_stream(
                result.stream, cp.group, prefix, decision.model
            )
            await result.stream.__anext__()
            return result

    async def _note_cpa_stream(
        self, stream: AsyncIterator[bytes], group: str, prefix: str, model: str
    ) -> AsyncIterator[bytes]:
        """消费结束后才清账号冷却；中途异常/客户端断开不算成功。"""
        completed = False
        try:
            # 内部启动哨兵：提前步进生成器，未消费时关闭也能向下级传递 aclose
            yield b""
            async for chunk in stream:
                yield chunk
            completed = True
        finally:
            if hasattr(stream, "aclose"):
                await stream.aclose()
            if completed and self._cpa_affinity is not None:
                self._cpa_affinity.note_success(group, prefix, model)

    def _cpa_states(
        self, spec: ProviderSpec, model: str, now: float
    ) -> dict[str, AccountState]:
        """把最近一次 CPA 官方读数变成选账号输入。

        读数缺失或 stale ⇒ `remaining_fraction=None`（unknown），⛔ 不填 1.0：
        「没读到」不是「满额」。disabled 来自采集器的显式判定，原样保留。
        """
        cp = spec.cliproxy
        assert cp is not None
        read = self._cpa_reads.get((cp.group, model))
        stale_after = (
            spec.usage.stale_after_s
            if spec.usage is not None and spec.usage.stale_after_s is not None
            else self.cfg.control.official_stale_s
        )
        states: dict[str, AccountState] = {}
        for prefix in self._cpa_accounts(spec):
            windows = self._account_windows(read, prefix)
            fresh_windows = [
                window for window in windows.values()
                if now - (window.observed_at if window.observed_at is not None
                          else read.fetched_at) <= stale_after
            ]
            # 一个已耗尽的窗口足以拒绝账户；一个健康窗口不代表所有窗口都健康。
            exhausted = [window for window in windows.values()
                         if window.percent >= self.cfg.control.admit_max_percent
                         and (window.reset_at is None or window.reset_at > now)]
            complete = len(fresh_windows) == len(windows) and bool(windows)
            if spec.usage is not None and spec.usage.format == "cpa_management":
                complete = complete and (
                    {"primary", "secondary"}.issubset(windows)
                    or prefix in getattr(read, "complete_accounts", set())
                )
            fraction = (min(window.headroom for window in fresh_windows)
                        if complete else None)
            if exhausted:
                fraction = min(window.headroom for window in exhausted)
            states[prefix] = AccountState(
                remaining_fraction=fraction,
                disabled=bool(read is not None and prefix in read.disabled),
                allowed=not exhausted and not (
                    read is not None and prefix in getattr(read, "unavailable", set())
                ),
                cooldown_until=max((window.reset_at or 0.0 for window in exhausted), default=0.0),
            )
        return states

    @staticmethod
    def _account_windows(read: Any, prefix: str) -> dict[str, Any]:
        if read is None:
            return {}
        value = read.accounts.get(prefix)
        if value is None:
            return {}
        return value if isinstance(value, dict) else {value.name: value}

    def account_pools(self, now: float | None = None) -> dict[str, Any]:
        """从实际 selector 输入投影账户状态；不刷新额度、不改变绑定。"""
        now = time.time() if now is None else now
        pools: dict[str, Any] = {}
        for spec in self.cfg.providers.values():
            cp = spec.cliproxy
            is_codex = spec.usage is not None and spec.usage.format == "cpa_management"
            if cp is None and not is_codex:
                continue
            model = next(iter(spec.models))
            read = (self._cpa_reads.get((cp.group, model)) if cp is not None
                    else self._usage_reads.get(spec.ledger_key))
            stale_after = (spec.usage.stale_after_s if spec.usage is not None
                           and spec.usage.stale_after_s is not None
                           else self.cfg.control.official_stale_s)
            if cp is not None and self._cpa_affinity is not None:
                rows = self._cpa_affinity.snapshot(
                    cp.group, model, self._cpa_states(spec, model, now), now=now,
                )
            else:
                # 旧 runtime 未配置唯一前缀，不能声称网关已经锁定账户。
                import hashlib
                rows = [{"id": prefix, "remaining_fraction": None,
                         "eligible": False, "reason": "unmanaged",
                         "cooldown_until": None, "cooldown_remaining_s": 0,
                         "bindings": 0}
                        for prefix in (read.accounts if read is not None else {})]
            for row in rows:
                prefix = row["id"]
                windows = self._account_windows(read, prefix)
                row["windows"] = []
                for name, window in windows.items():
                    observed = window.observed_at if window.observed_at is not None else read.fetched_at
                    row["windows"].append({
                        "window": spec.usage.mapped(name) if spec.usage else name,
                        "headroom": window.headroom,
                        "official_percent": window.percent,
                        "reset_in_s": None if window.reset_at is None else max(0.0, window.reset_at - now),
                        "source": "official_api", "fetched_at": observed,
                        "stale": now - observed > stale_after,
                    })
                row["stale"] = any(window["stale"] for window in row["windows"])
                row["note"] = (getattr(read, "notes", {}).get(prefix)
                               or getattr(read, "errors", {}).get(prefix)) if read else None
                if cp is None:
                    # Legacy management IDs may be credential filenames containing email.
                    row["id"] = "c-" + hashlib.sha256(prefix.encode()).hexdigest()[:16]
            pools[spec.id] = {
                "group": cp.group if cp is not None else spec.ledger_key,
                "model": model, "managed": cp is not None,
                "policy": "healthy-sticky; quota-aware; model-scoped cooldown; no cooldown probes"
                          if cp is not None else "CPA native scheduling; gateway account binding unmanaged",
                "accounts": rows,
            }
        return pools

    async def _invoke_once(
        self, decision: Decision, protocol: str, body: dict, req: GatewayRequest,
        *, wire_model: str | None = None,
    ) -> EngineResult:
        spec = decision.provider
        # 凭据缺失是**配置错误**，不是上游故障：必须先走可重试路径换下一条腿。
        # 放在 `prepare` 里抛 RuntimeError 会直接穿到 ASGI，变成 500 —— 实测
        # 2026-11-02：proxy.env 的 `API_KEY` 被写成 `cdAPI_KEY`，smart-cc 每次
        # 都在 antigravity_gemini 上 500，后面的 Opus / DeepSeek 兜底一次都没走到，
        # 客户端只看到「还有额度却一直 500」。放在这里也避开了额度预占泄漏
        # （reserve 在 prepare 之前）。
        api_key = self.cfg.api_key(spec)
        if not api_key:
            log.warning("凭据缺失 provider=%s env=%s（跳过该腿，换下一条）",
                        spec.id, spec.api_key_env or "api_key")
            raise _Retryable(
                "missing_credential", AUTH, None,
                f"{spec.id}: 环境变量 {spec.api_key_env or 'api_key'} 未设置",
                status=401,
            )
        # 出口协议：None / 与入口相同 = 同协议直通（旧行为，字节原样转发）；
        # 不同 = 经 IR + codec 转换（provider 上显式 translate: true 才会出现）。
        outbound_proto = decision.protocol or protocol
        translating = outbound_proto != protocol
        ctx = MiddlewareContext(
            request_id=req.request_id,
            session_id=req.session_id,
            protocol=protocol,
            provider_id=spec.id,
            model=decision.model,
        )
        in_codec = out_codec = None
        ireq = None
        if translating:
            in_codec = codec_for(protocol)
            out_codec = codec_for(outbound_proto)
            try:
                ireq = self.middleware.request(ctx, in_codec.read(body))
            except (AttributeError, TypeError, ValueError, OverflowError) as exc:
                raise _Fatal(400, "invalid_request", f"请求字段无法解析：{exc}") from exc
            # 工具交换不变式：孤儿/重复结果发出去会被上游 400；Anthropic 还必须
            # 用它的合法 id 字符集（可逆编码，客户端收回来的仍是自己的 id）。
            ireq.messages, dropped_tools = core_tools.repair(ireq.messages)
            if dropped_tools:
                log.info(
                    "跨协议翻译 provider=%s 丢弃无法配对的工具结果：%s",
                    spec.id, ", ".join(dropped_tools[:8]),
                )
            if outbound_proto == "anthropic":
                # OpenAI reasoning_content 没有 Anthropic 签名，不能作为 thinking 回放。
                ireq.messages = [
                    replace(message, parts=[
                        part for part in message.parts
                        if part.kind != "thinking" or part.signature
                    ])
                    for message in ireq.messages
                ]
                ireq.messages = core_tools.sanitize_ids(ireq.messages)
            # 不能静默丢语义：无法在出口协议表达的字段必须留痕。
            lost = fidelity_losses(ireq, outbound_proto)
            if lost:
                log.info(
                    "跨协议翻译 provider=%s %s→%s 无法表达：%s",
                    spec.id, protocol, outbound_proto, describe_losses(lost),
                )

        adapter = self._adapter_for(decision, api_key, () if translating else req.claude_cache_headers)
        if adapter.protocol != outbound_proto:
            raise _Fatal(
                502, "protocol_mismatch",
                f"出口协议是 {outbound_proto}，但 {spec.id} 的适配器是 {adapter.protocol}",
            )

        # 会话 id 要一路带到出站头：有些渠道（OpenCode Go 的 x-opencode-session）
        # 靠它做路由与 prompt 缓存，缺了直接 400。网关本来就有会话概念，
        # 顺手把它发出去，不需要 Agent 侧做任何事。
        # query 同理必须原样带走：Claude Code 发的是 `POST /v1/messages?beta=true`，
        # 丢掉这一截不报错，只是上游的 beta 能力悄悄不生效。
        # 推理模型的 max_tokens 同时包含 thinking 和可见答案；流式请求若预算过小，
        # 上游会合法返回 200 + 只有 thinking，客户端随后显示「Empty text removed」。
        # 流已经开始后无法换 provider，因此在发出首字节前给推理模型留出最小答案空间。
        model_spec = spec.models.get(decision.model)
        # 跨协议时预算要写在 IR 上，再由出口 codec 渲染；同协议仍是原 body。
        if translating:
            requested_max = ireq.max_tokens
            if (
                req.stream
                and model_spec is not None
                and "reasoning" in model_spec.capabilities
                and isinstance(requested_max, int)
                and 0 < requested_max < MIN_STREAM_REASONING_MAX_TOKENS
            ):
                ireq.max_tokens = MIN_STREAM_REASONING_MAX_TOKENS
            outbound_body = out_codec.build(ireq, decision.model if wire_model is None else wire_model)
        else:
            outbound_body = body
            requested_max = body.get("max_tokens")
            if (
                req.stream
                and model_spec is not None
                and "reasoning" in model_spec.capabilities
                and isinstance(requested_max, int)
                and 0 < requested_max < MIN_STREAM_REASONING_MAX_TOKENS
            ):
                outbound_body = dict(body)
                outbound_body["max_tokens"] = MIN_STREAM_REASONING_MAX_TOKENS
        ok, why = self.quota.can_reserve(spec, req.estimated_usage)
        if not ok:
            raise _Retryable("quota_reserved_away", "quota_reserved_away", None, why,
                             status=429)
        client = await self._client_for(spec)
        rid = self.quota.reserve(spec, req.estimated_usage)
        t0 = time.time()

        # ⛔ prepare 使用 wire model；Decision.model 始终是公开模型名。
        # 它在预占之后、真正发请求之前，任何异常都必须把冻结额度退回。
        outbound_model = decision.model if wire_model is None else wire_model

        if req.stream:
            try:
                call = adapter.prepare(
                    outbound_body, outbound_model, True, req.session_id, req.query
                )
                translator = None
                if translating:
                    translator = StreamTranslator.build(
                        out_codec, in_codec, decision.model, self.middleware, ctx
                    )
            except BaseException:
                self.quota.release(rid)
                raise
            return await self._invoke_stream(
                adapter, call, spec, decision.model, req, rid, t0, decision.reason,
                translator=translator,
            )

        # ⭐ 只出 thinking、没有可见 text（`stop_reason=max_tokens`）是**预算问题**，
        # 不是渠道故障：同一个渠道把 max_tokens 调大就能出话。实测（2026-10-24）：
        # Claude Code 的小请求把每条腿都打成 empty_text，各记一次失败 ⇒ 四条腿
        # 全部熔断冷却 ⇒ 粘滞会话 503 `status=cooldown`。
        # ⇒ 先在**本渠道**上加预算重试（最多两档），仍空才换渠道，且 empty_text
        #   不计入熔断（`NO_COUNT`）。
        base_max = outbound_body.get("max_tokens")
        bump = 0
        while True:
            try:
                call = adapter.prepare(
                    outbound_body, outbound_model, False, req.session_id, req.query
                )
            except BaseException:
                self.quota.release(rid)
                raise
            try:
                req.diagnostics.upstream_attempted = True
                resp = await client.post(call.url, headers=call.headers,
                                         content=call.body, timeout=spec.timeout_s)
            except asyncio.CancelledError:
                self.quota.release(rid)
                raise
            except httpx.TimeoutException as exc:
                self.quota.release(rid)
                self._log(req, spec, decision.model, 504, "timeout",
                          time.time() - t0, None, 0.0, decision.reason)
                raise _Retryable("timeout", "timeout", None, str(exc), status=504) from exc
            except _TRANSPORT_ERRORS as exc:
                self.quota.release(rid)
                self._log_transport(spec, "post", exc)
                self._log(req, spec, decision.model, 502, "server_error",
                          time.time() - t0, None, 0.0, decision.reason)
                raise _Retryable("connect_error", "server_error", None, str(exc)) from exc

            latency = time.time() - t0
            payload = _safe_json(resp.content)
            # classify_error 对 200 固定返回 ok；不要只为取前缀完整解码大回复。
            eclass = classify_error(
                resp.status_code, payload,
                "" if resp.status_code == 200 else resp.text[:500],
            )
            self._record_headers(spec, resp.headers)

            if eclass != "ok":
                self.quota.release(rid)
                err_text = _err_text(payload, resp.text)
                retry_after = _named_retry_after(
                    resp.status_code, resp.headers, payload, err_text
                )
                if retry_after is None and eclass == QUOTA_EXHAUSTED:
                    retry_after = retry_after_from_text(err_text)
                eclass = self._effective_class(spec, eclass, err_text)
                if eclass in FATAL_CLIENT:
                    log.warning("上游拒绝 provider=%s status=%s class=%s: %s",
                                spec.id, resp.status_code, eclass, err_text[:300])
                    self.router.on_error(spec, eclass, retry_after)
                    self._log(req, spec, decision.model, resp.status_code, eclass,
                              latency, None, 0.0, decision.reason)
                    raise _Fatal(resp.status_code, eclass, err_text)
                log.warning("上游错误 provider=%s status=%s class=%s: %s",
                            spec.id, resp.status_code, eclass, err_text[:300])
                self._log(req, spec, decision.model, resp.status_code, eclass, latency, None, 0.0, decision.reason)
                raise _Retryable(eclass, eclass, retry_after, err_text,
                                 status=self._client_status(resp.status_code, eclass))

            # 跨协议时「回复」来自出口协议，先折成 IR 再渲染成客户端的协议。
            ir_result = None
            if translating:
                # ⛔ 解析 + 渲染都在**结算之前**，且失败必须退回预占：
                #    一个形状异常的上游 200 不该变成 500，也不该留下 open_reservations。
                try:
                    if not isinstance(payload, dict):
                        raise ValueError("上游 200 的正文不是 JSON object")
                    ir_result = out_codec.read_response(payload)
                    ir_result = self.middleware.result(ctx, ir_result)
                    # 翻译可能丢弃无法表示的服务端工具块，不能仅凭 IR 判定可以重发。
                    thinking_only = _ir_thinking_only(ir_result) and (
                        outbound_proto != PROTOCOL_ANTHROPIC or _thinking_only_truncation(payload)
                    )
                    # 未签名的推理块不能发给 Anthropic 客户端：官方会校验签名，
                    # 一旦被回放就是 400。跨协议一律丢弃（不伪造签名）。
                    if in_codec.protocol == "anthropic" and out_codec.protocol != "anthropic":
                        kept = [
                            p for p in ir_result.parts
                            if not (p.kind == "thinking" and not p.signature)
                        ]
                        if len(kept) != len(ir_result.parts):
                            log.info(
                                "跨协议翻译 provider=%s 丢弃无签名推理块 %d 个",
                                spec.id, len(ir_result.parts) - len(kept),
                            )
                            ir_result = replace(ir_result, parts=kept)
                    # 没读到 usage 时写 None（未知），⛔ 不补零冒充「实测 0」。
                    reply_usage = (
                        usage_to_ledger(ir_result.usage)
                        if ir_result.saw_usage else None
                    )
                    body_out = in_codec.render(ir_result, decision.model)
                except Exception as exc:
                    self.quota.release(rid)
                    log.warning(
                        "上游回复无法翻译 provider=%s status=%s: %s",
                        spec.id, resp.status_code, resp.text[:200],
                    )
                    raise _Retryable(
                        "bad_upstream_reply", SERVER_ERROR, None,
                        f"上游 200 回复无法解析为 {outbound_proto}：{exc}",
                        status=502,
                    ) from exc
            else:
                thinking_only = _thinking_only_truncation(payload)
                try:
                    reply_usage = adapter.parse_usage(payload)
                except (TypeError, ValueError, OverflowError):
                    # 用量未知不等于正文失败；沿用估计结算，不重放有效生成。
                    log.warning("上游用量无法解析 provider=%s；保留 unknown 并按估计结算", spec.id)
                    reply_usage = None
                body_out = (
                    payload if isinstance(payload, dict) else {"raw": resp.text}
                )

            if outbound_proto == PROTOCOL_RESPONSES and (
                not isinstance(payload, dict) or payload.get("object") != "response"
                or payload.get("status") not in {"completed", "incomplete"}
                or payload.get("error") is not None
            ):
                # 200 内的失败/未知生成状态不能变成成功，也不能触发跨目标重放。
                amount = self.quota.settle(rid, spec, reply_usage, req.estimated_usage)
                self._log(req, spec, decision.model, 502, SERVER_ERROR,
                          latency, reply_usage, amount, decision.reason)
                raise _Fatal(502, "upstream_response_failed", "上游 Responses 未返回有效终态；不会重放请求")

            if thinking_only:
                # 有效推理输出仍消耗上游额度；重试不能把上一发的真实用量退掉。
                amount = self.quota.settle(rid, spec, reply_usage, req.estimated_usage)
                # 每条真实上游响应都必须留一行：bump 重试会 continue、终态会
                # raise，两条路径都不能吞掉这次 200+thinking-only 的 usage。
                self._log(req, spec, decision.model, resp.status_code, EMPTY_TEXT,
                          latency, reply_usage, amount,
                          decision.reason)
                if isinstance(base_max, int) and base_max > 0 and bump < 2:
                    if not spec.is_plan and not spec.is_free:
                        # 上一发已结算；内部预算重试同样不能越过显式钱闸或换目标重放。
                        allowed, why = self.lifecycle.can_accept_new_session(spec)
                        if not allowed:
                            raise _Fatal(429, "payg_hard_limit", why)
                    bumped = (max(base_max * 4, 1024) if bump == 0
                              else max(base_max * 16, 4096))
                    if translating:
                        ireq.max_tokens = bumped
                        outbound_body = out_codec.build(ireq, outbound_model)
                    else:
                        outbound_body = dict(outbound_body)
                        outbound_body["max_tokens"] = bumped
                    bump += 1
                    ok, why = self.quota.can_reserve(spec, req.estimated_usage)
                    if not ok:
                        raise _Retryable("quota_reserved_away", "quota_reserved_away", None,
                                         why, status=429)
                    rid = self.quota.reserve(spec, req.estimated_usage)
                    continue
                raise _Retryable(
                    "empty_text", EMPTY_TEXT, None,
                    "上游在 max_tokens 内只生成 thinking，没有可见 text",
                    status=502,
                )

            usage = reply_usage
            amount = self.quota.settle(rid, spec, usage, req.estimated_usage)
            self.router.on_success(spec, latency)
            self._log(req, spec, decision.model, resp.status_code, "ok", latency, usage, amount, decision.reason)
            return EngineResult(status=resp.status_code, body=body_out)

    async def _invoke_stream(
        self, adapter, call, spec: ProviderSpec, model: str, req: GatewayRequest,
        rid: str, t0: float, reason: str,
        *, translator: StreamTranslator | None = None,
    ) -> EngineResult:
        """流式调用。

        ⚠️ 关键：**先取到第一个字节再返回**。一旦 StreamingResponse 开始向客户端
        发头，就没法再换 provider 了；把首包拉进来，失败就能在 handle() 里正常重试。
        首包之后出错则一律让请求失败 —— 半截换 provider 会产生重复文本/坏 tool call。
        """
        client = await self._client_for(spec)
        try:
            ctx = client.stream("POST", call.url, headers=call.headers, content=call.body,
                                timeout=spec.timeout_s)
            req.diagnostics.upstream_attempted = True
            resp = await ctx.__aenter__()
        except asyncio.CancelledError:
            self.quota.release(rid)
            raise
        except _TRANSPORT_ERRORS as exc:
            self.quota.release(rid)
            self._log_transport(spec, "stream_open", exc)
            self._log(req, spec, model, 502, "server_error",
                      time.time() - t0, None, 0.0, reason)
            raise _Retryable("connect_error", "server_error", None, str(exc)) from exc

        if resp.status_code >= 400:
            try:
                raw = await resp.aread()
            except asyncio.CancelledError:
                self.quota.release(rid)
                with contextlib.suppress(Exception):
                    await ctx.__aexit__(None, None, None)
                raise
            except _TRANSPORT_ERRORS as exc:
                # 连**错误体**都读不下来 ⇒ 这条腿的处置与连不上没有区别
                self.quota.release(rid)
                with contextlib.suppress(Exception):
                    await ctx.__aexit__(None, None, None)
                self._log_transport(spec, "read_error_body", exc)
                self._log(req, spec, model, 502, "server_error",
                          time.time() - t0, None, 0.0, reason)
                raise _Retryable("error_body_unreadable", "server_error", None,
                                 str(exc)) from exc
            await ctx.__aexit__(None, None, None)
            payload = _safe_json(raw)
            text = raw[:500].decode("utf-8", "replace")
            eclass = classify_error(resp.status_code, payload, text)
            self.quota.release(rid)
            err_text = _err_text(payload, raw.decode("utf-8", "replace"))
            retry_after = _named_retry_after(
                resp.status_code, resp.headers, payload, err_text
            )
            if retry_after is None and eclass == QUOTA_EXHAUSTED:
                retry_after = retry_after_from_text(err_text)
            eclass = self._effective_class(spec, eclass, err_text)
            latency = time.time() - t0
            if eclass in FATAL_CLIENT:
                log.warning("上游拒绝 provider=%s status=%s class=%s: %s",
                            spec.id, resp.status_code, eclass, err_text[:300])
                self.router.on_error(spec, eclass, retry_after)
                self._log(req, spec, model, resp.status_code, eclass,
                          latency, None, 0.0, reason)
                raise _Fatal(resp.status_code, eclass, err_text)
            log.warning("上游错误 provider=%s status=%s class=%s: %s",
                        spec.id, resp.status_code, eclass, err_text[:300])
            self._log(req, spec, model, resp.status_code, eclass,
                      latency, None, 0.0, reason)
            raise _Retryable(eclass, eclass, retry_after, err_text,
                             status=self._client_status(resp.status_code, eclass))

        ait = resp.aiter_bytes()
        prime: list[bytes] = []
        primed_bytes = 0
        usage_collector = adapter.stream_usage_collector() if translator is None else None
        # 只给重写了整流解析的旧适配器保留有界正文捕获；内置适配器只累计用量。
        captured = bytearray() if translator is None and usage_collector is None else None
        # 直通只观察事件，输出仍是原始字节；翻译复用同一个收集器。
        observer = translator.collector if translator is not None else Collector(capture_parts=False)
        splitter = SSESplitter()
        responses_state = ResponsesStreamState() if adapter.protocol == PROTOCOL_RESPONSES else None
        saw_events = False
        saw_terminal = False

        def consume(chunk: bytes) -> list[bytes]:
            nonlocal saw_events, saw_terminal
            if translator is not None:
                frames = translator.feed(chunk)
                saw_events = translator.saw_events
                return frames
            for data in splitter.feed(chunk):
                saw_events = True
                if usage_collector is not None:
                    usage_collector.add(data)
                event = responses_state.observe(data) if responses_state is not None else _stream_error_event(data)
                saw_terminal = saw_terminal or _stream_terminal(adapter.protocol, data)
                if event is not None:
                    observer.add(event)
            return [chunk]

        while not prime or not saw_events:
            try:
                chunk = await ait.__anext__()
            except StopAsyncIteration:
                break
            except asyncio.CancelledError:
                self.quota.release(rid)
                with contextlib.suppress(Exception):
                    await ctx.__aexit__(None, None, None)
                raise
            except _TRANSPORT_ERRORS as exc:
                self.quota.release(rid)
                with contextlib.suppress(Exception):
                    await ctx.__aexit__(None, None, None)
                self._log_transport(spec, "stream_prime", exc)
                self._log(req, spec, model, 502, "server_error",
                          time.time() - t0, None, 0.0, reason)
                raise _Retryable("stream_open_error", "server_error", None, str(exc)) from exc
            if chunk:
                primed_bytes += len(chunk)
                if captured is not None:
                    captured.extend(chunk[:max(0, MAX_STREAM_CAPTURE - len(captured))])
                try:
                    prime.extend(consume(chunk))
                    if observer.error is not None:
                        status, eclass = _stream_error_status(observer.error)
                        if responses_state is not None:
                            raise _Fatal(status, observer.error.code, observer.error.text)
                        raise _Retryable(
                            "stream_error", eclass, observer.error.wait,
                            observer.error.text or observer.error.code, status=status,
                        )
                    if not saw_events and primed_bytes >= MAX_STREAM_CAPTURE:
                        raise ValueError("上游没有可解析的 SSE 事件")
                except Exception as exc:
                    failed_usage = usage_collector.usage if responses_state is not None and usage_collector is not None else None
                    if responses_state is not None:
                        failed_amount = self.quota.settle(rid, spec, failed_usage, req.estimated_usage)
                    else:
                        self.quota.release(rid)
                        failed_amount = 0.0
                    with contextlib.suppress(Exception):
                        await ctx.__aexit__(None, None, None)
                    failure = exc if isinstance(exc, (_Retryable, _Fatal)) else _Retryable(
                        "bad_upstream_stream", SERVER_ERROR, None, str(exc), status=502
                    )
                    self._log(req, spec, model, failure.status, failure.error_class,
                              time.time() - t0, failed_usage, failed_amount, reason)
                    if failure is exc:
                        raise
                    raise failure from exc

        settled = False

        async def gen() -> AsyncIterator[bytes]:
            nonlocal settled, saw_terminal
            status, eclass = 200, "ok"
            try:
                # 内部启动哨兵：提前步进生成器，使消费者尚未开始时调用 aclose 也能触发 finally 释放额度
                yield b""
                for frame in prime:
                    yield frame
                async for chunk in ait:
                    if chunk:
                        if captured is not None:
                            captured.extend(chunk[:max(0, MAX_STREAM_CAPTURE - len(captured))])
                        for frame in consume(chunk):
                            yield frame
                        if observer.error is not None:
                            status, eclass = _stream_error_status(observer.error)
                            raise _StreamFailure("upstream_error", f"上游流内错误：{observer.error.text}")
                if translator is not None:
                    final_frames = translator.finish()
                    if not translator.complete and observer.error is None:
                        raise _StreamFailure("missing_terminal", "上游 SSE 未给出结束事件即断流")
                    for frame in final_frames:
                        yield frame
                else:
                    for data in splitter.flush():
                        if usage_collector is not None:
                            usage_collector.add(data)
                        event = responses_state.observe(data) if responses_state is not None else _stream_error_event(data)
                        saw_terminal = saw_terminal or _stream_terminal(adapter.protocol, data)
                        if event is not None:
                            observer.add(event)
                    if responses_state is not None and not responses_state.terminal and observer.error is None:
                        raise _StreamFailure("missing_terminal", "Responses SSE 缺少终态；不重放请求")
                    if (adapter.protocol in {PROTOCOL_ANTHROPIC, PROTOCOL_OPENAI}
                            and not saw_terminal and observer.error is None):
                        raise _StreamFailure("missing_terminal", "上游 SSE 缺少终态；不重放请求")
                if observer.error is not None:
                    status, eclass = _stream_error_status(observer.error)
                    raise _StreamFailure("upstream_error", f"上游流内错误：{observer.error.text}")
            except asyncio.CancelledError:
                status, eclass = 499, "cancelled"
                raise
            except GeneratorExit:
                status, eclass = 499, "cancelled"
                raise
            except _TRANSPORT_ERRORS as exc:
                status, eclass = 502, "server_error"
                self._log_transport(spec, "stream_mid", exc)
                raise _StreamFailure("transport", "流式传输中断（provider 已锁定，不再切换）") from exc
            except Exception:
                if eclass == "ok":
                    status, eclass = 502, SERVER_ERROR
                raise
            finally:
                latency = time.time() - t0
                if not settled:
                    settled = True
                    if translator is not None:
                        usage = (
                            usage_to_ledger(translator.usage)
                            if translator.saw_usage else None
                        )
                    elif usage_collector is not None:
                        # 也覆盖无终止空行的末帧和取消时已读到的完整 JSON。
                        for data in splitter.flush():
                            usage_collector.add(data)
                        usage = usage_collector.usage
                    else:
                        usage = adapter.usage_from_stream(bytes(captured))
                    amount = self.quota.settle(rid, spec, usage, req.estimated_usage)
                    if eclass == "ok":
                        self.router.on_success(spec, latency)
                        if usage is None:
                            self._record_headers(spec, resp.headers)
                    elif eclass != "cancelled":
                        prefix = req.request_context.get("_cpa_account")
                        if spec.cliproxy and prefix and self._cpa_affinity is not None:
                            # 首包之后也只冷却实际失败的账号，不能封住同组并发会话。
                            self._cpa_affinity.note_failure(spec.cliproxy.group, prefix, model, eclass)
                        else:
                            self.router.on_error(spec, eclass)
                    # reason 用**选路时**那一个，⛔ 不要写成字面量 "stream"：这个
                    # 字段是「为什么是它」，写成传输形态等于把病因字段填成噪声
                    # （实测：流式请求在 /admin/health 里一律读成 reason="stream"，
                    # 于是「为什么这次落到兜底」在这张表里查不出来）。
                    self._log(req, spec, model, status, eclass, latency, usage, amount,
                              reason)
                await ctx.__aexit__(None, None, None)

        if not prime:
            self.quota.release(rid)
            await ctx.__aexit__(None, None, None)
            self._log(req, spec, model, 502, SERVER_ERROR, time.time() - t0,
                      None, 0.0, reason)
            raise _Retryable("empty_stream", SERVER_ERROR, None, "上游 SSE 没有可用事件", status=502)

        stream = gen()
        await stream.__anext__()
        return EngineResult(status=200, stream=stream)

    # ------------------------------------------------------------------ 辅助

    def _adapter_for(
        self, decision: Decision, api_key: str, claude_cache_headers: tuple[tuple[str, str], ...],
    ):
        """按 Decision 的出口协议选适配器。

        普通腿：沿用 `spec.adapter`（旧行为，含自定义适配器）。
        声明了 `protocols` 的腿：用**该协议的适配器类** + 覆盖后的 base_url，
        这样同一个 provider/同一把 key 可以原生说两种协议。
        """
        spec = decision.provider
        if claude_cache_headers and spec.cliproxy is not None and spec.cliproxy.discovers_codex:
            # 仅本次适配器可见；不覆盖显式配置，不修改共享 provider 或重试目标。
            configured = {name.lower() for name in spec.headers}
            extra = {name: value for name, value in claude_cache_headers if name not in configured}
            if extra:
                spec = replace(spec, headers={**spec.headers, **extra})
        if decision.base_url:
            cls = REGISTRY.get(decision.protocol or "")
            if cls is None:
                raise _Fatal(
                    502, "protocol_mismatch",
                    f"{spec.id}: 没有 {decision.protocol!r} 协议的适配器；"
                    f"可用：{sorted(REGISTRY)}",
                )
            return cls(replace(spec, base_url=decision.base_url), api_key)
        return build_adapter(spec, api_key)

    def _log_transport(self, spec: ProviderSpec, where: str, exc: BaseException) -> None:
        """传输层异常留痕。

        ⚠️ 它印的是**被兜住的真实异常类型**，不是一句「连接失败」：这一类里最容易
        被读错的就是 `ssl.SSLError`（出口/代理坏了）与 `httpx.ConnectError`
        （对端没起）——两者的处置完全不同，而它们在「网关报 5xx」这个现象上同形。
        """
        log.warning("上游传输层异常 provider=%s where=%s type=%s: %s",
                    spec.id, where, type(exc).__name__, exc, exc_info=True)

    def _effective_class(self, spec: ProviderSpec, eclass: str, err_text: str) -> str:
        """纠正代理包装的认证失效、短暂 OAuth 401 与容量削峰。"""
        if spec.cliproxy is not None and eclass == SERVER_ERROR:
            text = err_text.lower()
            # CPA 的会话槽削峰有时以 503/session_capacity 返回；它是账号级
            # 瞬时容量，不是 provider 故障或额度耗尽，必须在本请求内换账号。
            if "active session limit reached" in text or "session_capacity" in text:
                return CAPACITY_SHED
            # 单独的 no auth available 也可能是临时冷却。只有明确的内层认证拒绝才按账号隔离。
            if "no auth available" in text and (
                "refresh_token_invalidated" in text or "last upstream error: unauthorized:" in text
            ):
                return AUTH
        if (
            eclass == AUTH
            and spec.usage is not None
            and spec.usage.live_readout
            and "Make sure Antigravity is running with a valid token" in err_text
        ):
            # Antigravity 代理的 Google token refresh 竞态会偶发 401；现场曾仅有一次
            # 401，却让该模型腿进入 900s AUTH 熔断，而后续真实 POST 200。把这句特定的
            # OAuth token 错误当瞬时上游故障（≤120s breaker），静态 API_KEY 错误仍是 AUTH。
            return SERVER_ERROR
        if eclass in (QUOTA_EXHAUSTED, RATE_LIMIT) and self.router.capacity_shed(spec):
            # 上游把 `RESOURCE_EXHAUSTED` 包成 400；实时余量尚足时这是容量削峰，不是
            # 用户额度耗尽。改成内部 CAPACITY_SHED：这请求换腿一次，不重撞这条腿。
            return CAPACITY_SHED
        return eclass

    @staticmethod
    def _client_status(upstream_status: int, eclass: str) -> int:
        """交给客户端的状态码：限流/额度类一律 429（客户端会退避重试），其余照上游。

        ⚠️ 上游把 429 译成 400 的情况必须在这里纠正 —— 400 在客户端语义里是
        「你请求写错了」，重试没有意义，于是整条会话卡死（实测 2026-10-28：
        Antigravity 代理把 RESOURCE_EXHAUSTED 包装成 `400 invalid_request_error`）。
        """
        if eclass in (RATE_LIMIT, CAPACITY_SHED, QUOTA_EXHAUSTED):
            return 429
        return upstream_status

    def _record_headers(self, spec: ProviderSpec, headers: Any) -> None:
        hdrs = {k.lower(): v for k, v in headers.items()}
        self.quota.apply_headers(spec, hdrs)

    def _log(self, req, spec, model, status, eclass, latency, usage, amount, reason) -> None:
        provider = spec.id if isinstance(spec, ProviderSpec) else str(spec)
        model_name = model if isinstance(model, str) else ""
        ctx = req.request_context
        usage_known = usage is not None
        usage_dict = {
            "input_tokens": usage.input_tokens if usage else 0,
            "output_tokens": usage.output_tokens if usage else 0,
            "cache_read_tokens": usage.cache_read_tokens if usage else 0,
            "cache_write_tokens": usage.cache_write_tokens if usage else 0,
        }
        self.records.append(
            RequestRecord(
                ts=time.time(),
                session_id=req.session_id,
                alias=req.model_alias,
                provider=provider,
                model=model_name,
                status=status,
                error_class=eclass,
                latency_s=latency,
                usage=usage_dict,
                amount=amount,
                reason=reason,
                request_id=req.request_id,
                project_id=ctx.get("project_id"),
                mission_id=ctx.get("mission_id"),
                task_id=ctx.get("task_id"),
                run_id=ctx.get("run_id"),
                role=ctx.get("role"),
                account=ctx.get("_cpa_account"),
                usage_known=usage_known,
            )
        )
        # 持久流水与内存 deque 是**两套**读取面：前者供 /admin/requests 追溯，
        # 后者保持既有 stats 格式。usage 缺失时必须写 None，⛔ 不补零冒充已知。
        record = {
            "request_id": req.request_id,
            "ts": time.time(),
            "session_id": req.session_id,
            "alias": req.model_alias,
            "provider": provider,
            "model": model_name,
            "status": status,
            "error_class": eclass,
            "usage": usage_dict if usage_known else None,
            "usage_known": usage_known,
            "amount": amount if amount is not None else 0.0,
            "reason": reason,
        }
        for key in ("project_id", "mission_id", "task_id", "run_id", "role"):
            value = ctx.get(key)
            if value is not None:
                record[key] = value
        try:
            self.ledger.record_request(record)
        except Exception:  # noqa: BLE001 —— 审计写失败不能让正常请求失败
            log.warning(
                "请求流水写入失败 request_id=%s provider=%s",
                req.request_id, provider, exc_info=True,
            )

    def stats(self) -> dict:
        recs = list(self.records)
        by_provider: dict[str, dict] = {}
        for r in recs:
            d = by_provider.setdefault(
                r.provider,
                {"requests": 0, "errors": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
                 "input_tokens": 0, "output_tokens": 0, "amount": 0.0,
                 "usage_known_requests": 0, "usage_unknown_requests": 0},
            )
            d["requests"] += 1
            if r.error_class != "ok":
                d["errors"] += 1
            if r.usage_known:
                d["usage_known_requests"] += 1
                d["cache_read_tokens"] += r.usage["cache_read_tokens"]
                d["cache_write_tokens"] += r.usage["cache_write_tokens"]
                d["input_tokens"] += r.usage["input_tokens"]
                d["output_tokens"] += r.usage["output_tokens"]
            else:
                d["usage_unknown_requests"] += 1
            d["amount"] += r.amount
        for d in by_provider.values():
            d["usage_complete"] = d["usage_unknown_requests"] == 0
            # 账本的 input 不含缓存读写；写入是本次新计算的输入，不是命中。
            denom = d["input_tokens"] + d["cache_read_tokens"] + d["cache_write_tokens"]
            d["cache_hit_ratio"] = round(
                d["cache_read_tokens"] / denom, 4
            ) if denom else None
        now_mono = time.monotonic()
        active = [
            {
                "request_id": c["request_id"],
                "session": c["session_id"],
                "alias": c["model_alias"],
                "provider": c["provider_id"],
                "model": c["model"],
                "started_at": c["started_at"],
                "elapsed_s": max(0.0, now_mono - c["_monotonic_start"]),
                "stream": c["stream"],
                "phase": c["phase"],
                "reason": c["reason"],
                "account": c["request_context"].get("_cpa_account"),
            }
            for c in list(self._active_calls.values())
        ]
        return {
            "total_requests": len(recs),
            "by_provider": by_provider,
            "active": active,
            # 响应头只带得下**最终**那次决策，整条尝试链只有这里看得到 ——
            # 「为什么这次切了」全靠它，所以必须真的露出来，⛔ 不能只留在内存里。
            "recent": [
                {
                    "ts": round(r.ts, 3),
                    "session": r.session_id,
                    "alias": r.alias,
                    "provider": r.provider,
                    "model": r.model,
                    "status": r.status,
                    "error_class": r.error_class,
                    "latency_s": round(r.latency_s, 3),
                    "reason": r.reason,
                    "account": r.account,
                    # 追加字段，旧字段一个不删：排障时同一行就能拿到归因身份，
                    # 再到 /admin/requests 按 project/run/task 过滤查持久流水。
                    "request_id": r.request_id,
                    "project_id": r.project_id,
                    "mission_id": r.mission_id,
                    "task_id": r.task_id,
                    "run_id": r.run_id,
                    "role": r.role,
                    "usage_known": r.usage_known,
                }
                for r in recs[-50:]
            ],
            # 换过渠道的会话次数（每次 = 一次全额 cache miss）。它在这里露出来，
            # 是为了让「怎么老在换」有一个**机器算出来的**数，而不是感觉。
            "rebinds": self.router.rebinds,
            "ledger": self.ledger.stats(),
        }


# --------------------------------------------------------------------------- 内部异常

def _cpa_affinity_path(ledger_path: str | Path) -> Path:
    """CPA 粘滞库的默认落点：**已有 ledger 旁边**的 `.cpa-affinity.sqlite3`。

    ⛔ `ledger_path=":memory:"` 时无法派生持久路径：SQLite 的 `:memory:` 没有父目录，
    退化成当前目录下的同名磁盘文件等于悄悄改了语义。这里明确要求调用方提供
    持久 ledger 路径，或注入一个 `CpaAccountAffinity`。
    """
    raw = str(ledger_path)
    if raw == ":memory:":
        raise ValueError(
            "配置了 cliproxy（CPA 路径）但 ledger_path=':memory:'："
            "CPA 账号粘滞需要持久库，请提供持久 ledger_path，"
            "或注入 Gateway(cpa_affinity=...)"
        )
    return Path(raw).expanduser().parent / ".cpa-affinity.sqlite3"


def _attempt_reason(provider_id: str, exc: "_Retryable") -> str:
    """客户端看到的那一行落选理由：**带上游原话**。

    只写 `provider: invalid_request` 时，排障只能去翻 journal —— 实测（2026-10-29）
    客户端拿到的整条链是「deepseek_anthropic: invalid_request | …」，而真正的病因
    `The content[].thinking in the thinking mode must be passed back to the API`
    只存在于日志里。上游原话截 200 字、压成一行（它要进 HTTP 响应体与日志）。
    """
    detail = " ".join(str(exc)[:400].split())[:200]
    suffix = f"（{detail}）" if detail and detail != exc.reason else ""
    return f"{provider_id}: {exc.reason}{suffix}"


class _Retryable(Exception):
    """换一个 provider 可能就好的失败 —— 本次请求内记住它，然后接着试。"""

    def __init__(self, reason: str, error_class: str, retry_after_s: float | None,
                 detail: str = "", status: int = 502, *,
                 diagnostic_code: str | None = None, source: str | None = None,
                 account_scoped: bool = False) -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.error_class = error_class
        self.retry_after_s = retry_after_s
        self.status = status
        self.diagnostic_code = diagnostic_code
        self.source = source
        self.account_scoped = account_scoped
        self.all_accounts_exhausted = False


class _Fatal(Exception):
    def __init__(self, status: int, error_class: str, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.error_class = error_class
        self.reason = reason


# --------------------------------------------------------------------------- 工具

def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, str):
                parts.append(c)
            elif isinstance(c, dict):
                if c.get("type") == "text":
                    parts.append(str(c.get("text") or ""))
                elif "text" in c:
                    parts.append(str(c["text"]))
        return "".join(parts)
    return str(content)


def _has_image(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for c in content:
        if isinstance(c, dict):
            t = c.get("type")
            if t in ("image", "image_url", "input_image"):
                return True
            if t == "tool_result" and _has_image(c.get("content")):
                return True
    return False


def _thinking_only_truncation(payload: Any) -> bool:
    """识别 200 但只有 thinking 的推理模型截断响应。"""
    if not isinstance(payload, dict) or payload.get("stop_reason") != "max_tokens":
        return False
    content = payload.get("content")
    if not isinstance(content, list):
        return False
    # 只重试确定没有其它产物的推理截断。服务端工具可能已执行，未知块也不能当成空白。
    saw_thinking = False
    for block in content:
        if not isinstance(block, dict):
            return False
        if block.get("type") == "thinking":
            saw_thinking = True
        elif block.get("type") != "text" or block.get("text") != "":
            return False
    return saw_thinking


def _ir_thinking_only(result) -> bool:
    """IR 版的 thinking-only 截断判据（与 `_thinking_only_truncation` 同义）。

    两条判据必须同时存在：同协议直通读原始 JSON，跨协议只有 IR。
    它们回答的是同一个问题，所以任何一边改动都要同步另一边。
    """
    if result.stop != "max_tokens":
        return False
    return (any(p.kind == "thinking" for p in result.parts)
            and all(p.kind == "thinking" or (p.kind == "text" and not p.text) for p in result.parts))


def _stream_error_event(data: str) -> Event | None:
    """原生流只观察错误信封，不经语义 codec、更不重写字节。"""
    payload = _safe_json(data.encode("utf-8"))
    if not isinstance(payload, dict) or not (payload.get("error") or payload.get("type") == "error"):
        return None
    error = payload.get("error") or {}
    if not isinstance(error, dict):
        error = {"message": str(error)}
    status = error.get("status", payload.get("status", 0))
    return Event("error", code=str(error.get("code") or error.get("type") or "api_error"),
                 text=str(error.get("message") or "upstream error"),
                 status=status if isinstance(status, int) else 0)


def _stream_error_status(event: Event) -> tuple[int, str]:
    """流内错误没有 HTTP 状态时，按协议错误类型补状态，不把 HTTP 200 当成功。"""
    status = event.status if event.status >= 400 else {
        "rate_limit_error": 429,
        "rate_limit_exceeded": 429,
        "insufficient_quota": 429,
        "authentication_error": 401,
        "invalid_api_key": 401,
        "permission_error": 403,
        "invalid_request_error": 400,
        "overloaded_error": 529,
    }.get(event.code, 502)
    return status, classify_error(status, {"error": {"type": event.code}}, event.text)


def _safe_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _named_retry_after(
    status: int, headers: Any, payload: Any, text: str
) -> float | None:
    """上游**自己说出**的重置时长（头 > 正文），没有就 None。

    ⛔ 只取「有出处」的读数：`core.rest.rest_for` 在没有任何上游读数时会给出
    一个本地兜底值，那个值由 Router 的退避策略负责，不能在这里冒充上游读数。
    """
    from .core.rest import rest_for

    r = rest_for(status, headers=headers, body=payload, text=text)
    if r is None or r.reset_at is None:
        return None
    return max(0.0, r.reset_at - time.time())


def _err_text(payload: Any, fallback: str) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)
        if err:
            return str(err)
    return (fallback or "")[:300]
