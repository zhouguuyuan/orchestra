"""Gateway core: parse -> route -> freeze quota -> call upstream -> settle -> feed back health.

Decoupled from the HTTP framework so unit tests can feed a body in directly and run the whole chain.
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

# "The whole chain is unavailable" is the **only** path that hands a 503 straight to the client, and the client has only this gateway
# as a single base_url => a few seconds of jitter would stall the whole session. So we give the **legs that just failed**
# a bounded rescue: only transient failures (5xx/timeout/rate limit/unknown) are rescued; retrying auth, quota or retired-model failures is just waiting.
# Bounded (2 rounds, at most ~1.5 s), so a real outage is never stretched into a long hang.
RESCUE_RETRIES = 2
RESCUE_BACKOFF_S = 0.5
_RESCUE_CLASSES = frozenset({SERVER_ERROR, TIMEOUT, RATE_LIMIT, UNKNOWN})

# These `_Retryable.reason` values do not mean "some CPA account is broken": missing local inference credentials,
# the gateway's own reservation rejection, or empty text caused by the request budget.
# Switching accounts would only repeat the same error, or even put a healthy account into cooldown => hand back to the outer layer as is.
_CPA_NO_ACCOUNT_FAILOVER = frozenset({
    "missing_credential", "quota_reserved_away", "empty_text",
})

log = logging.getLogger("orchestra.engine")

# The **complete set** of transport-layer exceptions: the httpx family + system/SSL errors + anyio stream errors.
#
# Forced out by an incident (measured 2026-10-16, with a full traceback): `ssl.SSLError:
# [SSL: SSLV3_ALERT_BAD_RECORD_MAC]` bubbled **directly** out of anyio's TLS stream through
# `client.post()`, and it is **not** an `httpx.HTTPError` => catching only the latter lets it
# pass through `handle()` all the way to FastAPI, and the client gets the framework's bare 500 (body is
# `Internal Server Error` rather than JSON) -- an **upstream failure** reported as a **gateway failure**.
#
# ⛔ Deliberately broad here: at this boundary any transport-layer exception means one thing, "this leg is not connected",
# and the correct handling is to record one failure and move to the next leg, not to throw a 5xx at the client.
_TRANSPORT_ERRORS = (
    httpx.HTTPError,          # includes ConnectError / ReadTimeout / RemoteProtocolError
    OSError,                  # includes ssl.SSLError (the one in this incident), ConnectionError
    anyio.EndOfStream,
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
)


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
        # Backoff hint for the client (seconds). Load shedding / rate limiting must carry it: without this header the client either
        # retries immediately (amplifying the burst) or gives up (the whole session stalls).
        self.retry_after_s = retry_after_s
        # Independent of code (internal control classification); only lets the HTTP facade present verified local diagnostics.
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
    """Canonical role: super / sub. Header attribution first, then inferred from the alias name (superior/subordinate).

    Used only for the super/sub quota-selection direction; it does not limit same-account concurrency and takes no part in admission.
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
    # Attribution fields are shown only in the in-memory recent requests; the persistent ledger entry is written synchronously by _log.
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
        # Per-account affinity store for CPA. Built/opened only **when a channel declares cliproxy** --
        # an old config must not gain an extra .sqlite3 file because of an upgrade (see _cpa_affinity_path).
        self._cpa_affinity: CpaAccountAffinity | None = None
        self._owns_cpa_affinity = False
        self._cpa_reads: dict[tuple[str, str], Any] = {}
        # CPA account mirror (see cpa_accounts.py). `_cpa_mirror` is **replaced as a whole**
        # after each successful sync -- that is the deletion sync; `_cpa_usable` is the set of files that still exist and are not disabled,
        # and the manual layer takes effect only within it. `_cpa_sync_status` is a status word for humans.
        self._cpa_mirror: dict[str, dict[str, str]] = {}
        # Per-group set of files that "still exist and are not disabled": different groups may come from different CPAs.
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
            # Mirror from the last successful sync: when CPA is temporarily unreachable usable accounts remain, and the status is marked cached.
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
                # Injected objects belong to the caller; aclose closes only the one this object opened itself.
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
        # Control plane / notification plane. They only **read** quota and breaker state, and their only product is events =>
        # a fault there cannot send a request down the wrong channel (see the module notes in control.py).
        self.lifecycle = Lifecycle(self.quota, self.breaker, cfg.control)
        self.notifiers, self.notifier_skipped = build_notifiers(
            cfg.control, cfg.settings.get("proxy") or None
        )
        self.events = EventBus(self.notifiers)
        self.control = ControlPlane(cfg, self.lifecycle, self.events, cfg.control)
        self.router = Router(cfg, self.quota, self.affinity, self.breaker, self.lifecycle)
        # Request/reply rewrite hooks. With an empty chain every step is a pass-through (see core.middleware.Chain).
        self.middleware = MiddlewareChain.from_config(getattr(cfg, "middleware", ()))
        # An injected client is used only in unit tests; in a real run one is built per proxy and reused.
        self._injected = client
        # proxy_url (None = direct) -> AsyncClient
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        if client is not None:
            self._clients[None] = client
        self.records: deque[RequestRecord] = deque(maxlen=2000)
        self._active_calls: dict[str, dict[str, Any]] = {}
        # **Result words** of official quota collection (ledger key -> "ok(3 windows)" / "auth: ..."), for the dashboard.
        # ⛔ Records status only; it does not assert "is there enough quota" here -- that is QuotaManager's job.
        self.official_status: dict[str, str] = {}
        self.official_last_refresh: float | None = None

    # ------------------------------------------------------------------ CPA account mirror

    def _cpa_discovery_groups(self) -> dict[str, tuple[ProviderSpec, Any]]:
        """Group configured with `cliproxy.discover` => (representative provider, discovery rule)."""
        out: dict[str, tuple[ProviderSpec, Any]] = {}
        for spec in self.cfg.providers.values():
            cp = spec.cliproxy
            if cp is None or cp.discover is None:
                continue
            out.setdefault(cp.group, (spec, cp.discover))
        return out

    def _cpa_group_model(self, group: str) -> str | None:
        """The group's only model => use it to filter `excluded_models`; a multi-model group cannot share one exclusion set."""
        models = {
            model
            for spec in self.cfg.providers.values()
            if spec.cliproxy is not None and spec.cliproxy.group == group
            for model in spec.models
        }
        return next(iter(models)) if len(models) == 1 else None

    def _cpa_accounts(self, spec: ProviderSpec) -> dict[str, str]:
        """Account map currently actually usable: manual layer + CPA mirror; after the deletion sync, manual entries are removed too."""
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
        """Read one round of CPA auth-files; auth_dir is derived from the location of the management key file."""
        usage = spec.usage
        if usage is None or not usage.auth_file:
            raise CpaAccountsError("usage.auth_file is missing; cannot locate the CPA runtime")
        key_path = Path(usage.auth_file).expanduser()
        try:
            key = key_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise CpaAccountsError(f"Management key is unreadable: {key_path} ({type(exc).__name__})") from exc
        if not key:
            raise CpaAccountsError(f"Management key is empty: {key_path}")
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
        """Run one round of two-way mirroring against CPA auth-files. Returns {group: status word}.

        On success => **replace** the group's mirror as a whole (additions join, deleted/disabled are removed) and write the last-known
        cache; on failure => keep the previous mirror/cache and update only the status word. ⛔ A network failure does not mean the account was deleted.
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
                    # The manual layer must not revive files already excluded by model or with a mismatching provider.
                    usable = set(accounts.values())
                except Exception as exc:   # noqa: BLE001 -- one group's failure must not drag down the others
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
                # The next official quota collection filters by the new set again; old readings no longer qualify.
                self._cpa_reads.clear()
            return status

    def cpa_accounts_snapshot(self) -> list[dict[str, Any]]:
        """Status for the admin endpoint: only the prefix, ⛔ file names are not returned (they may contain email addresses)."""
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

    # ------------------------------------------------------------------ Official quota

    def usage_providers(self) -> dict[str, ProviderSpec]:
        """Channels that declare an official quota endpoint, **deduplicated by ledger key**.

        Deduplication is load-bearing: one Go account has two protocol legs (openai/anthropic) while quota is given per **account**
        => without dedup the same account would be queried twice and written twice (`note_official` is keyed by ledger_key,
        so both writes land in the same cell and nothing is miscounted; it is merely a wasted round trip).
        """
        out: dict[str, ProviderSpec] = {}
        for spec in self.cfg.providers.values():
            if spec.usage is not None:
                out.setdefault(spec.ledger_key, spec)
        return out

    async def refresh_official_quota(self, now: float | None = None) -> dict[str, str]:
        """Merge concurrent scheduled/manual refreshes so the same account is not queried twice."""
        generation = self._official_refresh_generation
        async with self._official_refresh_lock:
            if generation != self._official_refresh_generation:
                return dict(self.official_status)
            result = await self._refresh_official_quota(now)
            self._official_refresh_generation += 1
            return result

    async def _refresh_official_quota(self, now: float | None = None) -> dict[str, str]:
        """Fetch one round of official quota and **inject** it into QuotaManager. Returns {ledger key: result word}.

        ⛔ Failures do not raise: one account's quota endpoint being down must not stall the whole refresh round, let alone touch the request path.
        Failures are recorded verbatim in the result word and shown by `/admin/quota`.

        The injection point **reuses** `QuotaManager.note_official` (`quota/manager.py`) rather than adding a new one --
        the "official > response headers > local ledger" priority is already implemented in that one place.
        """
        from .quota.cliproxy import fetch_antigravity_usage
        from .quota.official import (
            OfficialUsageError,
            fetch_antigravity_limits,
            fetch_cpa_management_reads,
            fetch_usage,
        )

        # Account mirror runs before quota collection: new accounts must enter this round's usable set immediately, and deleted accounts
        # must not be "revived" by the previous round's readings. A sync failure leaves only a status word and does not affect quota collection.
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
                    # Credentials come from `usage.auth_env` (⛔ not the channel's api_key_env): this upstream's
                    # inference endpoint takes API_KEY and its quota endpoint takes WEBUI_PASSWORD; they are not the same key.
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
                        # Already rejected by the config layer; this only guards against a hand-built cfg bypassing validation.
                        raise OfficialUsageError(
                            "config", "cpa_antigravity is missing provider.cliproxy"
                        )
                    # Management credentials come only from usage.auth_env / usage.auth_file:
                    # ⛔ the inference key (cfg.api_key) must not stand in for the CPA management key.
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
                    # Save the **real** reading per (group, model) for account selection to consume. Values are taken only
                    # after a successful return: on failure the old reading (with its old fetched_at) stays as is,
                    # and _cpa_states degrades it to unknown by the stale rule, ⛔ without refreshing it to a new timestamp.
                    self._cpa_reads[(cp.group, model)] = read
                else:
                    read = await fetch_usage(
                        client,
                        base_url=spec.base_url,
                        api_key=self.cfg.api_key(spec),
                        path=spec.usage.path,
                        auth=spec.usage.auth,
                        # Pass through only the User-Agent declared by the channel: some upstreams allow requests based on it (measured: without it
                        # Cloudflare 1010 blocks), but **inference-side** headers such as session headers are not sent to quota queries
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
            except Exception as exc:   # also catch surprises such as key lookup / client construction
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
                    continue   # upstream window not mapped by config: discard, ⛔ no same-name fallback
                limit = next((w.limit for w in spec.windows if w.name == local), None)
                if limit is None:
                    continue   # this repo has no such window (mapping typo) -- likewise discard and record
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
                    # Official live allowed=true is admission evidence; a missing percentage stays unknown,
                    # and an account explicitly without a second window must not be faked into a full-quota account with both windows at 0%.
                    out[key] = "ok(live availability confirmed; unknown windows: " + ", ".join(sorted(missing)) + ")"
                    continue
            out[key] = f"ok({mapped}/{len(read.windows)} windows)" if mapped else (
                f"unmapped: upstream {sorted(read.windows)} does not match this repo's windows"
            )
        self.official_status = out
        self.official_last_refresh = now
        return out

    # ------------------------------------------------------------------ Lifecycle

    async def _client_for(self, spec: ProviderSpec) -> httpx.AsyncClient:
        """Get the outbound client **per channel**.

        The proxy must be per channel: on the same machine OpenAI is unreachable directly and must go through the proxy, while domestic channels
        and local fake upstreams are reachable only directly. A global proxy would push the latter two into the proxy.

        Outbound configuration is given **explicitly** and does not inherit the shell environment: a malformed all_proxy in the environment
        (for example a socks:// that httpx does not recognize) makes constructing the client itself blow up, and such a failure is
        very hard to locate at runtime. To inherit the environment, explicitly enable settings.trust_env.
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
        # Close only the affinity store this object built; ownership of injected objects stays with the caller (tests may reuse them across Gateways).
        if self._cpa_affinity is not None and self._owns_cpa_affinity:
            self._cpa_affinity.close()
            self._cpa_affinity = None
            self._owns_cpa_affinity = False

    # ------------------------------------------------------------------ Request parsing

    @staticmethod
    def derive_session_id(
        body: dict, protocol: str, explicit: str | None = None
    ) -> str:
        """Session id: explicit header > native session header > stable prefix hash.

        The criteria now live in `core/sessions.py` (shared by affinity/usage/routing). The method
        signature is kept so existing callers and tests need not change their signatures.
        """
        headers = {"x-session-id": explicit} if explicit else None
        return core_sessions.derive(body, protocol, headers)

    @staticmethod
    def inspect(body: dict, protocol: str) -> tuple[frozenset[str], float]:
        """(required capability, estimated quota usage).

        The estimate is only a gate for admission; final settlement uses the upstream usage -- so here
        we would rather overestimate (chars/4 is already conservative).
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
            # The full input includes function results, images and reasoning blocks; it must not be miscounted as zero as if it were Chat messages.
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

    # ------------------------------------------------------------------ Main flow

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
        # request_id is an **internal** kw-only parameter: generated at the HTTP entry and passed in; the client-reported
        # x-gateway-request-id is never read. Callers invoking handle directly generate one by default.
        request_id = request_id or uuid.uuid4().hex
        context = dict(request_context or {})
        alias = body.get("model") or ""
        if not alias:
            raise GatewayError(400, "invalid_request", "Missing model field")
        choice = body.get("tool_choice")
        required = (isinstance(choice, dict) and choice.get("type") in ("any", "tool")
                    if protocol == PROTOCOL_ANTHROPIC else choice == "required")
        if required and not body.get("tools"):
            raise GatewayError(400, "invalid_request", "Required tool use needs a nonempty tool catalog; no model started")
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
                               "This pool has only official native-session targets; authenticate on the channel page and start with super --target ID")
        if not _http_pool and self.cfg.uses_native_backend(alias):
            return await self.native_messages.handle(
                protocol, body, headers, query, request_id, request_context,
            )

        # Session identity: native session headers (x-session-id / x-conversation-id / x-opencode-session)
        # > Anthropic metadata.user_id > stable prefix hash. See core/sessions.py.
        try:
            session_id = core_sessions.derive(body, protocol, headers)
            caps, est = self.inspect(body, protocol)
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            raise GatewayError(400, "invalid_request", f"Invalid request field type: {exc}") from exc

        try:
            cands = self.cfg.candidates(alias)
        except Exception as exc:
            raise GatewayError(400, "invalid_request", str(exc)) from exc

        if "web_search" in caps and not any("web_search" in m.capabilities for _, m in cands):
            raise GatewayError(
                400,
                "unsupported_server_tool",
                "The current model alias does not declare native web_search capability; configure an upstream that supports this server-side tool, or use a supported search service.",
            )

        # "Is this a fallback" cannot be decided in the router layer: when an alias has **only** payg legs, its fallback tier
        # is exactly the only tier, and reason is still `payg-fallback` (measured on the `cc` alias -- it is the landing point of the haiku role in
        # `~/.claude/settings.json`, so every background call reported
        # "entered fallback tier" while the same line itself printed "Plan currently available 9/9").
        # The real criterion is **whether this alias had a plan to take in the first place**: falling to payg while a plan exists counts as fallback.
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
        last_status, last_class = 502, "upstream_failed"
        # An auth failure must **override** later transient failures as the final status code: it is the only class that needs a human to swap a key,
        # and reporting 500/502 would steer troubleshooting toward "network/upstream jitter". After a successful rescue we still return 200,
        # and use it only when everything is down. ⛔ Do not change this to "the status code of the last attempt" -- measured (2026-10-25):
        # a rescue retry put plan_a's 500 last, the client read 500 while the real cause was plan_b's 401.
        auth_status: int | None = None
        last_failure: _Retryable | None = None

        def terminal_error(
            status: int, code: str, message: str, *, retry_after_s: float | None = None,
        ) -> GatewayError:
            # One leg's account failure must not turn another leg's real 429 into the whole alias's
            # 403 /login. Keep the per-leg auth warning, but let the client back off according to the actual retryable failure.
            # Auth priority is kept as before only when it is 5xx + AUTH, so a bad credential is not masked.
            if code == AUTH:
                for retryable_class in (CAPACITY_SHED, RATE_LIMIT, QUOTA_EXHAUSTED):
                    if retryable_class in upstream_retryable_classes:
                        status, code = 429, retryable_class
                        if code == CAPACITY_SHED:
                            retry_after_s = CAPACITY_SHED_RETRY_AFTER_S
                        break
            # Trust only structured sources and send facts; never infer a local cooldown from upstream/user-controllable text.
            # If any leg was ever sent (including connection failure / failure before the first SSE packet), we must not claim upstream was not attempted.
            local_cooldown = (
                not req.diagnostics.upstream_attempted
                and auth_status is None
                and status == 429 and code == QUOTA_EXHAUSTED
                and last_failure is not None
                and last_failure.diagnostic_code == "local_account_cooldown"
                and last_failure.source == "gateway"
            )
            return GatewayError(
                status, code, message, retry_after_s=retry_after_s,
                diagnostic_code="local_account_cooldown" if local_cooldown else None,
                source="gateway" if local_cooldown else None,
                upstream_attempted=(req.diagnostics.upstream_attempted
                                    if local_cooldown or code == "no_provider_available" else None),
            )

        # At most once per provider per round, converging naturally to NoProviderAvailable through the exclusion set.
        # No extra 8-attempt cap: otherwise a long chain keeps retrying the prefix and a healthy last leg is never reached.
        round_tried: set[str] = set()
        # max_attempts<=1 keeps single-round semantics: other legs may still follow, but no rescue round is added.
        # The default max_attempts=3 still allows up to RESCUE_RETRIES rescue rounds.
        rescue_left = RESCUE_RETRIES if self.max_attempts > 1 else 0
        # These failures cannot be safely re-hit within this request: AUTH / real quota / this request's load shedding.
        # Other providers go through full routing admission again in the new round; each round still guarantees at most one attempt via round_tried.
        no_retry: set[str] = set()

        while True:
            # Every re-selection excludes the legs "that failed this round"; providers that cannot be safely re-hit
            # stay excluded across rounds. So each provider is tried at most once per round, while each new round re-checks protocol,
            # quota, money gate, disabled and breaker from the routing entry.
            req = replace(
                req,
                exclude=frozenset(round_tried | no_retry),
                quota_exhausted=frozenset(quota_exhausted),
            )
            try:
                decision = self.router.select(req)
            except NoProviderAvailable as exc:
                all_reasons = attempts + list(exc.reasons)
                # Rescue: nothing selectable = the rest are all in cooldown, while the legs that just failed are excluded from this round.
                # If among them there are **transient** failures, re-selecting now will very likely succeed (the incident shape was a whole-chain 503
                # while the jitter itself lasted only a few hundred milliseconds). Rescue only transient failures, with a bounded number of rounds, so it never becomes a long hang.
                transient = {
                    pid for pid, cls in failed_class.items()
                    if cls in _RESCUE_CLASSES and pid not in no_retry
                }
                transient_cooldowns = self.router.transient_cooldowns(req.model_alias)
                # Legs already tried in this request and confirmed to be load-shed: do not re-hit them within the same request.
                # If a **new request** runs into a short cooldown left by a previous request (failed_class is empty), we still
                # wait for the cooldown and then rescue, to avoid reporting a temporary yield as a 503.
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
                        "Whole chain unavailable; rescuing in %.1fs providers=%s alias=%s session=%s: %s",
                        delay, ",".join(sorted(transient)), req.model_alias,
                        req.session_id, (" | ".join(all_reasons))[:600],
                    )
                    await asyncio.sleep(delay)
                    continue
                # Make the 503 findable in the journal: before this it was returned only to the client, and the log had just one
                # access-log line "503 Service Unavailable", which did not show who blocked it.
                log.warning("No available channel alias=%s session=%s: %s",
                            req.model_alias, req.session_id,
                            (" | ".join(all_reasons))[:1000])
                final_class = AUTH if auth_status else (
                    CAPACITY_SHED if had_capacity_shed and not tried else (
                        last_class if tried else "no_provider_available"
                    )
                )
                # When the load-shed legs have all been tried (`tried` non-empty, last_class=capacity_shed),
                # `had_capacity_shed` is deliberately cleared -- but **to the client** it is still "wait 1 second and come back",
                # so the backoff hint must be given by the **final class**, not only by "short cooldowns not yet tried".
                shed_for_client = final_class == CAPACITY_SHED or had_capacity_shed
                raise terminal_error(
                    auth_status or (429 if shed_for_client else (last_status if tried else 503)),
                    final_class,
                    " | ".join(all_reasons),
                    # For load shedding give a **short** hint: the upstream's "2h" is a projection; measured, it recovers within a few seconds.
                    retry_after_s=CAPACITY_SHED_RETRY_AFTER_S if shed_for_client else None,
                ) from exc

            # Control plane: only when landing on the fallback tier is there an O(1) bookkeeping action (alert immediately on first entry,
            # then re-alert every 30 minutes). ⛔ No network/disk IO here -- it runs on the request path.
            self.control.note_request(
                decision.provider,
                is_fallback=alias_has_plan and not decision.provider.is_plan,
                # Why it could not stay on plan -- carried verbatim, ⛔ do not summarize here as
                # something like "insufficient quota": that is exactly why this alert previously could not show the cause.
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
                if exc.error_class == QUOTA_EXHAUSTED and decision.provider.is_plan:
                    quota_exhausted.add(decision.provider.id)
                # Only clearly transient failures may be re-probed across rounds; auth, real quota, load shedding and
                # problems with the request/response itself all stay in this request's no_retry set.
                if exc.error_class not in _RESCUE_CLASSES:
                    no_retry.add(decision.provider.id)
                attempts.append(_attempt_reason(decision.provider.id, exc))
                self.router.on_error(
                    decision.provider, exc.error_class, exc.retry_after_s
                )
                if exc.error_class == AUTH:
                    # Auth failure is listed separately: it does not count toward the breaker (only a new key helps) and is the easiest to be silently swallowed --
                    # an incident of "nobody reported an error, yet every request was 401" came about exactly this way.
                    auth_status = exc.status
                    self.control.note_auth_failure(decision.provider, exc.reason)
                last_status, last_class = exc.status, exc.error_class
                # Continue this round; exhausting the whole round is handled once at the NoProviderAvailable exit.
                # Inter-leg backoff on a long chain is capped and must not grow exponentially with the number of candidates.
                await asyncio.sleep(self.retry_backoff_s * (2 ** min(len(round_tried) - 1, 3)))
                continue
            except _Fatal as exc:
                # Only "the request itself is wrong" reaches here -- no other choice would help, hand it straight back
                raise GatewayError(exc.status, exc.error_class, exc.reason) from exc

            result.decision_reason = decision.reason
            # On cross-protocol calls write the fact that it "was translated" into the reason header: when troubleshooting it must be obvious at a glance
            # that this was not a byte pass-through (field names changed, so the upstream payload in the logs will look completely different).
            if decision.protocol and decision.protocol != protocol:
                result.decision_reason += (
                    f" translate:{protocol}->{decision.protocol}"
                )
            result.provider_id = decision.provider.id
            # All three diagnostic headers are indispensable: the **real model name** behind the alias is known only here --
            # the client sent "smart", and when troubleshooting you need to know which model it actually hit.
            result.model = decision.model
            return result

    # ------------------------------------------------------------------ Single call

    async def _invoke(
        self, decision: Decision, protocol: str, body: dict, req: GatewayRequest
    ) -> EngineResult:
        """Entry point for calling a single leg.

        Channels without `cliproxy` go through `_invoke_once` **as is** (legacy behavior bit-for-bit unchanged);
        declared ones first pick a CPA account within the same provider, then hand `prefix/model` to the executor as the
        **wire model**. Decision / provider / public model / accounting identity
        all stay as the router chose them, ⛔ and the Decision is not modified just to pass the prefix.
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
        """Make a **bounded** selection and, if needed, a bounded account switch among CPA accounts within the same provider.

        Failures are recorded only against the account (AUTH at account level, others at model level, handled by CpaAccountAffinity),
        `Decision.provider` is unchanged => the outer layer still sees the same leg. Known-exhausted or long-cooldown accounts are switched immediately;
        short rate limits / service faults may wait on the same binding for a bounded time, and within the cooldown window we do not re-probe on every request.
        """
        spec = decision.provider
        cp = spec.cliproxy
        assert cp is not None
        affinity = self._cpa_affinity
        if affinity is None:  # the config layer guarantees cliproxy => it must exist; this only guards against hand-built configs
            raise _Retryable(
                "cpa_affinity_missing", AUTH, None,
                f"{spec.id}: CPA affinity store is not initialized", status=500,
            )

        deadline = time.time() + max(0.0, float(spec.timeout_s))
        max_failures = max(1, len(self._cpa_accounts(spec)))
        failures = 0
        tried_prefixes: set[str] = set()
        session_key = scope_key(req.session_id, req.model_alias)
        role = _request_role(req)
        last_exc: _Retryable | None = None

        while True:
            now = time.time()
            # The deadline constrains not just "waiting for cooldown": it must also be checked between account switches, otherwise N accounts
            # each taking a full timeout => a single client request could drag on for N x timeout.
            if failures and now >= deadline:
                if last_exc is not None:
                    raise last_exc
                raise _Retryable(
                    "cpa_deadline", TIMEOUT, None,
                    f"{spec.id}: total account-switch time exceeded channel timeout {spec.timeout_s:.0f}s",
                    status=504,
                )
            states = self._cpa_states(spec, decision.model, now)
            choice = affinity.select(
                session_key, cp.group, decision.model, states,
                now=now, attempt=failures, excluded=tried_prefixes,
                prefer_low_quota=(role == "sub"), prefer_few_bindings=(role == "super"),
            )

            if choice.prefix is None:
                if choice.wait_s > 0.0:
                    # Short cooldown (<=120s): affinity returns wait_s instead of switching accounts;
                    # re-select after the wait expires, still on the same binding. The wait has a deadline so the request is not hung.
                    if now + choice.wait_s > deadline:
                        if last_exc is not None:
                            raise last_exc
                        # Blocked purely by cooldown and not a single upstream call was made in this request => this leg
                        # is unavailable within this timeout. ⛔ It must not be reported as RATE_LIMIT: that is in the rescue classes, and the outer layer would
                        # remove it from tried and **hit the same leg again** (measured 2026-11-09: Opus quota
                        # resets in 5.6 days, and every request first spun here for 0.5~1s before switching legs).
                        # Internally still controlled as quota exhaustion => no rescue, reusing the existing Plan demotion criterion.
                        # Externally the diagnostic is marked separately as a local cooldown; the final exit must also confirm the whole request never reached upstream.
                        raise _Retryable(
                            "cpa_wait_timeout", QUOTA_EXHAUSTED,
                            choice.wait_s,
                            f"{spec.id}: account cooldown {choice.wait_s:.1f}s exceeds channel timeout, "
                            "treating this leg as unavailable for this request and moving to the next leg",
                            status=429,
                            diagnostic_code="local_account_cooldown", source="gateway",
                        )
                    await asyncio.sleep(choice.wait_s)
                    continue
                if last_exc is not None:
                    # Real account errors are still handed to the outer layer for route selection; no local placeholder fault is fabricated.
                    raise last_exc
                auth_blocked = bool(states) and all(
                    state.disabled or state.invalid for state in states.values()
                )
                raise _Retryable(
                    "no_cpa_account", AUTH if auth_blocked else QUOTA_EXHAUSTED, None,
                    f"{spec.id}: no usable CPA account (disabled, exhausted, or model unavailable)",
                    status=401 if auth_blocked else 429,
                    diagnostic_code="local_account_cooldown", source="gateway",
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
                    f"{spec.id}: total account-switch time exceeded channel timeout {spec.timeout_s:.0f}s",
                    status=504,
                ) from exc
            except _Retryable as exc:
                # Missing local credentials / the gateway's own reservation rejection / empty text are not account problems:
                # switching accounts would only retry the same wrong key N times and could also pollute account cooldowns.
                if exc.reason in _CPA_NO_ACCOUNT_FAILOVER:
                    raise
                last_exc = exc
                # The request deadline limits only this wait; it does not change the upstream's real account recovery time.
                cooldown_until = affinity.note_failure(
                    cp.group, prefix, decision.model, exc.error_class,
                    exc.retry_after_s,
                )
                transient_wait = (
                    exc.error_class in {RATE_LIMIT, SERVER_ERROR}
                    and cooldown_until - time.time() <= SHORT_COOLDOWN_MAX_S
                )
                if not transient_wait:
                    tried_prefixes.add(prefix)
                failures += 1
                if failures >= max_failures:
                    raise
                continue

            result.account = prefix
            if result.stream is None:
                affinity.note_success(cp.group, prefix, decision.model)
                return result
            # Streaming: _invoke_stream only primes the first packet; **whether the whole stream succeeds** is known only after consumption ends.
            # ⛔ Calling note_success on opening the stream would record a "half-way disconnect" as account health.
            result.stream = self._note_cpa_stream(
                result.stream, cp.group, prefix, decision.model
            )
            await result.stream.__anext__()
            return result

    async def _note_cpa_stream(
        self, stream: AsyncIterator[bytes], group: str, prefix: str, model: str
    ) -> AsyncIterator[bytes]:
        """Clear the account cooldown only after consumption ends; a mid-stream exception / client disconnect does not count as success."""
        completed = False
        try:
            # Internal startup sentinel: step the generator early so that closing before consumption still propagates aclose downstream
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
        """Turn the latest CPA official reading into account-selection input.

        A missing or stale reading => `remaining_fraction=None` (unknown), ⛔ not filled with 1.0:
        "not read" is not "full quota". disabled comes from the collector's explicit judgment and is kept as is.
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
            # One exhausted window is enough to reject an account; one healthy window does not mean all windows are healthy.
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
        """Project account state from the actual selector input; does not refresh quota or change the binding."""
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
                # The old runtime has no unique prefix configured, so we cannot claim the gateway has locked the account.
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
        # Missing credentials are a **configuration error**, not an upstream fault: they must first take the retryable path to the next leg.
        # Raising RuntimeError inside `prepare` would pass straight through to ASGI and become a 500 -- measured
        # 2026-11-02: `API_KEY` in proxy.env was written as `cdAPI_KEY`, so smart-cc got a 500
        # on antigravity_gemini every time, the Opus / DeepSeek fallbacks behind it were never reached,
        # and the client only saw "quota remaining but constant 500". Placing it here also avoids a quota-reservation leak
        # (reserve happens before prepare).
        api_key = self.cfg.api_key(spec)
        if not api_key:
            log.warning("Credentials missing provider=%s env=%s (skipping this leg, moving to the next)",
                        spec.id, spec.api_key_env or "api_key")
            raise _Retryable(
                "missing_credential", AUTH, None,
                f"{spec.id}: environment variable {spec.api_key_env or 'api_key'} is not set",
                status=401,
            )
        # Outbound protocol: None / same as inbound = same-protocol pass-through (legacy behavior, bytes forwarded as is);
        # different = converted via IR + codec (appears only when the provider explicitly sets translate: true).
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
                raise _Fatal(400, "invalid_request", f"Request fields could not be parsed: {exc}") from exc
            # Tool-exchange invariants: orphan/duplicate results sent out would be rejected with 400 by the upstream; Anthropic must also
            # use its legal id character set (reversible encoding; the client gets back its own id).
            ireq.messages, dropped_tools = core_tools.repair(ireq.messages)
            if dropped_tools:
                log.info(
                    "Cross-protocol translation provider=%s dropped unpairable tool results: %s",
                    spec.id, ", ".join(dropped_tools[:8]),
                )
            if outbound_proto == "anthropic":
                # OpenAI reasoning_content has no Anthropic signature and cannot be replayed as thinking.
                ireq.messages = [
                    replace(message, parts=[
                        part for part in message.parts
                        if part.kind != "thinking" or part.signature
                    ])
                    for message in ireq.messages
                ]
                ireq.messages = core_tools.sanitize_ids(ireq.messages)
            # Semantics must not be silently dropped: fields that cannot be expressed in the outbound protocol must leave a trace.
            lost = fidelity_losses(ireq, outbound_proto)
            if lost:
                log.info(
                    "Cross-protocol translation provider=%s %s->%s cannot express: %s",
                    spec.id, protocol, outbound_proto, describe_losses(lost),
                )

        adapter = self._adapter_for(decision, api_key, () if translating else req.claude_cache_headers)
        if adapter.protocol != outbound_proto:
            raise _Fatal(
                502, "protocol_mismatch",
                f"Outbound protocol is {outbound_proto}, but the adapter of {spec.id} is {adapter.protocol}",
            )

        # The session id must be carried all the way to the outbound headers: some channels (OpenCode Go's x-opencode-session)
        # rely on it for routing and prompt caching, and without it they return 400. The gateway already has a session concept,
        # so it sends it along for free and the agent side needs to do nothing.
        # The query must likewise be carried as is: Claude Code sends `POST /v1/messages?beta=true`,
        # and dropping that part raises no error, it just silently disables the upstream's beta capabilities.
        # A reasoning model's max_tokens covers both thinking and the visible answer; if a streaming request's budget is too small,
        # the upstream may legally return 200 with only thinking, and the client then shows "Empty text removed".
        # Once a stream has started the provider cannot be switched, so we reserve a minimum answer space for reasoning models before emitting the first byte.
        model_spec = spec.models.get(decision.model)
        # On cross-protocol calls the budget is written on the IR and then rendered by the outbound codec; same-protocol still uses the original body.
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
            raise _Retryable("quota_reserved_away", QUOTA_EXHAUSTED, None, why,
                             status=429)
        client = await self._client_for(spec)
        rid = self.quota.reserve(spec, req.estimated_usage)
        t0 = time.time()

        # ⛔ prepare uses the wire model; Decision.model is always the public model name.
        # Between reservation and actually sending the request, any exception must refund the frozen quota.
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

        # ⭐ Only thinking and no visible text (`stop_reason=max_tokens`) is a **budget problem**,
        # not a channel fault: the same channel produces text once max_tokens is raised. Measured (2026-10-24):
        # small Claude Code requests turned every leg into empty_text and each recorded one failure => all four legs
        # tripped their breakers into cooldown => sticky sessions got 503 `status=cooldown`.
        # => First retry **on this channel** with a larger budget (at most two steps); only if still empty switch channel, and empty_text
        #   does not count toward the breaker (`NO_COUNT`).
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
            # classify_error always returns ok for 200; do not fully decode a large reply just to get the prefix.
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
                    log.warning("Upstream rejected provider=%s status=%s class=%s: %s",
                                spec.id, resp.status_code, eclass, err_text[:300])
                    self.router.on_error(spec, eclass, retry_after)
                    self._log(req, spec, decision.model, resp.status_code, eclass,
                              latency, None, 0.0, decision.reason)
                    raise _Fatal(resp.status_code, eclass, err_text)
                log.warning("Upstream error provider=%s status=%s class=%s: %s",
                            spec.id, resp.status_code, eclass, err_text[:300])
                self._log(req, spec, decision.model, resp.status_code, eclass, latency, None, 0.0, decision.reason)
                raise _Retryable(eclass, eclass, retry_after, err_text,
                                 status=self._client_status(resp.status_code, eclass))

            # On cross-protocol calls the "reply" comes from the outbound protocol; fold it into IR first, then render it into the client's protocol.
            ir_result = None
            if translating:
                # ⛔ Parsing + rendering both happen **before settlement**, and a failure must refund the reservation:
                #    an upstream 200 with an abnormal shape must not become a 500, nor leave open_reservations.
                try:
                    if not isinstance(payload, dict):
                        raise ValueError("Upstream 200 body is not a JSON object")
                    ir_result = out_codec.read_response(payload)
                    ir_result = self.middleware.result(ctx, ir_result)
                    # 翻译可能丢弃无法表示的服务端工具块，不能仅凭 IR 判定可以重发。
                    thinking_only = _ir_thinking_only(ir_result) and (
                        outbound_proto != PROTOCOL_ANTHROPIC or _thinking_only_truncation(payload)
                    )
                    # Unsigned reasoning blocks must not be sent to Anthropic clients: the official API validates signatures,
                    # and a replay would be a 400. Always dropped across protocols (no signature is forged).
                    if in_codec.protocol == "anthropic" and out_codec.protocol != "anthropic":
                        kept = [
                            p for p in ir_result.parts
                            if not (p.kind == "thinking" and not p.signature)
                        ]
                        if len(kept) != len(ir_result.parts):
                            log.info(
                                "Cross-protocol translation provider=%s dropped %d unsigned reasoning blocks",
                                spec.id, len(ir_result.parts) - len(kept),
                            )
                            ir_result = replace(ir_result, parts=kept)
                    # When usage was not read, write None (unknown), ⛔ do not fill zero as if "measured 0".
                    reply_usage = (
                        usage_to_ledger(ir_result.usage)
                        if ir_result.saw_usage else None
                    )
                    body_out = in_codec.render(ir_result, decision.model)
                except Exception as exc:
                    self.quota.release(rid)
                    log.warning(
                        "Upstream reply could not be translated provider=%s status=%s: %s",
                        spec.id, resp.status_code, resp.text[:200],
                    )
                    raise _Retryable(
                        "bad_upstream_reply", SERVER_ERROR, None,
                        f"Upstream 200 reply could not be parsed as {outbound_proto}: {exc}",
                        status=502,
                    ) from exc
            else:
                thinking_only = _thinking_only_truncation(payload)
                try:
                    reply_usage = adapter.parse_usage(payload)
                except (TypeError, ValueError, OverflowError):
                    # Unknown usage does not mean the body failed; settle with the estimate and do not replay a valid generation.
                    log.warning("Upstream usage could not be parsed provider=%s; keeping unknown and settling by estimate", spec.id)
                    reply_usage = None
                body_out = (
                    payload if isinstance(payload, dict) else {"raw": resp.text}
                )

            if outbound_proto == PROTOCOL_RESPONSES and (
                not isinstance(payload, dict) or payload.get("object") != "response"
                or payload.get("status") not in {"completed", "incomplete"}
                or payload.get("error") is not None
            ):
                # A failed/unknown generation state inside a 200 must not become success, nor trigger a cross-target replay.
                amount = self.quota.settle(rid, spec, reply_usage, req.estimated_usage)
                self._log(req, spec, decision.model, 502, SERVER_ERROR,
                          latency, reply_usage, amount, decision.reason)
                raise _Fatal(502, "upstream_response_failed", "Upstream Responses returned no valid terminal state; the request will not be replayed")

            if thinking_only:
                # Valid reasoning output still consumes upstream quota; a retry must not refund the previous attempt's real usage.
                amount = self.quota.settle(rid, spec, reply_usage, req.estimated_usage)
                # Every real upstream response must leave one row: the bump retry will `continue` and the terminal state will
                # `raise`, and neither path may swallow this 200 + thinking-only usage.
                self._log(req, spec, decision.model, resp.status_code, EMPTY_TEXT,
                          latency, reply_usage, amount,
                          decision.reason)
                if isinstance(base_max, int) and base_max > 0 and bump < 2:
                    if not spec.is_plan and not spec.is_free:
                        # The previous attempt has settled; an internal budget retry likewise must not cross an explicit money gate or replay on another target.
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
                        raise _Retryable("quota_reserved_away", QUOTA_EXHAUSTED, None,
                                         why, status=429)
                    rid = self.quota.reserve(spec, req.estimated_usage)
                    continue
                raise _Retryable(
                    "empty_text", EMPTY_TEXT, None,
                    "Upstream generated only thinking within max_tokens, with no visible text",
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
        """Streaming call.

        ⚠️ Key point: **obtain the first byte before returning**. Once StreamingResponse starts sending
        headers to the client, the provider can no longer be switched; pulling the first packet in lets a failure be retried normally in handle().
        Any error after the first packet makes the request fail -- switching providers mid-way would produce duplicated text / broken tool calls.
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
                # Not even the **error body** could be read => handling this leg is no different from being unable to connect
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
                log.warning("Upstream rejected provider=%s status=%s class=%s: %s",
                            spec.id, resp.status_code, eclass, err_text[:300])
                self.router.on_error(spec, eclass, retry_after)
                self._log(req, spec, model, resp.status_code, eclass,
                          latency, None, 0.0, reason)
                raise _Fatal(resp.status_code, eclass, err_text)
            log.warning("Upstream error provider=%s status=%s class=%s: %s",
                        spec.id, resp.status_code, eclass, err_text[:300])
            self._log(req, spec, model, resp.status_code, eclass,
                      latency, None, 0.0, reason)
            raise _Retryable(eclass, eclass, retry_after, err_text,
                             status=self._client_status(resp.status_code, eclass))

        ait = resp.aiter_bytes()
        prime: list[bytes] = []
        primed_bytes = 0
        usage_collector = adapter.stream_usage_collector() if translator is None else None
        # Keep bounded body capture only for legacy adapters that override whole-stream parsing; built-in adapters only accumulate usage.
        captured = bytearray() if translator is None and usage_collector is None else None
        # Pass-through only observes events and the output is still the original bytes; translation reuses the same collector.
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
                        raise ValueError("Upstream has no parseable SSE events")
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
                # Internal startup sentinel: step the generator early so that calling aclose before the consumer starts can still trigger the finally that releases quota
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
                            raise RuntimeError(f"In-stream upstream error: {observer.error.text}")
                if translator is not None:
                    final_frames = translator.finish()
                    if not translator.complete and observer.error is None:
                        raise RuntimeError("Upstream SSE disconnected without an end event")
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
                        raise RuntimeError("Responses SSE is missing a terminal state; the request will not be replayed")
                    if (adapter.protocol in {PROTOCOL_ANTHROPIC, PROTOCOL_OPENAI}
                            and not saw_terminal and observer.error is None):
                        raise RuntimeError("Upstream SSE is missing a terminal state; the request will not be replayed")
                if observer.error is not None:
                    status, eclass = _stream_error_status(observer.error)
                    raise RuntimeError(f"In-stream upstream error: {observer.error.text}")
            except asyncio.CancelledError:
                status, eclass = 499, "cancelled"
                raise
            except GeneratorExit:
                status, eclass = 499, "cancelled"
                raise
            except _TRANSPORT_ERRORS as exc:
                status, eclass = 502, "server_error"
                self._log_transport(spec, "stream_mid", exc)
                raise RuntimeError(f"Streaming transport interrupted (provider locked, no further switching): {exc}") from exc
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
                        # Also covers a last frame without a terminating blank line and complete JSON already read when cancelled.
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
                        self.router.on_error(spec, eclass)
                    # reason uses the one from **route-selection time**, ⛔ do not write the literal "stream": this
                    # field is "why this one", and writing the transport form fills the cause field with noise
                    # (measured: streaming requests in /admin/health all read reason="stream",
                    # so "why did this land on the fallback" could not be looked up in that table).
                    self._log(req, spec, model, status, eclass, latency, usage, amount,
                              reason)
                await ctx.__aexit__(None, None, None)

        if not prime:
            self.quota.release(rid)
            await ctx.__aexit__(None, None, None)
            self._log(req, spec, model, 502, SERVER_ERROR, time.time() - t0,
                      None, 0.0, reason)
            raise _Retryable("empty_stream", SERVER_ERROR, None, "Upstream SSE has no usable events", status=502)

        stream = gen()
        await stream.__anext__()
        return EngineResult(status=200, stream=stream)

    # ------------------------------------------------------------------ Helpers

    def _adapter_for(
        self, decision: Decision, api_key: str, claude_cache_headers: tuple[tuple[str, str], ...],
    ):
        """Pick the adapter by the Decision's outbound protocol.

        Ordinary legs: keep using `spec.adapter` (legacy behavior, including custom adapters).
        Legs that declare `protocols`: use the **adapter class of that protocol** + the overridden base_url,
        so the same provider / same key can natively speak two protocols.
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
                    f"{spec.id}: no adapter for protocol {decision.protocol!r}; "
                    f"available: {sorted(REGISTRY)}",
                )
            return cls(replace(spec, base_url=decision.base_url), api_key)
        return build_adapter(spec, api_key)

    def _log_transport(self, spec: ProviderSpec, where: str, exc: BaseException) -> None:
        """Leave a trace for transport-layer exceptions.

        ⚠️ It prints the **real exception type that was caught**, not a generic "connection failed": the easiest pair to misread in this class
        is `ssl.SSLError` (egress/proxy broken) and `httpx.ConnectError`
        (peer not started) -- handled completely differently, yet identical in the "gateway reports 5xx" symptom.
        """
        log.warning("Upstream transport-layer exception provider=%s where=%s type=%s: %s",
                    spec.id, where, type(exc).__name__, exc, exc_info=True)

    def _effective_class(self, spec: ProviderSpec, eclass: str, err_text: str) -> str:
        """Correct proxy-wrapped auth failures, transient OAuth 401s and capacity load shedding."""
        if spec.cliproxy is not None and eclass == SERVER_ERROR:
            text = err_text.lower()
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
            # The Antigravity proxy's Google token refresh race occasionally yields a 401; in the field a single
            # 401 once put that model leg into a 900s AUTH breaker, while the following real POST returned 200. Treat this specific
            # OAuth token error as a transient upstream fault (breaker <=120s); a static API_KEY error is still AUTH.
            return SERVER_ERROR
        if eclass in (QUOTA_EXHAUSTED, RATE_LIMIT) and self.router.capacity_shed(spec):
            # The upstream wraps `RESOURCE_EXHAUSTED` as a 400; when real-time headroom is still sufficient this is capacity load shedding, not
            # user quota exhaustion. Change it to internal CAPACITY_SHED: this request switches legs once and does not re-hit this leg.
            return CAPACITY_SHED
        return eclass

    @staticmethod
    def _client_status(upstream_status: int, eclass: str) -> int:
        """Status code handed to the client: rate-limit/quota classes are always 429 (clients back off and retry); everything else follows the upstream.

        ⚠️ Cases where the upstream translates a 429 into a 400 must be corrected here -- in client semantics 400 means
        "your request is wrong", retrying is pointless, and the whole session stalls (measured 2026-10-28:
        the Antigravity proxy wraps RESOURCE_EXHAUSTED as `400 invalid_request_error`).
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
        # The persistent ledger and the in-memory deque are **two separate** read surfaces: the former serves /admin/requests tracing,
        # the latter keeps the existing stats format. When usage is missing, write None, ⛔ do not fill zero as if known.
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
        except Exception:  # noqa: BLE001 -- an audit write failure must not fail a normal request
            log.warning(
                "Request ledger write failed request_id=%s provider=%s",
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
            # Response headers carry only the **final** decision; the whole attempt chain is visible only here --
            # "why did it switch this time" depends entirely on it, so it must really be exposed, ⛔ it cannot stay only in memory.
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
                    # Append fields without deleting any old ones: on the same line you can get the attribution identity while troubleshooting,
                    # then filter the persistent ledger in /admin/requests by project/run/task.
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
            # Number of sessions that changed channel (each = one full cache miss). It is exposed here
            # so "why does it keep switching" has a **machine-computed** number rather than a feeling.
            "rebinds": self.router.rebinds,
            "ledger": self.ledger.stats(),
        }


# --------------------------------------------------------------------------- Internal exceptions

def _cpa_affinity_path(ledger_path: str | Path) -> Path:
    """Default location of the CPA affinity store: `.cpa-affinity.sqlite3` **next to the existing ledger**.

    ⛔ When `ledger_path=":memory:"` no persistent path can be derived: SQLite's `:memory:` has no parent directory,
    and degrading to a same-named disk file in the current directory would silently change the semantics. Here the caller is explicitly required to provide
    a persistent ledger path, or inject a `CpaAccountAffinity`.
    """
    raw = str(ledger_path)
    if raw == ":memory:":
        raise ValueError(
            "cliproxy (CPA path) is configured but ledger_path=':memory:': "
            "CPA account affinity needs a persistent store; provide a persistent ledger_path, "
            "or inject Gateway(cpa_affinity=...)"
        )
    return Path(raw).expanduser().parent / ".cpa-affinity.sqlite3"


def _attempt_reason(provider_id: str, exc: "_Retryable") -> str:
    """The one-line rejection reason the client sees: **carries the upstream's own words**.

    With only `provider: invalid_request`, troubleshooting means digging through the journal -- measured (2026-10-29):
    the whole chain the client got was "deepseek_anthropic: invalid_request | ...", while the real cause
    `The content[].thinking in the thinking mode must be passed back to the API`
    existed only in the logs. The upstream's own words are cut to 200 characters and squashed into one line (they go into the HTTP response body and logs).
    """
    detail = " ".join(str(exc)[:400].split())[:200]
    suffix = f" ({detail})" if detail and detail != exc.reason else ""
    return f"{provider_id}: {exc.reason}{suffix}"


class _Retryable(Exception):
    """A failure that switching to another provider might fix -- remembered within this request, then we keep trying."""

    def __init__(self, reason: str, error_class: str, retry_after_s: float | None,
                 detail: str = "", status: int = 502, *,
                 diagnostic_code: str | None = None, source: str | None = None) -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.error_class = error_class
        self.retry_after_s = retry_after_s
        self.status = status
        self.diagnostic_code = diagnostic_code
        self.source = source


class _Fatal(Exception):
    def __init__(self, status: int, error_class: str, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.error_class = error_class
        self.reason = reason


# --------------------------------------------------------------------------- Utilities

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
    """Recognize a truncated response from a reasoning model that returned 200 with only thinking."""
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
    """IR version of the thinking-only truncation criterion (synonymous with `_thinking_only_truncation`).

    Both criteria must exist together: same-protocol pass-through reads the raw JSON, while cross-protocol has only IR.
    They answer the same question, so any change on one side must be mirrored on the other.
    """
    if result.stop != "max_tokens":
        return False
    return (any(p.kind == "thinking" for p in result.parts)
            and all(p.kind == "thinking" or (p.kind == "text" and not p.text) for p in result.parts))


def _stream_error_event(data: str) -> Event | None:
    """A native stream only observes the error envelope; it does not go through the semantic codec, let alone rewrite bytes."""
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
    """When an in-stream error has no HTTP status, supply one from the protocol error type; never treat HTTP 200 as success."""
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
    """The reset duration the upstream **itself states** (header > body), None if absent.

    ⛔ Take only readings "with provenance": `core.rest.rest_for` yields a local fallback value when there is no upstream reading,
    and that value is the Router's backoff policy's business; it must not pose as an upstream reading here.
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
