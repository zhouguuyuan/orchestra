"""Configuration loading.

Two invariants:
  1. Configuration contains environment-variable names, never API keys; keys stay out of Git.
  2. Agents request model aliases (smart / fast); the gateway chooses the actual model.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from math import isfinite
from pathlib import Path

import yaml

from .cpa_accounts import CpaAccountsError, load_manual
from .external_sub import ExternalSub, parse_external_sub
from .pool import ACTIVE, PoolAccount, build_variants, load_accounts
from .targets import (
    ExecutionTarget,
    TargetError,
    derive_aliases,
    parse_execution_targets,
    parse_model_pools,
)
from .types import (
    CliproxySpec,
    ControlConfig,
    DiscoverySpec,
    MeterSpec,
    ModelSpec,
    PaygLimits,
    ProviderSpec,
    UsageEndpointSpec,
    WindowSpec,
    parse_moment,
)

DEFAULT_ALIAS = "smart"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AliasSpec:
    name: str
    targets: tuple[tuple[str, str], ...] = ()   # (provider_id, model_name)


@dataclass
class GatewayConfig:
    providers: dict[str, ProviderSpec] = field(default_factory=dict)
    aliases: dict[str, AliasSpec] = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    source_path: str | None = None
    # Number of variables loaded from settings.env_file; 0 means unconfigured or absent.
    extra_env_loaded: int = 0
    # Account pool (see pool.py). Without a pool section, these three defaults preserve existing behavior.
    pool_file: str | None = None
    pool_accounts: tuple[PoolAccount, ...] = ()
    pool_skipped: int = 0
    # Control plane: Plan lifecycle and notifications. Without control, use defaults.
    # Note that drain_headroom=0.10 changes routing behavior (see types.ControlConfig).
    control: ControlConfig = field(default_factory=ControlConfig)
    # Request/response middleware (see core/middleware.py); omitted means an empty, behavior-preserving chain.
    middleware: tuple = ()
    # Routing groups (see core/groups.py); omitted leaves model_aliases alone, preserving behavior.
    groups: dict = field(default_factory=dict)
    # Manual account overlay (see cpa_accounts.py); None means neither configuration nor discovery.
    cpa_accounts_file: str | None = None
    # External agent tasks are separate from HTTP model pools and do not join /v1/messages provider routing.
    external_sub: ExternalSub | None = None
    backend_plugins: dict[str, bool] = field(default_factory=dict)
    # Unified execution targets: agent/gateway/model/account attributes plus optional HTTP backend binding.
    # Omitting execution_targets preserves existing model_aliases behavior.
    execution_targets: dict[str, ExecutionTarget] = field(default_factory=dict)
    # Unified Sub pools: ordered target IDs. Derive HTTP aliases from these; never maintain both independently.
    model_pools: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Alias names derived from the unified catalog rather than handwritten candidates.
    # Management views do not count these as missing candidates.
    derived_aliases: frozenset[str] = frozenset()

    # ------------------------------------------------------------------ Construction

    @classmethod
    def load(cls, path: str | Path) -> "GatewayConfig":
        p = Path(path)
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ConfigError(f"{p}: top level must be a mapping")
        for section in ("settings", "providers", "model_aliases"):
            if raw.get(section) is not None and not isinstance(raw[section], dict):
                raise ConfigError(f"{section} must be a mapping")

        settings = raw.get("settings") or {}
        for flag in ("native_claude_bridge", "native_cliweave_bridge"):
            if flag in settings and type(settings[flag]) is not bool:
                raise ConfigError(f"settings.{flag} must be a boolean")
        cfg = cls(
            settings=settings,
            source_path=str(p),
            control=_parse_control(raw.get("control")),
            middleware=_parse_middleware(raw.get("middleware")),
        )
        try:
            cfg.external_sub = parse_external_sub(raw.get("external_sub"))
            from .backend_plugins import parse_backend_plugins

            cfg.backend_plugins = parse_backend_plugins(raw.get("backend_plugins"))
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        # Keys live only in the environment or credential files; configuration stores variable names only.
        env_files = cfg.settings.get("env_files")
        if env_files is None:
            cfg.extra_env_loaded = load_env_file(cfg.settings.get("env_file"))
        else:
            if not isinstance(env_files, list) or not env_files:
                raise ConfigError("settings.env_files must be a nonempty list")
            cfg.extra_env_loaded = sum(load_env_file(item) for item in env_files)

        for pid, spec in (raw.get("providers") or {}).items():
            cfg.providers[pid] = _parse_provider(
                pid, spec, default_proxy=cfg.settings.get("proxy") or None
            )
        # Merge the manual account overlay before group-consistency checks. Like configured accounts,
        # it is an entry point to the same manual layer, so reject conflicts during loading.
        cfg.cpa_accounts_file = _manual_accounts_path(cfg.settings, p, cfg.providers)
        _apply_manual_accounts(cfg, cfg.cpa_accounts_file)
        # Providers in the same group (for example, Gemini and Opus in one Google group) must share an account mapping;
        # otherwise the same upstream account appears to have different pool capacity across providers.
        _check_cliproxy_groups(cfg.providers)

        for alias, targets in (raw.get("model_aliases") or {}).items():
            parsed: list[tuple[str, str]] = []
            for t in targets:
                if isinstance(t, str) and "/" in t:
                    prov, model = t.split("/", 1)
                elif isinstance(t, dict):
                    prov, model = t.get("provider"), t.get("model")
                else:
                    raise ConfigError(f"alias {alias}: cannot resolve target {t!r}")
                if prov not in cfg.providers:
                    raise ConfigError(f"alias {alias}: unknown provider {prov!r}")
                if model not in cfg.providers[prov].models:
                    raise ConfigError(
                        f"alias {alias}: provider {prov!r} does not declare model {model!r}"
                    )
                parsed.append((prov, model))
            cfg.aliases[alias] = AliasSpec(name=alias, targets=tuple(parsed))

        # Parse and validate all four unified-target attributes first; derive HTTP projections after pool expansion.
        has_targets = "execution_targets" in raw
        has_pools = "model_pools" in raw
        if has_targets != has_pools:
            raise ConfigError("execution_targets and model_pools must be configured together")
        try:
            cfg.execution_targets = parse_execution_targets(
                raw.get("execution_targets"), cfg.providers, cfg.external_sub
            )
            cfg.model_pools = parse_model_pools(
                raw.get("model_pools"), cfg.execution_targets, cfg.aliases
            )
        except TargetError as exc:
            raise ConfigError(str(exc)) from exc

        # Parse routing groups before pool expansion: members may refer to template IDs,
        # which _apply_pool expands into per-account copies just like aliases.
        from .core.groups import GroupError, parse_groups

        try:
            cfg.groups = parse_groups(raw.get("groups"), cfg.providers, cfg.aliases)
        except GroupError as exc:
            raise ConfigError(str(exc)) from exc

        # Expand account pools after alias resolution: expansion rewrites template IDs to account-variant IDs,
        # while the preceding loop validates that each alias points to an existing provider and model.
        _apply_pool(cfg, raw.get("pool"))
        for target in cfg.execution_targets.values():
            if target.provider is not None and target.provider not in cfg.providers:
                raise ConfigError(
                    f"execution_targets.{target.id}: bind an expanded account provider, not an already-expanded pool template"
                )

        # Derive unified-pool HTTP projections from the canonical catalog; reject handwritten aliases with the same names.
        if cfg.execution_targets:
            derived = set()
            for name, targets in derive_aliases(cfg.execution_targets, cfg.model_pools).items():
                if name in cfg.aliases:
                    raise ConfigError(
                        f"alias {name} conflicts with an entry derived from unified execution targets; do not define it twice"
                    )
                cfg.aliases[name] = AliasSpec(name=name, targets=targets)
                derived.add(name)
            cfg.derived_aliases = frozenset(derived)

        cfg.validate()
        return cfg

    # ------------------------------------------------------------------ Validation

    def validate(self) -> None:
        native_only = bool(self.execution_targets) and all(
            target.provider is None for target in self.execution_targets.values()
        )
        if not self.providers and not native_only:
            raise ConfigError("At least one provider or native execution target is required")
        for pid, spec in self.providers.items():
            if spec.tier < 1:
                raise ConfigError(f"{pid}: tier must be a positive integer")
            if spec.windows and spec.billing == "plan":
                names = [w.name for w in spec.windows]
                if len(set(names)) != len(names):
                    raise ConfigError(f"{pid}: duplicate window names {names}")
        if not self.aliases and not self.groups and not native_only:
            raise ConfigError("At least one model_aliases entry, groups entry, or native execution target is required")
        for alias, a in self.aliases.items():
            if not a.targets:
                raise ConfigError(f"alias {alias}: no targets")

    # ------------------------------------------------------------------ Queries

    def candidates(self, alias: str) -> list[tuple[ProviderSpec, ModelSpec]]:
        a = self.aliases.get(alias)
        if a is not None:
            targets = a.targets
        else:
            g = self.groups.get(alias)
            if g is None:
                raise ConfigError(
                    f"Unknown model alias/group {alias!r}; "
                    f"available aliases: {sorted(self.aliases)}; groups: {sorted(self.groups)}"
                )
            targets = g.members
        out = []
        for pid, mname in targets:
            spec = self.providers[pid]
            out.append((spec, spec.models[mname]))
        return out

    def uses_native_backend(self, alias: object) -> bool:
        """Send pools containing native targets to heterogeneous execution, not only their HTTP projection."""
        if not isinstance(alias, str):
            return False
        from .claude_bridge import bridges

        return any(
            self.execution_targets[target_id].provider is None
            and (not self.execution_targets[target_id].native_session_only
                 or bridges(self, self.execution_targets[target_id]))
            for target_id in self.model_pools.get(alias, ())
        )

    def is_ordered(self, alias: str) -> bool:
        """Whether this entry tries members strictly in order (group routing=order).

        Order decides only which member is tried first; it never bypasses admission, quota, or breaker checks.
        Router._pick_role_plan comments and tests establish that boundary.
        """
        g = self.groups.get(alias)
        return g is not None and g.routing == "order"

    def api_key(self, spec: ProviderSpec) -> str | None:
        """Prefer an inline account-pool key; otherwise read the declared environment variable.

        The order matters: pool variants inherit one api_key_env name from their template.
        Reading the environment first would give every variant the same key,
        silently reducing the pool to one account.
        """
        return spec.api_key or os.environ.get(spec.api_key_env) or None

    def missing_keys(self) -> list[str]:
        return sorted(
            spec.api_key_env
            for spec in self.providers.values()
            if not self.api_key(spec)
        )


def load_env_file(path: str | Path | None) -> int:
    """Load an `export K=V` credential file into os.environ.

    This makes the no-keys-in-config invariant practical, rather than requiring users
    to export every key manually and risking plaintext keys being placed in YAML.

    Existing environment variables are never overwritten, following standard dotenv semantics
    and allowing temporary overrides such as `K=v cmd`.
    """
    if not path:
        return 0
    p = Path(path).expanduser()
    if not p.is_file():
        raise ConfigError(f"settings.env_file does not exist: {p}")

    n = 0
    for lineno, raw_line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, val = line.partition("=")
        key = key.strip()
        if not sep or not key:
            raise ConfigError(f"{p}:{lineno}: expected KEY=VALUE")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key not in os.environ:
            os.environ[key] = val
            n += 1
    return n


def _parse_provider(pid: str, raw: dict, default_proxy: str | None = None) -> ProviderSpec:
    if not isinstance(raw, dict):
        raise ConfigError(f"provider {pid}: must be a mapping")
    for req in ("adapter", "base_url", "api_key_env", "cache_domain"):
        if req not in raw:
            raise ConfigError(f"provider {pid}: missing field {req}")

    models: dict[str, ModelSpec] = {}
    for mname, mraw in (raw.get("models") or {}).items():
        mraw = mraw or {}
        models[mname] = ModelSpec(
            name=mname,
            capabilities=frozenset(mraw.get("capabilities") or []),
            context=int(mraw.get("context") or 0),
        )
    if not models:
        raise ConfigError(f"provider {pid}: no models declared")
    inline_tools = raw.get("supports_inline_tool_additions", True)
    if not isinstance(inline_tools, bool):
        raise ConfigError(f"provider {pid}: supports_inline_tool_additions must be a boolean")
    thinking_echo = raw.get("thinking_echo_required", False)
    if not isinstance(thinking_echo, bool):
        raise ConfigError(f"provider {pid}: thinking_echo_required must be a boolean")
    last_resort = raw.get("last_resort", False)
    if type(last_resort) is not bool:
        raise ConfigError(f"provider {pid}: last_resort must be a boolean; strings cannot authorize paid fallback")
    billing = raw.get("billing", "plan")
    if not isinstance(billing, str) or billing not in {"plan", "payg", "free"}:
        raise ConfigError(f"provider {pid}: billing must be plan, payg, or free")
    timeout = raw.get("timeout_s", 600.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not isfinite(timeout) or timeout <= 0:
        raise ConfigError(f"provider {pid}: timeout_s must be finite and positive")

    try:
        windows = tuple(
            WindowSpec(
                name=str(w["name"]),
                seconds=int(w["seconds"]),
                limit=float(w["limit"]),
                mode=str(w.get("mode") or "rolling"),
            )
            for w in (raw.get("windows") or [])
        )
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(
            f"provider {pid}: windows must declare name and finite, positive seconds and limit"
        ) from exc

    meter_raw = raw.get("meter") or {}
    meter = MeterSpec(
        input=float(meter_raw.get("input", 1.0)),
        output=float(meter_raw.get("output", 1.0)),
        cache_read=float(meter_raw.get("cache_read", 0.1)),
        cache_write=float(meter_raw.get("cache_write", 1.25)),
    )

    cliproxy = _parse_cliproxy(pid, raw.get("cliproxy"))
    usage = _parse_usage_endpoint(pid, raw.get("usage"), cliproxy=cliproxy)
    if cliproxy is not None and cliproxy.discover is not None:
        # Mirroring needs a management endpoint and credential file. The auth_file location also determines
        # the runtime auth/ directory beside it, so accept a file reference, not an environment variable.
        if usage is None or not usage.auth_file:
            raise ConfigError(
                f"provider {pid}: cliproxy.discover requires usage.auth_file "
                "(management key file used to locate the runtime auth/ directory)"
            )
        if usage.format not in ("cpa_management", "cpa_antigravity"):
            raise ConfigError(
                f"provider {pid}: cliproxy.discover only supports usage.format="
                "cpa_management / cpa_antigravity"
            )
    protocols = _parse_protocols(pid, raw.get("protocols"))
    translate = raw.get("translate", False)
    if not isinstance(translate, bool):
        raise ConfigError(f"provider {pid}: translate must be a boolean")
    # CPA official readings are injected by ledger key, one per provider, without a model component.
    # For a multi-model provider, refresh samples only next(iter(models)), so another model's
    # account selection could silently reuse the wrong model's remaining quota (for example, Gemini quota
    # for Opus). Require separate single-model providers in the same group during loading.
    if usage is not None and usage.format in {"cpa_antigravity", "cpa_management"} and len(models) != 1:
        raise ConfigError(
            f"provider {pid}: usage.format={usage.format!r} requires exactly 1 model, "
            f"got {sorted(models)}; quota uses provider ledger_key rather than model-specific accounts; "
            "split into single-model providers in the same cliproxy.group"
        )

    return ProviderSpec(
        id=pid,
        adapter=str(raw["adapter"]),
        base_url=str(raw["base_url"]).rstrip("/"),
        api_key_env=str(raw["api_key_env"]),
        cache_domain=str(raw["cache_domain"]),
        quota_key=str(raw.get("quota_key") or ""),
        billing=billing,
        tier=int(raw.get("tier", 99)),
        last_resort=last_resort,
        priority=int(raw.get("priority") or 0),
        timeout_s=float(timeout),
        models=models,
        windows=windows,
        meter=meter,
        probe_model=raw.get("probe_model"),
        # Subscription expiry; account variants may override it with their own expiry (see pool.build_variants).
        # Accounts expanded from one template do not have to expire together.
        expires_at=_parse_time(pid, "expires_at", raw.get("expires_at")),
        # Provider quota-block size (see policy.py); None uses the global control value.
        activation_quantum=_opt_unit(pid, "activation_quantum", raw.get("activation_quantum")),
        fragment_floor=_opt_unit(pid, "fragment_floor", raw.get("fragment_floor")),
        # Provider proxy takes precedence; "none" or "" explicitly selects direct access over the global proxy.
        proxy=_resolve_proxy(raw.get("proxy"), default_proxy),
        # Accept only string-to-string headers. Reject numeric/list values now rather than at outbound send time.
        headers=_parse_headers(pid, raw.get("headers")),
        supports_inline_tool_additions=inline_tools,
        thinking_echo_required=thinking_echo,
        usage=usage,
        cliproxy=cliproxy,
        protocols=protocols,
        translate=translate,
    )


def _parse_middleware(raw: object) -> tuple:
    """Parse `middleware: [max_tokens_floor, {name: ..., floor: 2048}]` into a tuple.

    Only built-in names are allowed: configuration is not a code-loading entry point.
    Reject misspellings on load rather than silently omitting an intended hook.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("middleware must be a list")
    from .core.middleware import BUILTINS

    for item in raw:
        spec = {"name": item} if isinstance(item, str) else item
        if not isinstance(spec, dict) or not spec.get("name"):
            raise ConfigError(f"Unrecognized middleware entry: {item!r}")
        name = spec["name"]
        if name not in BUILTINS:
            raise ConfigError(
                f"Unknown middleware: {name!r}; available: {sorted(BUILTINS)}"
            )
    return tuple(raw)


