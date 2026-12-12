"""配置载入。

两条不变量：
  1. 配置文件里**不出现 API key**，只出现环境变量名（key 永不进 git）。
  2. Agent 只请求 **model alias**（smart / fast），真实模型由网关决定。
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
    # settings.env_file 里实际载入了几个变量（0 = 没配或文件不存在）
    extra_env_loaded: int = 0
    # 账号池（见 pool.py）。没配 pool: 段时这三个字段保持默认 ⇒ 行为与从前逐位相同。
    pool_file: str | None = None
    pool_accounts: tuple[PoolAccount, ...] = ()
    pool_skipped: int = 0
    # 控制面（Plan 生命周期 + 通知）。没配 `control:` 段时是**默认值**，
    # ⚠️ 其中 drain_headroom=0.10 会改变路由行为（见 types.ControlConfig）。
    control: ControlConfig = field(default_factory=ControlConfig)
    # 请求/回复改写钩子（见 core/middleware.py）。没配 ⇒ 空链，行为逐位不变。
    middleware: tuple = ()
    # 路由组（见 core/groups.py）。没配 ⇒ 只有 model_aliases，行为逐位不变。
    groups: dict = field(default_factory=dict)
    # 手工账号 overlay（见 cpa_accounts.py）。None ⇒ 没有配置也没有 discover。
    cpa_accounts_file: str | None = None
    # 外部代理任务与HTTP模型池分开；不参与 /v1/messages 的 provider 路由。
    external_sub: ExternalSub | None = None
    backend_plugins: dict[str, bool] = field(default_factory=dict)
    # 统一执行目标：agent/gateway/model/account 四属性 + 可选 HTTP 后端绑定。
    # 没配 execution_targets 时保持旧的 model_aliases 行为逐位不变。
    execution_targets: dict[str, ExecutionTarget] = field(default_factory=dict)
    # 统一 Sub 池：目标 id 的有序序列；HTTP alias 由它派生，不能双写。
    model_pools: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # 由统一目录派生、不属于候选手写范围的 alias 名（管理视图不把它们当成
    # 候选缺失项）。
    derived_aliases: frozenset[str] = frozenset()

    # ------------------------------------------------------------------ 构造

    @classmethod
    def load(cls, path: str | Path) -> "GatewayConfig":
        p = Path(path)
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ConfigError(f"{p}: 顶层必须是 mapping")
        for section in ("settings", "providers", "model_aliases"):
            if raw.get(section) is not None and not isinstance(raw[section], dict):
                raise ConfigError(f"{section} 必须是 mapping")

        settings = raw.get("settings") or {}
        for flag in ("native_claude_bridge", "native_cliweave_bridge"):
            if flag in settings and type(settings[flag]) is not bool:
                raise ConfigError(f"settings.{flag} 必须是布尔值")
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
        # key 只存在于环境 / 凭据文件里；配置里永远只有变量名。
        env_files = cfg.settings.get("env_files")
        if env_files is None:
            cfg.extra_env_loaded = load_env_file(cfg.settings.get("env_file"))
        else:
            if not isinstance(env_files, list) or not env_files:
                raise ConfigError("settings.env_files 必须是非空列表")
            cfg.extra_env_loaded = sum(load_env_file(item) for item in env_files)

        for pid, spec in (raw.get("providers") or {}).items():
            cfg.providers[pid] = _parse_provider(
                pid, spec, default_proxy=cfg.settings.get("proxy") or None
            )
        # 手工账号 overlay 在组一致性检查**之前**并入：它和配置里的 accounts 一样，
        # 是同一份手工层的两个入口，冲突必须在载入期就被拒绝。
        cfg.cpa_accounts_file = _manual_accounts_path(cfg.settings, p, cfg.providers)
        _apply_manual_accounts(cfg, cfg.cpa_accounts_file)
        # 同组（例如 Gemini 与 Opus 共享的 Google 组）必须声明同一份账户映射，
        # 否则同一个上游账号会在不同 provider 里被当成不同容量的池。
        _check_cliproxy_groups(cfg.providers)

        for alias, targets in (raw.get("model_aliases") or {}).items():
            parsed: list[tuple[str, str]] = []
            for t in targets:
                if isinstance(t, str) and "/" in t:
                    prov, model = t.split("/", 1)
                elif isinstance(t, dict):
                    prov, model = t.get("provider"), t.get("model")
                else:
                    raise ConfigError(f"alias {alias}: 无法解析目标 {t!r}")
                if prov not in cfg.providers:
                    raise ConfigError(f"alias {alias}: 未知 provider {prov!r}")
                if model not in cfg.providers[prov].models:
                    raise ConfigError(
                        f"alias {alias}: provider {prov!r} 未声明模型 {model!r}"
                    )
                parsed.append((prov, model))
            cfg.aliases[alias] = AliasSpec(name=alias, targets=tuple(parsed))

        # 统一执行目标与池：先解析并校验四属性；HTTP 投影在 pool 展开后派生。
        has_targets = "execution_targets" in raw
        has_pools = "model_pools" in raw
        if has_targets != has_pools:
            raise ConfigError("execution_targets 与 model_pools 必须同时配置")
        try:
            cfg.execution_targets = parse_execution_targets(
                raw.get("execution_targets"), cfg.providers, cfg.external_sub
            )
            cfg.model_pools = parse_model_pools(
                raw.get("model_pools"), cfg.execution_targets, cfg.aliases
            )
        except TargetError as exc:
            raise ConfigError(str(exc)) from exc

        # 路由组在 pool 展开**之前**解析：成员可能指向池模板 id，_apply_pool
        # 会像改写别名那样把它们展开成各账号的副本。
        from .core.groups import GroupError, parse_groups

        try:
            cfg.groups = parse_groups(raw.get("groups"), cfg.providers, cfg.aliases)
        except GroupError as exc:
            raise ConfigError(str(exc)) from exc

        # 账号池在**别名解析之后**展开：展开要改别名（模板 id → 各账号的变体 id），
        # 而上面的循环已经在校验「别名指向的 provider 与模型存在」。
        _apply_pool(cfg, raw.get("pool"))
        for target in cfg.execution_targets.values():
            if target.provider is not None and target.provider not in cfg.providers:
                raise ConfigError(
                    f"execution_targets.{target.id}: 请绑定展开后的账号 provider，不能绑定已展开的池模板"
                )

        # 统一池的 HTTP 投影由 canonical 目录自动派生；不允许另手写同名 alias。
        if cfg.execution_targets:
            derived = set()
            for name, targets in derive_aliases(cfg.execution_targets, cfg.model_pools).items():
                if name in cfg.aliases:
                    raise ConfigError(
                        f"alias {name} 与统一执行目标派生入口冲突；不要双写"
                    )
                cfg.aliases[name] = AliasSpec(name=name, targets=targets)
                derived.add(name)
            cfg.derived_aliases = frozenset(derived)

        cfg.validate()
        return cfg

    # ------------------------------------------------------------------ 校验

    def validate(self) -> None:
        native_only = bool(self.execution_targets) and all(
            target.native_session_only for target in self.execution_targets.values()
        )
        if not self.providers and not native_only:
            raise ConfigError("至少需要一个 provider 或官方原生会话目标")
        for pid, spec in self.providers.items():
            if spec.tier < 1:
                raise ConfigError(f"{pid}: tier 必须是正整数")
            if spec.windows and spec.billing == "plan":
                names = [w.name for w in spec.windows]
                if len(set(names)) != len(names):
                    raise ConfigError(f"{pid}: 窗口名重复 {names}")
        if not self.aliases and not self.groups and not native_only:
            raise ConfigError("至少需要一个 model_aliases 条目、groups 条目或官方原生会话目标")
        for alias, a in self.aliases.items():
            if not a.targets:
                raise ConfigError(f"alias {alias}: 目标为空")

    # ------------------------------------------------------------------ 查询

    def candidates(self, alias: str) -> list[tuple[ProviderSpec, ModelSpec]]:
        a = self.aliases.get(alias)
        if a is not None:
            targets = a.targets
        else:
            g = self.groups.get(alias)
            if g is None:
                raise ConfigError(
                    f"未知 model alias/group {alias!r}；"
                    f"可用 alias：{sorted(self.aliases)}；group：{sorted(self.groups)}"
                )
            targets = g.members
        out = []
        for pid, mname in targets:
            spec = self.providers[pid]
            out.append((spec, spec.models[mname]))
        return out

    def uses_native_backend(self, alias: object) -> bool:
        """含原生目标的完整池交给异构执行入口，不能只路由HTTP投影。"""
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
        """这个入口是否**严格按成员顺序**尝试（组 routing=order）。

        ⛔ 顺序只决定「先试谁」，不绕过任何准入/额度/熔断检查 —— 这一点由
        Router._pick_role_plan 的注释与测试共同钉住。
        """
        g = self.groups.get(alias)
        return g is not None and g.routing == "order"

    def api_key(self, spec: ProviderSpec) -> str | None:
        """内联 key（账号池）优先，否则读它声明的环境变量。

        顺序不能反：池变体的 `api_key_env` 是从模板继承来的，同一把变量名被
        N 个变体共用 —— 先读环境变量就会让**所有**变体拿到同一把 key，
        池子当场退化成一个账号，而且不报错。
        """
        return spec.api_key or os.environ.get(spec.api_key_env) or None

    def missing_keys(self) -> list[str]:
        return sorted(
            spec.api_key_env
            for spec in self.providers.values()
            if not self.api_key(spec)
        )


def load_env_file(path: str | Path | None) -> int:
    """把 `export K=V` 形式的凭据文件读进 os.environ。

    这不是为了「方便」—— 是为了让「key 不进配置文件」这条不变量在**使用上**
    也成立。否则用户唯一的办法就是手动 export，很容易顺手把 key 敲进 yaml。

    ⛔ 已存在的环境变量**不覆盖**：真实环境优先于文件，这是 dotenv 的标准语义，
    也是让 `K=v cmd` 这种临时覆盖能生效的前提。
    """
    if not path:
        return 0
    p = Path(path).expanduser()
    if not p.is_file():
        raise ConfigError(f"settings.env_file 指向的文件不存在：{p}")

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
            raise ConfigError(f"{p}:{lineno}: 不是 KEY=VALUE 形式")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key not in os.environ:
            os.environ[key] = val
            n += 1
    return n


def _parse_provider(pid: str, raw: dict, default_proxy: str | None = None) -> ProviderSpec:
    if not isinstance(raw, dict):
        raise ConfigError(f"provider {pid}: 必须是 mapping")
    for req in ("adapter", "base_url", "api_key_env", "cache_domain"):
        if req not in raw:
            raise ConfigError(f"provider {pid}: 缺字段 {req}")

    models: dict[str, ModelSpec] = {}
    for mname, mraw in (raw.get("models") or {}).items():
        mraw = mraw or {}
        models[mname] = ModelSpec(
            name=mname,
            capabilities=frozenset(mraw.get("capabilities") or []),
            context=int(mraw.get("context") or 0),
        )
    if not models:
        raise ConfigError(f"provider {pid}: 未声明任何模型")
    inline_tools = raw.get("supports_inline_tool_additions", True)
    if not isinstance(inline_tools, bool):
        raise ConfigError(f"provider {pid}: supports_inline_tool_additions 必须是布尔值")
    thinking_echo = raw.get("thinking_echo_required", False)
    if not isinstance(thinking_echo, bool):
        raise ConfigError(f"provider {pid}: thinking_echo_required 必须是布尔值")
    last_resort = raw.get("last_resort", False)
    if type(last_resort) is not bool:
        raise ConfigError(f"provider {pid}: last_resort 必须是布尔值；字符串不能授权付费兜底")
    billing = raw.get("billing", "plan")
    if not isinstance(billing, str) or billing not in {"plan", "payg", "free"}:
        raise ConfigError(f"provider {pid}: billing 必须是 plan、payg 或 free")
    timeout = raw.get("timeout_s", 600.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not isfinite(timeout) or timeout <= 0:
        raise ConfigError(f"provider {pid}: timeout_s 必须是有限正数")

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
            f"provider {pid}: windows 必须声明 name、有限正数 seconds 和 limit"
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
        # 镜像需要管理端点和凭据文件：auth_file 的位置还决定了 runtime auth/
        # 目录（同一父目录下的 auth/），所以只认文件，不认环境变量。
        if usage is None or not usage.auth_file:
            raise ConfigError(
                f"provider {pid}: cliproxy.discover 需要 usage.auth_file"
                "（管理密钥文件，用于读取 runtime auth/ 目录）"
            )
        if usage.format not in ("cpa_management", "cpa_antigravity"):
            raise ConfigError(
                f"provider {pid}: cliproxy.discover 只支持 usage.format="
                "cpa_management / cpa_antigravity"
            )
    protocols = _parse_protocols(pid, raw.get("protocols"))
    translate = raw.get("translate", False)
    if not isinstance(translate, bool):
        raise ConfigError(f"provider {pid}: translate 必须是布尔值")
    # CPA 的官方读数按**账本键**注入（一个 provider 一份），而账本键不含模型名。
    # 一个 provider 挂多个模型时，refresh 只能取 next(iter(models)) 去采一个模型，
    # 另一个模型的账号选择会**静默**复用错模型的余量（例如把 Gemini 的额度写到
    # Opus 上）。⇒ 在载入期就要求拆成同 group 的独立模型 provider。
    if usage is not None and usage.format in {"cpa_antigravity", "cpa_management"} and len(models) != 1:
        raise ConfigError(
            f"provider {pid}: usage.format={usage.format!r} 要求恰好 1 个 model，"
            f"实得 {sorted(models)} —— 额度按 provider ledger_key 记、不按模型分账；"
            "请拆成同 cliproxy.group 的独立模型 provider"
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
        # 订阅到期。池变体会被账号自己的到期时刻覆盖（见 pool.build_variants）——
        # 同一个模板展开出来的账号，到期日**不必**相同。
        expires_at=_parse_time(pid, "expires_at", raw.get("expires_at")),
        # 该渠道的额度块大小（见 policy.py）。None ⇒ 用 control 里的全局值。
        activation_quantum=_opt_unit(pid, "activation_quantum", raw.get("activation_quantum")),
        fragment_floor=_opt_unit(pid, "fragment_floor", raw.get("fragment_floor")),
        # 渠道自己的 proxy 优先；写了 "none"/"" 表示**显式直连**（覆盖全局代理）
        proxy=_resolve_proxy(raw.get("proxy"), default_proxy),
        # 只收字符串→字符串。写成数字/列表会在出站时才炸，不如载入时就拦住。
        headers=_parse_headers(pid, raw.get("headers")),
        supports_inline_tool_additions=inline_tools,
        thinking_echo_required=thinking_echo,
        usage=usage,
        cliproxy=cliproxy,
        protocols=protocols,
        translate=translate,
    )


def _parse_middleware(raw: object) -> tuple:
    """`middleware: [max_tokens_floor, {name: ..., floor: 2048}]` → 元组。

    ⛔ 只允许**内置名**：配置文件不是代码加载入口。名字拼错在载入期就拒绝，
    否则一个本该生效的钩子会静默不存在。
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("middleware 必须是列表")
    from .core.middleware import BUILTINS

    for item in raw:
        spec = {"name": item} if isinstance(item, str) else item
        if not isinstance(spec, dict) or not spec.get("name"):
            raise ConfigError(f"middleware 条目无法识别：{item!r}")
        name = spec["name"]
        if name not in BUILTINS:
            raise ConfigError(
                f"middleware 未知：{name!r}；可用：{sorted(BUILTINS)}"
            )
    return tuple(raw)


def _parse_protocols(pid: str, raw: object) -> dict[str, str]:
    """provider 声明的多协议原生入口：`{anthropic: <base_url>, ...}`。

    ⛔ 只接受已知协议名与 http(s) URL；拼错的协议名会让一条腿**静默**消失，
    所以载入期直接拒绝。
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"provider {pid}: protocols 必须是 mapping")
    known = {"anthropic", "openai", "responses"}
    out: dict[str, str] = {}
    for name, url in raw.items():
        if name not in known:
            raise ConfigError(
                f"provider {pid}: protocols 里的 {name!r} 不是已知协议；可用：{sorted(known)}"
            )
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ConfigError(f"provider {pid}: protocols.{name} 必须是 http(s) URL")
        out[str(name)] = url.rstrip("/")
    return out


_CLIPROXY_KEYS = {"group", "accounts", "discover"}
_CLIPROXY_DISCOVER_KEYS = {"provider", "model"}
# prefix 是 CPA 认证文件名的单段前缀：首字符必须是字母/数字，其余允许 `_` / `-`。
# ⛔ 它不能含路径分隔符或点段 —— 否则会拼出目录穿越或共享同一账户。
_CLIPROXY_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def _parse_discovery(pid: str, raw: object) -> DiscoverySpec | None:
    """`discover` 可写成字符串（provider 名）或 `{provider, model?}`。"""
    if raw is None:
        return None
    if isinstance(raw, str):
        provider, model = raw, None
    elif isinstance(raw, dict):
        unknown = sorted((k for k in raw if k not in _CLIPROXY_DISCOVER_KEYS), key=str)
        if unknown:
            raise ConfigError(
                f"provider {pid}: cliproxy.discover 未知键 {unknown}；"
                f"可用 {sorted(_CLIPROXY_DISCOVER_KEYS)}"
            )
        provider, model = raw.get("provider"), raw.get("model")
    else:
        raise ConfigError(f"provider {pid}: cliproxy.discover 必须是字符串或 mapping")
    if not isinstance(provider, str) or not provider.strip():
        raise ConfigError(f"provider {pid}: cliproxy.discover.provider 必须是非空字符串")
    if model is not None and (not isinstance(model, str) or not model):
        raise ConfigError(f"provider {pid}: cliproxy.discover.model 必须是非空字符串")
    return DiscoverySpec(provider=provider.strip(), model=model)


def _parse_accounts(
    pid: str, accounts_raw: object, *, allow_empty: bool
) -> dict[str, str]:
    if not isinstance(accounts_raw, dict):
        raise ConfigError(f"provider {pid}: cliproxy.accounts 必须是 mapping")
    if not accounts_raw and not allow_empty:
        raise ConfigError(f"provider {pid}: cliproxy.accounts 必须是非空 mapping")

    accounts: dict[str, str] = {}
    filenames: set[str] = set()
    for prefix, filename in accounts_raw.items():
        if not isinstance(prefix, str) or not _CLIPROXY_PREFIX_RE.fullmatch(prefix):
            raise ConfigError(
                f"provider {pid}: cliproxy.accounts 的 prefix {prefix!r} 不合法；"
                "必须匹配 [A-Za-z0-9][A-Za-z0-9_-]*"
            )
        if not isinstance(filename, str) or not filename:
            raise ConfigError(
                f"provider {pid}: cliproxy.accounts[{prefix!r}] 必须是非空字符串"
            )
        if filename in (".", "..") or "/" in filename or "\\" in filename:
            raise ConfigError(
                f"provider {pid}: cliproxy.accounts[{prefix!r}]={filename!r} 必须是"
                "basename（拒绝目录分隔符、'.' 与 '..'）"
            )
        if filename in filenames:
            raise ConfigError(
                f"provider {pid}: cliproxy.accounts 中多个 prefix 指向同一文件 "
                f"{filename!r} —— 会重复账户、伪造池容量"
            )
        filenames.add(filename)
        accounts[prefix] = filename
    return accounts


def _parse_cliproxy(pid: str, raw: object) -> CliproxySpec | None:
    """解析可选的 `provider.cliproxy:` 段。整段可缺 ⇒ None ⇒ 旧行为。

    `accounts` 是手工层的来源（usage 不再复制一份）；配了 `discover` 时可以留空，
    账号完全由 CPA 管理接口镜像。两者都没有 ⇒ 拒绝。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"provider {pid}: cliproxy 必须是 mapping")
    unknown = sorted((k for k in raw if k not in _CLIPROXY_KEYS), key=str)
    if unknown:
        raise ConfigError(
            f"provider {pid}: cliproxy 未知键 {unknown}；可用 {sorted(_CLIPROXY_KEYS)}"
        )

    group = raw.get("group")
    if not isinstance(group, str) or not group.strip():
        raise ConfigError(f"provider {pid}: cliproxy.group 必须是非空字符串")

    discover = _parse_discovery(pid, raw.get("discover"))
    accounts = _parse_accounts(pid, raw.get("accounts", {}), allow_empty=discover is not None)
    if not accounts and discover is None:
        raise ConfigError(f"provider {pid}: cliproxy.accounts 必须是非空 mapping")
    return CliproxySpec(group=group, accounts=accounts, discover=discover)