def _parse_protocols(pid: str, raw: object) -> dict[str, str]:
    """Provider-declared native protocol endpoints: `{anthropic: <base_url>, ...}`.

    Accept only known protocol names and HTTP(S) URLs. A misspelled protocol could silently
    remove a routing leg, so reject it during loading.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"provider {pid}: protocols must be a mapping")
    known = {"anthropic", "openai", "responses"}
    out: dict[str, str] = {}
    for name, url in raw.items():
        if name not in known:
            raise ConfigError(
                f"provider {pid}: unknown protocol {name!r} in protocols; available: {sorted(known)}"
            )
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ConfigError(f"provider {pid}: protocols.{name} must be an http(s) URL")
        out[str(name)] = url.rstrip("/")
    return out


_CLIPROXY_KEYS = {"group", "accounts", "discover"}
_CLIPROXY_DISCOVER_KEYS = {"provider", "model"}
# A CPA auth-file prefix is one segment: start with a letter/digit, followed by letters/digits, '_' or '-'.
# No path separators or dot segments: these could allow traversal or unintended account sharing.
_CLIPROXY_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def _parse_discovery(pid: str, raw: object) -> DiscoverySpec | None:
    """Parse discover as a provider-name string or `{provider, model?}`."""
    if raw is None:
        return None
    if isinstance(raw, str):
        provider, model = raw, None
    elif isinstance(raw, dict):
        unknown = sorted((k for k in raw if k not in _CLIPROXY_DISCOVER_KEYS), key=str)
        if unknown:
            raise ConfigError(
                f"provider {pid}: cliproxy.discover has unknown keys {unknown}; "
                f"available: {sorted(_CLIPROXY_DISCOVER_KEYS)}"
            )
        provider, model = raw.get("provider"), raw.get("model")
    else:
        raise ConfigError(f"provider {pid}: cliproxy.discover must be a string or mapping")
    if not isinstance(provider, str) or not provider.strip():
        raise ConfigError(f"provider {pid}: cliproxy.discover.provider must be a nonempty string")
    if model is not None and (not isinstance(model, str) or not model):
        raise ConfigError(f"provider {pid}: cliproxy.discover.model must be a nonempty string")
    return DiscoverySpec(provider=provider.strip(), model=model)


def _parse_accounts(
    pid: str, accounts_raw: object, *, allow_empty: bool
) -> dict[str, str]:
    if not isinstance(accounts_raw, dict):
        raise ConfigError(f"provider {pid}: cliproxy.accounts must be a mapping")
    if not accounts_raw and not allow_empty:
        raise ConfigError(f"provider {pid}: cliproxy.accounts must be a nonempty mapping")

    accounts: dict[str, str] = {}
    filenames: set[str] = set()
    for prefix, filename in accounts_raw.items():
        if not isinstance(prefix, str) or not _CLIPROXY_PREFIX_RE.fullmatch(prefix):
            raise ConfigError(
                f"provider {pid}: invalid prefix {prefix!r} in cliproxy.accounts; "
                "must match [A-Za-z0-9][A-Za-z0-9_-]*"
            )
        if not isinstance(filename, str) or not filename:
            raise ConfigError(
                f"provider {pid}: cliproxy.accounts[{prefix!r}] must be a nonempty string"
            )
        if filename in (".", "..") or "/" in filename or "\\" in filename:
            raise ConfigError(
                f"provider {pid}: cliproxy.accounts[{prefix!r}]={filename!r} must be a "
                "basename (no directory separators, '.' or '..')"
            )
        if filename in filenames:
            raise ConfigError(
                f"provider {pid}: multiple cliproxy.accounts prefixes point to the same file "
                f"{filename!r}, duplicating the account and fabricating pool capacity"
            )
        filenames.add(filename)
        accounts[prefix] = filename
    return accounts


def _parse_cliproxy(pid: str, raw: object) -> CliproxySpec | None:
    """Parse the optional provider.cliproxy section; omission returns None and preserves existing behavior.

    accounts supplies the manual mapping, not duplicated under usage. With discover, it may be empty:
    the CPA management API then mirrors every account. Reject configurations lacking both.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"provider {pid}: cliproxy must be a mapping")
    unknown = sorted((k for k in raw if k not in _CLIPROXY_KEYS), key=str)
    if unknown:
        raise ConfigError(
            f"provider {pid}: cliproxy has unknown keys {unknown}; available: {sorted(_CLIPROXY_KEYS)}"
        )

    group = raw.get("group")
    if not isinstance(group, str) or not group.strip():
        raise ConfigError(f"provider {pid}: cliproxy.group must be a nonempty string")

    discover = _parse_discovery(pid, raw.get("discover"))
    accounts = _parse_accounts(pid, raw.get("accounts", {}), allow_empty=discover is not None)
    if not accounts and discover is None:
        raise ConfigError(f"provider {pid}: cliproxy.accounts must be a nonempty mapping")
    return CliproxySpec(group=group, accounts=accounts, discover=discover)


def _check_cliproxy_groups(providers: dict[str, ProviderSpec]) -> None:
    """Providers in one group must declare identical accounts and discover values."""
    seen: dict[str, tuple[str, dict[str, str], DiscoverySpec | None]] = {}
    for pid, spec in providers.items():
        cp = spec.cliproxy
        if cp is None:
            continue
        prev = seen.get(cp.group)
        if prev is None:
            seen[cp.group] = (pid, cp.accounts, cp.discover)
        elif prev[1] != cp.accounts:
            raise ConfigError(
                f"provider {pid}: cliproxy.group {cp.group!r} accounts differ from "
                f"provider {prev[0]}; a group must share one account mapping"
            )
        elif prev[2] != cp.discover:
            raise ConfigError(
                f"provider {pid}: cliproxy.group {cp.group!r} discover differs from "
                f"provider {prev[0]}; a group must share one discovery rule"
            )


def _manual_accounts_path(
    settings: dict, config_path: Path, providers: dict[str, ProviderSpec]
) -> str | None:
    """Use explicit settings.cpa_accounts_file first; otherwise enable the default overlay path only
    when discover is configured, so ordinary configurations do not acquire an unexpected state file."""
    explicit = settings.get("cpa_accounts_file")
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit.strip():
            raise ConfigError("settings.cpa_accounts_file must be a nonempty path string")
        return str(Path(explicit).expanduser())
    if any(
        spec.cliproxy is not None and spec.cliproxy.discover is not None
        for spec in providers.values()
    ):
        return str(config_path.parent / "cpa-accounts.manual.json")
    return None