def _check_cliproxy_groups(providers: dict[str, ProviderSpec]) -> None:
    """同 group 的 provider 必须声明完全一致的 accounts 与 discover。"""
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
                f"provider {pid}: cliproxy.group {cp.group!r} 的 accounts 与 "
                f"provider {prev[0]} 不一致 —— 同组必须共享同一份账户映射"
            )
        elif prev[2] != cp.discover:
            raise ConfigError(
                f"provider {pid}: cliproxy.group {cp.group!r} 的 discover 与 "
                f"provider {prev[0]} 不一致 —— 同组必须共享同一份发现规则"
            )


def _manual_accounts_path(
    settings: dict, config_path: Path, providers: dict[str, ProviderSpec]
) -> str | None:
    """手工 overlay 路径：显式 `settings.cpa_accounts_file` 优先；否则只有配了
    `discover` 才启用默认路径（普通配置不凭空多出一个状态文件）。"""
    explicit = settings.get("cpa_accounts_file")
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit.strip():
            raise ConfigError("settings.cpa_accounts_file 必须是非空路径字符串")
        return str(Path(explicit).expanduser())
    if any(
        spec.cliproxy is not None and spec.cliproxy.discover is not None
        for spec in providers.values()
    ):
        return str(config_path.parent / "cpa-accounts.manual.json")
    return None