def _apply_manual_accounts(cfg: GatewayConfig, path: str | None) -> None:
    """Merge the manually managed overlay into every provider in the same group.

    Reject conflicts on load: one prefix pointing to two files, or one file assigned to two prefixes,
    would make pool capacity and account identity impossible to reconcile.
    """
    try:
        overlay = load_manual(path)
    except CpaAccountsError as exc:
        raise ConfigError(str(exc)) from exc
    if not overlay:
        return
    known_groups = {
        spec.cliproxy.group
        for spec in cfg.providers.values()
        if spec.cliproxy is not None
    }
    unknown = sorted(set(overlay) - known_groups)
    if unknown:
        raise ConfigError(
            f"Manual account file {path} contains unknown cliproxy.group values {unknown}; "
            f"known groups: {sorted(known_groups)}"
        )
    for pid, spec in list(cfg.providers.items()):
        cp = spec.cliproxy
        if cp is None or cp.group not in overlay:
            continue
        merged = dict(cp.accounts)
        filenames = set(merged.values())
        for prefix, filename in overlay[cp.group].items():
            if prefix in merged and merged[prefix] != filename:
                raise ConfigError(
                    f"provider {pid}: manual account {prefix!r} points to both "
                    f"{merged[prefix]!r} and {filename!r}"
                )
            if filename in filenames and merged.get(prefix) != filename:
                raise ConfigError(
                    f"provider {pid}: manual account file {filename!r} is already assigned to another prefix"
                )
            merged[prefix] = filename
            filenames.add(filename)
        cfg.providers[pid] = replace(
            spec, cliproxy=CliproxySpec(group=cp.group, accounts=merged,
                                       discover=cp.discover)
        )


_USAGE_KEYS = {"path", "auth", "format", "auth_file", "auth_env", "live_readout",
               "window_map", "stale_after_s"}


def _parse_usage_endpoint(
    pid: str, raw: object, cliproxy: CliproxySpec | None = None
) -> UsageEndpointSpec | None:
    """Parse the provider usage section for official quota endpoints; omission returns None, preserving behavior.

    Reject unknown keys, as in control: a typo such as windowmap for window_map would otherwise
    be discarded silently, leaving configured official readings inactive and hard to diagnose.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"provider {pid}: usage must be a mapping")
    unknown = sorted(set(raw) - _USAGE_KEYS)
    if unknown:
        raise ConfigError(f"provider {pid}: usage has unknown keys {unknown}; available: {sorted(_USAGE_KEYS)}")

    wmap_raw = raw.get("window_map") or {}
    if not isinstance(wmap_raw, dict) or not wmap_raw:
        raise ConfigError(
            f"provider {pid}: usage.window_map is required because upstream and local window names differ; "
            "without a mapping, official readings cannot be assigned to local windows"
        )
    auth = str(raw.get("auth") or "bearer")
    if auth not in ("bearer", "x-api-key", "webui-password"):
        raise ConfigError(
            f"provider {pid}: unknown usage.auth={auth!r}; "
            "expected bearer / x-api-key / webui-password"
        )
    fmt = str(raw.get("format") or "usage")
    if fmt not in ("usage", "cpa_management", "antigravity_limits", "cpa_antigravity"):
        raise ConfigError(f"provider {pid}: usage.format={fmt!r} is unknown")
    auth_file = raw.get("auth_file")
    if fmt == "cpa_management" and not auth_file:
        raise ConfigError(f"provider {pid}: cpa_management requires usage.auth_file")
    if fmt == "cpa_antigravity":
        if cliproxy is None:
            raise ConfigError(
                f"provider {pid}: usage.format='cpa_antigravity' also requires provider.cliproxy"
            )
        if not (raw.get("auth_env") or auth_file):
            raise ConfigError(
                f"provider {pid}: cpa_antigravity requires usage.auth_env or "
                "usage.auth_file; reference management credentials explicitly, never substitute an inference API key"
            )
    if auth == "webui-password" and not (raw.get("auth_env") or auth_file):
        raise ConfigError(
            f"provider {pid}: usage.auth=webui-password requires usage.auth_env "
            "(or usage.auth_file); quota and inference endpoints use different credentials"
        )
    stale = raw.get("stale_after_s")
    return UsageEndpointSpec(
        path=str(raw.get("path") or "/v1/usage"),
        auth=auth,
        format=fmt,
        auth_file=None if auth_file is None else str(auth_file),
        auth_env=None if raw.get("auth_env") is None else str(raw.get("auth_env")),
        live_readout=bool(raw.get("live_readout") or False),
        window_map={str(k): str(v) for k, v in wmap_raw.items()},
        stale_after_s=None if stale is None else float(stale),
    )


def _parse_time(pid: str, key: str, raw: object) -> float | None:
    """parse_moment with provider context; the single underlying parser lives in types.py."""
    try:
        return parse_moment(raw)
    except ValueError as exc:
        raise ConfigError(
            f"provider {pid}: {key} is not an ISO 8601 timestamp (for example, 2026-11-01T00:00:00Z): {raw!r}"
        ) from exc


_CONTROL_KEYS = {
    "drain_headroom", "recover_headroom", "expiring_soon_s", "pool_capacity_low",
    "tick_s", "forecast_horizon_s", "expiry_warn_s", "payg",
    "activation_quantum", "fragment_floor",
    "admit_max_percent", "official_stale_s", "official_refresh_s",
    "recovery_min_dwell_s", "recovery_check_interval_s",
    "notify_desktop", "notify_telegram", "telegram_token_env",
    "telegram_chat_id_env", "notify_proxy",
}
_PAYG_KEYS = {"daily_soft_limit_usd", "daily_hard_limit_usd", "mode"}


def _parse_control(raw: object) -> ControlConfig:
    """Parse control; omitting the section uses all defaults.

    Reject unknown keys instead of ignoring them. A typo such as drainheadroom for drain_headroom
    would otherwise be discarded, leaving behavior apparently inconsistent with configuration.
    Failing during loading is easier to diagnose than a setting that silently does nothing.
    """
    base = ControlConfig()
    if raw is None:
        return base
    if not isinstance(raw, dict):
        raise ConfigError("control: must be a mapping")
    unknown = sorted(set(raw) - _CONTROL_KEYS)
    if unknown:
        raise ConfigError(f"control: unknown keys {unknown}; available: {sorted(_CONTROL_KEYS)}")

    payg_raw = raw.get("payg") or {}
    if not isinstance(payg_raw, dict):
        raise ConfigError("control.payg: must be a mapping")
    unknown = sorted(set(payg_raw) - _PAYG_KEYS)
    if unknown:
        raise ConfigError(f"control.payg: unknown keys {unknown}; available: {sorted(_PAYG_KEYS)}")

    try:
        payg = PaygLimits(
            daily_soft_limit_usd=_opt_float(payg_raw.get("daily_soft_limit_usd")),
            daily_hard_limit_usd=_opt_float(payg_raw.get("daily_hard_limit_usd")),
            mode=str(payg_raw.get("mode") or base.payg.mode),
        )
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError("control.payg: spending limits must be finite and nonnegative, or null") from exc

    def finite_num(key: str, value: object) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ConfigError(f"control.{key}: must be a finite number") from exc
        if not isfinite(number):
            raise ConfigError(f"control.{key}: must be a finite number")
        return number

    def num(key: str, default: float) -> float:
        v = raw.get(key, default)
        return default if v is None else finite_num(key, v)

    # A YAML boolean is not a duration: false must not silently disable dwell.
    dwell_raw = raw.get("recovery_min_dwell_s", base.recovery_min_dwell_s)
    if dwell_raw is None:
        dwell_raw = base.recovery_min_dwell_s
    try:
        if isinstance(dwell_raw, bool):
            raise ValueError("boolean duration")
        recovery_min_dwell_s = float(dwell_raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(
            "control: recovery_min_dwell_s must be finite, nonnegative seconds; booleans are not accepted"
        ) from exc

    tiers = raw.get("expiry_warn_s")
    control = ControlConfig(
        drain_headroom=num("drain_headroom", base.drain_headroom),
        recover_headroom=num("recover_headroom", base.recover_headroom),
        expiring_soon_s=num("expiring_soon_s", base.expiring_soon_s),
        pool_capacity_low=int(raw.get("pool_capacity_low", base.pool_capacity_low)),
        tick_s=num("tick_s", base.tick_s),
        forecast_horizon_s=num("forecast_horizon_s", base.forecast_horizon_s),
        expiry_warn_s=(
            tuple(sorted(finite_num("expiry_warn_s", x) for x in tiers))
            if tiers else base.expiry_warn_s
        ),
        activation_quantum=num("activation_quantum", base.activation_quantum),
        fragment_floor=num("fragment_floor", base.fragment_floor),
        admit_max_percent=num("admit_max_percent", base.admit_max_percent),
        official_stale_s=num("official_stale_s", base.official_stale_s),
        official_refresh_s=num("official_refresh_s", base.official_refresh_s),
        recovery_min_dwell_s=recovery_min_dwell_s,
        recovery_check_interval_s=num(
            "recovery_check_interval_s", base.recovery_check_interval_s
        ),
        payg=payg,
        notify_desktop=bool(raw.get("notify_desktop", base.notify_desktop)),
        notify_telegram=bool(raw.get("notify_telegram", base.notify_telegram)),
        telegram_token_env=str(raw.get("telegram_token_env", base.telegram_token_env)),
        telegram_chat_id_env=str(raw.get("telegram_chat_id_env", base.telegram_chat_id_env)),
        notify_proxy=raw.get("notify_proxy", base.notify_proxy),
    )
    if control.tick_s <= 0:
        raise ConfigError("control.tick_s: must be finite, positive seconds; inspection waiting cannot be disabled")
    if control.recover_headroom < control.drain_headroom:
        raise ConfigError(
            f"control: recover_headroom={control.recover_headroom} < "
            f"drain_headroom={control.drain_headroom} would make DRAINING unrecoverable "
            "(once entered, it could not exit); recover must be >= drain"
        )
    if control.payg.mode not in ("availability_first", "cost_first"):
        raise ConfigError(
            f"control.payg.mode={control.payg.mode!r} is unknown; "
            "expected availability_first (alert only, never reject) or cost_first (reject at the hard limit)"
        )
    _check_quantum("control", "activation_quantum", control.activation_quantum)
    _check_floor("control", "fragment_floor", control.fragment_floor)
    if (
        not isfinite(control.recovery_min_dwell_s)
        or control.recovery_min_dwell_s < 0.0
    ):
        raise ConfigError(
            f"control: recovery_min_dwell_s={control.recovery_min_dwell_s} is out of range; "
            "must be finite, nonnegative seconds (0 considers recovery immediately after downgrade)"
        )
    if (
        not isfinite(control.recovery_check_interval_s)
        or control.recovery_check_interval_s < 0.0
    ):
        raise ConfigError(
            f"control: recovery_check_interval_s={control.recovery_check_interval_s} is out of range; "
            "must be finite, nonnegative seconds (0 considers recovery whenever eligible)"
        )
    return control


def _check_quantum(where: str, key: str, value: float) -> None:
    """Quantum is normalized to a fully available largest window of 1.0, which is the upper bound.

    Values above 1.0 are not merely stricter: they silently disable normal pool operation.
    No account can supply a block larger than the largest window, so every request enters
    the emergency tier or PAYG despite apparently valid configuration. Reject this during loading.
    """
    if not (0.0 <= value <= 1.0):
        raise ConfigError(
            f"{where}: {key}={value} is out of range; quantum is normalized to a full largest window of 1.0; "
            "must be in [0, 1] (0 disables quantized scheduling)"
        )


def _check_floor(where: str, key: str, value: float) -> None:
    if not (0.0 < value <= 1.0):
        raise ConfigError(
            f"{where}: {key}={value} is out of range; the emergency threshold is a fraction of a block; "
            "must be in (0, 1] (1.0 requires a full block even for fragments)"
        )


def _opt_float(raw: object) -> float | None:
    return None if raw is None else float(raw)


def _opt_unit(pid: str, key: str, raw: object) -> float | None:
    """Provider-level quantum and threshold use the same two predicates as control.
    Both sections accept the same invalid values; separate checks would eventually miss one."""
    v = _opt_float(raw)
    if v is None:
        return None
    (_check_quantum if key == "activation_quantum" else _check_floor)(
        f"provider {pid}", key, v
    )
    return v


def _parse_headers(pid: str, raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"provider {pid}: headers must be a mapping")
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(v, (str, int, float)) or isinstance(v, bool):
            raise ConfigError(f"provider {pid}: header {k!r} must be scalar, got {type(v).__name__}")
        out[str(k)] = str(v)
    return out


def _resolve_proxy(raw: object, default: str | None) -> str | None:
    """Three states: omitted uses global; a string selects a proxy; false/empty/"none" forces direct access.

    The middle state matters when the global proxy is configured: local mock upstreams and domestic
    providers must be able to opt out explicitly, rather than being sent through the proxy.
    """
    if raw is None:
        return default or None
    if raw is False or raw is True:
        return None if raw is False else default or None
    text = str(raw).strip()
    if text.lower() in ("", "none", "off", "direct", "false"):
        return None
    return text


def _apply_pool(cfg: GatewayConfig, raw: object) -> None:
    """Expand pool templates into one provider variant per listed account.

    Expansion replaces, rather than appends to, cfg.providers: remove each template.
    Keeping it would expose the same account through both its pool variant and template,
    counting one quota allocation as two channels and splitting its ledger.

    An empty pool must raise an error, never silently use a template account unknown to the pool,
    which would assign quota usage and stickiness to the wrong identity.

    :param cfg (GatewayConfig): Configuration with providers/aliases filled; modified in place.
    :param raw (object): The pool section from the configuration file.

    :return None: No return value.

    :raises ConfigError: Invalid structure, missing template, or no available pool accounts.
    """

    if raw is None:
        return
    if not isinstance(raw, dict):
        raise ConfigError("pool: must be a mapping")
    accounts_file = raw.get("accounts_file")
    if not accounts_file:
        raise ConfigError("pool: missing accounts_file")
    templates = raw.get("providers") or []
    if not isinstance(templates, list) or not templates:
        raise ConfigError("pool: providers must be a nonempty list of templates to expand per account")
    for pid in templates:
        if pid not in cfg.providers:
            raise ConfigError(f"pool: unknown template provider {pid!r}")

    everything = load_accounts(accounts_file)
    active = [a for a in everything if a.status == ACTIVE]
    cfg.pool_file = str(accounts_file)
    cfg.pool_accounts = tuple(active)
    # Record non-active counts too, distinguishing an empty pool from a file with only a few entries.
    cfg.pool_skipped = len(everything) - len(active)
    if not active:
        raise ConfigError(
            f"pool: {accounts_file} has {len(everything)} accounts, "
            f"but none has status={ACTIVE}; the pool is empty, refusing to start "
            "(no silent use of template providers; remove the pool section to restore template routing)"
        )

    template_ids = set(templates)
    for pid in templates:
        for vid, spec in build_variants(cfg.providers[pid], active).items():
            cfg.providers[vid] = spec
        del cfg.providers[pid]

    # Replace template IDs in aliases too; otherwise candidates() raises KeyError because the template is gone.
    # Expand in account order while preserving the original template order, so routing scores
    # and stickiness do not need to know about the pool expansion layer.
    for alias, spec in cfg.aliases.items():
        rewritten: list[tuple[str, str]] = []
        for pid, model in spec.targets:
            if pid in template_ids:
                rewritten.extend((f"{pid}__{account.slug}", model) for account in active)
            else:
                rewritten.append((pid, model))
        cfg.aliases[alias] = AliasSpec(name=alias, targets=tuple(rewritten))

    # Expand group template IDs for the same reason; otherwise candidates() raises KeyError after template removal.
    for name, group in list(cfg.groups.items()):
        members: list[tuple[str, str]] = []
        for pid, model in group.members:
            if pid in template_ids:
                members.extend((f"{pid}__{account.slug}", model) for account in active)
            else:
                members.append((pid, model))
        cfg.groups[name] = type(group)(
            name=name, members=tuple(members), routing=group.routing
        )