def _apply_manual_accounts(cfg: GatewayConfig, path: str | None) -> None:
    """把手工作业写入的 overlay 并入同组每个 provider。

    冲突一律载入期拒绝：同一 prefix 指向两个文件、或同一文件挂在两个 prefix 上，
    都会让「池容量」和「账号是谁」变得不可核对。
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
            f"手工账号文件 {path} 含未知 cliproxy.group {unknown}；"
            f"已有 {sorted(known_groups)}"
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
                    f"provider {pid}: 手工账号 {prefix!r} 同时指向 "
                    f"{merged[prefix]!r} 与 {filename!r}"
                )
            if filename in filenames and merged.get(prefix) != filename:
                raise ConfigError(
                    f"provider {pid}: 手工账号文件 {filename!r} 已挂在另一个 prefix 上"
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
    """解析渠道的 `usage:` 段（官方额度端点）。整段可缺 ⇒ None ⇒ 旧行为。

    ⛔ 未知键直接报错（与 `control:` 同一条纪律）：`window_map` 拼成 `windowmap`
    会被静默丢掉，然后「官方读数明明配了却没生效」—— 这类最难查。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"provider {pid}: usage 必须是 mapping")
    unknown = sorted(set(raw) - _USAGE_KEYS)
    if unknown:
        raise ConfigError(f"provider {pid}: usage 未知键 {unknown}；可用 {sorted(_USAGE_KEYS)}")

    wmap_raw = raw.get("window_map") or {}
    if not isinstance(wmap_raw, dict) or not wmap_raw:
        raise ConfigError(
            f"provider {pid}: usage.window_map 必填 —— 上游窗口名与本仓窗口名不同名，"
            "没有映射就没法把官方读数落到哪个窗口上"
        )
    auth = str(raw.get("auth") or "bearer")
    if auth not in ("bearer", "x-api-key", "webui-password"):
        raise ConfigError(
            f"provider {pid}: usage.auth={auth!r} 未知；"
            "只能是 bearer / x-api-key / webui-password"
        )
    fmt = str(raw.get("format") or "usage")
    if fmt not in ("usage", "cpa_management", "antigravity_limits", "cpa_antigravity"):
        raise ConfigError(f"provider {pid}: usage.format={fmt!r} 未知")
    auth_file = raw.get("auth_file")
    if fmt == "cpa_management" and not auth_file:
        raise ConfigError(f"provider {pid}: cpa_management 必须声明 usage.auth_file")
    if fmt == "cpa_antigravity":
        if cliproxy is None:
            raise ConfigError(
                f"provider {pid}: usage.format='cpa_antigravity' 必须同时声明 provider.cliproxy"
            )
        if not (raw.get("auth_env") or auth_file):
            raise ConfigError(
                f"provider {pid}: cpa_antigravity 必须声明 usage.auth_env 或 "
                "usage.auth_file —— 管理凭据只声明引用，不能用推理 API key 冒充管理 key"
            )
    if auth == "webui-password" and not (raw.get("auth_env") or auth_file):
        raise ConfigError(
            f"provider {pid}: usage.auth=webui-password 必须声明 usage.auth_env"
            "（或 usage.auth_file）—— 额度端点的凭据与推理端点的不是同一把"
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
    """带 provider 上下文的 `parse_moment`（解析器本体在 types.py，只有一份）。"""
    try:
        return parse_moment(raw)
    except ValueError as exc:
        raise ConfigError(
            f"provider {pid}: {key} 不是 ISO 8601 时刻（如 2026-11-01T00:00:00Z）：{raw!r}"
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
    """解析 `control:` 段。整段可以没有 ⇒ 全默认值。

    ⛔ 未知键直接报错，不静默忽略：`drain_headroom` 写成 `drainheadroom`
    会被静默丢掉，然后行为与配置**看起来**不一致 —— 这种「配置说了但没生效」
    是最难查的一类，宁可在载入时就炸。
    """
    base = ControlConfig()
    if raw is None:
        return base
    if not isinstance(raw, dict):
        raise ConfigError("control: 必须是 mapping")
    unknown = sorted(set(raw) - _CONTROL_KEYS)
    if unknown:
        raise ConfigError(f"control: 未知键 {unknown}；可用 {sorted(_CONTROL_KEYS)}")

    payg_raw = raw.get("payg") or {}
    if not isinstance(payg_raw, dict):
        raise ConfigError("control.payg: 必须是 mapping")
    unknown = sorted(set(payg_raw) - _PAYG_KEYS)
    if unknown:
        raise ConfigError(f"control.payg: 未知键 {unknown}；可用 {sorted(_PAYG_KEYS)}")

    try:
        payg = PaygLimits(
            daily_soft_limit_usd=_opt_float(payg_raw.get("daily_soft_limit_usd")),
            daily_hard_limit_usd=_opt_float(payg_raw.get("daily_hard_limit_usd")),
            mode=str(payg_raw.get("mode") or base.payg.mode),
        )
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError("control.payg: 消费上限必须是有限非负数或 null") from exc

    def finite_num(key: str, value: object) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ConfigError(f"control.{key}: 必须是有限数值") from exc
        if not isfinite(number):
            raise ConfigError(f"control.{key}: 必须是有限数值")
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
            "control: recovery_min_dwell_s 必须是非负有限秒数，不接受布尔值"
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
        raise ConfigError("control.tick_s: 必须是有限正数秒，不能关闭巡检等待")
    if control.recover_headroom < control.drain_headroom:
        raise ConfigError(
            f"control: recover_headroom={control.recover_headroom} < "
            f"drain_headroom={control.drain_headroom} ⇒ DRAINING 会变成死状态"
            "（进去了就再也回不来），必须 recover >= drain"
        )
    if control.payg.mode not in ("availability_first", "cost_first"):
        raise ConfigError(
            f"control.payg.mode={control.payg.mode!r} 未知；"
            "只能是 availability_first（只告警，不拒绝）或 cost_first（超硬上限即拒绝）"
        )
    _check_quantum("control", "activation_quantum", control.activation_quantum)
    _check_floor("control", "fragment_floor", control.fragment_floor)
    if (
        not isfinite(control.recovery_min_dwell_s)
        or control.recovery_min_dwell_s < 0.0
    ):
        raise ConfigError(
            f"control: recovery_min_dwell_s={control.recovery_min_dwell_s} 越界；"
            "必须是非负有限秒数（0 = 降级后立即考察回切）"
        )
    if (
        not isfinite(control.recovery_check_interval_s)
        or control.recovery_check_interval_s < 0.0
    ):
        raise ConfigError(
            f"control: recovery_check_interval_s={control.recovery_check_interval_s} 越界；"
            "必须是非负有限秒数（0 = 每次可检查时都考察回切）"
        )
    return control


def _check_quantum(where: str, key: str, value: float) -> None:
    """量子是**归一到「最大窗口满额 = 1.0」**的，所以 1.0 就是上限。

    ⚠️ 写成 > 1.0 不是「更严格」，而是**静默废掉整个池**：一个块比最大窗口还大
    ⇒ 谁都凑不出完整块 ⇒ 每次请求都掉进应急档（或直接去 PAYG），
    而配置看起来一切正常。载入时就炸，比事后查「为什么都在用兜底」便宜得多。
    """
    if not (0.0 <= value <= 1.0):
        raise ConfigError(
            f"{where}: {key}={value} 越界；量子归一到「最大窗口满额 = 1.0」，"
            "必须落在 [0, 1]（0 = 关闭量化调度）"
        )


def _check_floor(where: str, key: str, value: float) -> None:
    if not (0.0 < value <= 1.0):
        raise ConfigError(
            f"{where}: {key}={value} 越界；应急门槛是**块的比例**，"
            "必须落在 (0, 1]（1.0 = 碎片也必须够一整管才用）"
        )


def _opt_float(raw: object) -> float | None:
    return None if raw is None else float(raw)


def _opt_unit(pid: str, key: str, raw: object) -> float | None:
    """渠道级的量子/门槛。两处校验与 control 段**共用同一对谓词** ——
    在 provider 里能写坏的值，在 control 里同样能写坏，分两处判早晚会漏一处。"""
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
        raise ConfigError(f"provider {pid}: headers 必须是 mapping")
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(v, (str, int, float)) or isinstance(v, bool):
            raise ConfigError(f"provider {pid}: header {k!r} 的值必须是标量，实得 {type(v).__name__}")
        out[str(k)] = str(v)
    return out


def _resolve_proxy(raw: object, default: str | None) -> str | None:
    """三态：没写 ⇒ 用全局；写了字符串 ⇒ 用它；写了 false/""/"none" ⇒ 强制直连。

    中间那档不能省：全局配了代理时，本地假上游和国内渠道必须能明确说「我不要代理」，
    否则调本地 mock 会被推去撞代理。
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
    """展开 `pool:` 段：把列出的模板渠道换成「每账号一份」的变体。

    展开是**替换**而不是**追加** —— 模板渠道本身会从 cfg.providers 里删掉。
    留着它，同一个账号就会同时以「池变体」和「模板」两条候选出现：路由会把
    一份额度当成两个渠道去打分，账本也分裂成两处。

    空池必须抛错。⛔ 不静默退回模板渠道 —— 那等于拿一个池子不知道的账号去
    答这次请求，额度与粘滞全记在错误的实体上。

    :param cfg (GatewayConfig): 已被 providers / aliases 填好的配置，**原地**修改
    :param raw (object): 配置文件里的 `pool:` 段

    :return None: 无返回值

    :raises ConfigError: 段结构不合法、模板名不存在、或池子里没有可用账号
    """

    if raw is None:
        return
    if not isinstance(raw, dict):
        raise ConfigError("pool: 必须是 mapping")
    accounts_file = raw.get("accounts_file")
    if not accounts_file:
        raise ConfigError("pool: 缺 accounts_file")
    templates = raw.get("providers") or []
    if not isinstance(templates, list) or not templates:
        raise ConfigError("pool: providers 必须是非空列表（列出要按账号展开的模板渠道）")
    for pid in templates:
        if pid not in cfg.providers:
            raise ConfigError(f"pool: 未知模板 provider {pid!r}")

    everything = load_accounts(accounts_file)
    active = [a for a in everything if a.status == ACTIVE]
    cfg.pool_file = str(accounts_file)
    cfg.pool_accounts = tuple(active)
    # 非 active 的条数必须留痕：否则「池子空了」和「文件本来就没几条」读数同形。
    cfg.pool_skipped = len(everything) - len(active)
    if not active:
        raise ConfigError(
            f"pool: {accounts_file} 里共 {len(everything)} 条账号，"
            f"但没有一条 status={ACTIVE} ⇒ 池子为空，拒绝启动"
            "（⛔ 不静默退回模板渠道；要回退就删掉 pool: 段）"
        )

    template_ids = set(templates)
    for pid in templates:
        for vid, spec in build_variants(cfg.providers[pid], active).items():
            cfg.providers[vid] = spec
        del cfg.providers[pid]

    # 别名里的模板 id 必须跟着换，否则 candidates() 会 KeyError（模板已不在表里）。
    # 展开后按账号**逐个**排开：模板之间原有的先后次序不变，路由的打分与粘滞
    # 因此看不出「池子」这一层。
    for alias, spec in cfg.aliases.items():
        rewritten: list[tuple[str, str]] = []
        for pid, model in spec.targets:
            if pid in template_ids:
                rewritten.extend((f"{pid}__{account.slug}", model) for account in active)
            else:
                rewritten.append((pid, model))
        cfg.aliases[alias] = AliasSpec(name=alias, targets=tuple(rewritten))

    # 组里的模板 id 同理：不展开 ⇒ candidates() 会 KeyError（模板已删）。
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
