"""统一执行目标：一个对象只有 agent / gateway / model / account 四个身份属性。

agent 是实际执行器（Claude Code 或 agy），不是 Super/Sub 角色名；gateway 是
真实接入方（WorkBuddy、CPA、SeatMux），不从模型名或 provider 名猜测；account
只描述账号选择策略与稳定引用，不复制凭据。HTTP provider 绑定只是后端连接细节，
原生目标不绑定虚构 HTTP provider；完整池的 Messages 由 SeatMux ACP/MCP 桥接。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_TEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z")
_AGENTS = frozenset({"claude_code", "codex", "agy", "gemini_cli"})
NATIVE_CHANNELS = {
    "claude-official": ("claude_code", "claude-code"),
    "codex-official": ("codex", "codex"),
    "claude-native": ("claude_code", "claude-code"),
    "codex-native": ("codex", "codex"),
    "gemini-native": ("gemini_cli", "gemini-cli"),
}
_ACCOUNT_MODES = frozenset({"configured", "auto"})
_TARGET_FIELDS = frozenset({"agent", "gateway", "model", "account", "provider"})
_ACCOUNT_FIELDS = frozenset({"mode", "ref"})
_CAPABILITIES = {
    "claude_code": ("messages",),
    "agy": ("native_task",),
    "codex": ("native_session",),
    "gemini_cli": ("native_session", "native_task"),
}


class TargetError(ValueError):
    """配置中的执行目标不合法；调用方应作为 ConfigError 报出。"""


@dataclass(frozen=True)
class ExecutionTarget:
    id: str
    agent: str
    gateway: str
    model: str
    account_mode: str
    account_ref: str | None
    provider: str | None
    capabilities: tuple[str, ...]
    alias: str | None

    @property
    def account(self) -> dict[str, str | None]:
        """配置选择策略，不代表某次实际选中的账号。"""
        return {"mode": self.account_mode, "ref": self.account_ref}

    @property
    def native_session_only(self) -> bool:
        return self.gateway in NATIVE_CHANNELS and self.agent == NATIVE_CHANNELS[self.gateway][0]

    @property
    def channel(self) -> str:
        if self.agent == "codex" and self.provider is not None:
            return "codex-gateway"
        return self.gateway if self.native_session_only else ("gateway" if self.provider else "seatmux")

    def to_dict(self) -> dict[str, Any]:
        """只返回公开身份与派生连接信息，不含 URL、认证头或凭据。"""
        return {
            "id": self.id,
            "agent": self.agent,
            "gateway": self.gateway,
            "model": self.model,
            "account": self.account,
            "provider": self.provider,
            "capabilities": list(self.capabilities),
            "alias": self.alias,
            "channel": self.channel,
        }


def target_alias(target_id: str) -> str:
    """每个 HTTP 目标一个从同一目录派生的单目标 alias，避免 FORCE 选错池成员。"""
    return f"agentos-target-{target_id}"


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not _TEXT_RE.fullmatch(value):
        raise TargetError(f"execution_targets.{field} 必须是非空安全标识")
    return value


def _parse_account(raw: object, target_id: str) -> tuple[str, str | None]:
    if not isinstance(raw, dict) or set(raw) != _ACCOUNT_FIELDS:
        raise TargetError(
            f"execution_targets.{target_id}.account 须恰好包含 mode 与 ref"
        )
    mode = raw.get("mode")
    if mode not in _ACCOUNT_MODES:
        raise TargetError(
            f"execution_targets.{target_id}.account.mode 必须是 configured 或 auto"
        )
    ref = raw.get("ref")
    if ref is not None and (not isinstance(ref, str) or not _TEXT_RE.fullmatch(ref)):
        raise TargetError(
            f"execution_targets.{target_id}.account.ref 必须是非空安全标识或 null"
        )
    if mode == "configured" and ref is None:
        raise TargetError(
            f"execution_targets.{target_id}.account.ref 在 configured 模式下不能为空"
        )
    return str(mode), ref


def parse_execution_targets(raw: object, providers: dict, external_sub) -> dict[str, ExecutionTarget]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise TargetError("execution_targets 必须是非空 mapping")
    out: dict[str, ExecutionTarget] = {}
    for target_id, spec in raw.items():
        if not isinstance(target_id, str) or not _ID_RE.fullmatch(target_id):
            raise TargetError(f"execution_targets 的 id {target_id!r} 不合法")
        if not isinstance(spec, dict) or set(spec) != _TARGET_FIELDS:
            raise TargetError(
                f"execution_targets.{target_id} 须恰好包含 agent/gateway/model/account/provider"
            )
        agent = spec.get("agent")
        if agent not in _AGENTS:
            raise TargetError(f"execution_targets.{target_id}.agent 必须是 claude_code、codex、gemini_cli 或 agy")
        gateway = _text(spec.get("gateway"), f"{target_id}.gateway")
        model = _text(spec.get("model"), f"{target_id}.model")
        account_mode, account_ref = _parse_account(spec.get("account"), target_id)
        provider = spec.get("provider")
        capabilities = _CAPABILITIES[agent]
        if gateway in NATIVE_CHANNELS:
            expected_agent, expected_ref = NATIVE_CHANNELS[gateway]
            if (agent != expected_agent or provider is not None
                    or (account_mode, account_ref) != ("configured", expected_ref)):
                raise TargetError(
                    f"execution_targets.{target_id}: {gateway} 须使用 {expected_agent}、"
                    f"provider=null 和 configured/{expected_ref} 原生登录引用"
                )
            if gateway == "claude-official" and not (
                model.startswith("claude-") or model in {"opus", "sonnet", "haiku", "fable", "opusplan"}
            ):
                raise TargetError(f"execution_targets.{target_id}: 官方渠道须使用 Claude 模型或原生别名")
            capabilities = ("native_session", "native_task") if agent in {"claude_code", "gemini_cli"} else ("native_session",)
            alias = None
        elif agent == "agy":
            if gateway != "seatmux" or (account_mode, account_ref) != ("auto", "antigravity"):
                raise TargetError(
                    f"execution_targets.{target_id}: agy 须使用 seatmux 与 antigravity 自动账号池"
                )
            if provider is not None:
                raise TargetError(
                    f"execution_targets.{target_id}: agy 目标不能绑定 HTTP provider"
                )
            if external_sub is None:
                raise TargetError(
                    f"execution_targets.{target_id}: 使用 agy 前必须配置 external_sub"
                )
            from .external_sub import MODEL as HYDROGEN_MODEL

            if model != HYDROGEN_MODEL:
                raise TargetError(
                    f"execution_targets.{target_id}.model 必须是 {HYDROGEN_MODEL}"
                )
            alias = None
        elif agent == "gemini_cli":
            raise TargetError(f"execution_targets.{target_id}: Gemini CLI 当前仅支持 gemini-native 原生连接")
        else:
            if not isinstance(provider, str) or provider not in providers:
                raise TargetError(
                    f"execution_targets.{target_id}.provider 必须是已声明的 HTTP provider"
                )
            if gateway == "seatmux" or account_ref != provider:
                raise TargetError(
                    f"execution_targets.{target_id}: HTTP 目标须绑定其 provider 账号策略，不能使用 seatmux"
                )
            spec_provider = providers[provider]
            from .core.candidates import outbound_for
            from .providers import PROTOCOL_ANTHROPIC, PROTOCOL_RESPONSES

            protocol = PROTOCOL_RESPONSES if agent == "codex" else PROTOCOL_ANTHROPIC
            if outbound_for(spec_provider, protocol) is None:
                raise TargetError(
                    f"execution_targets.{target_id}: provider 不支持 {protocol} 原生协议"
                    + ("（Anthropic Messages）" if protocol == PROTOCOL_ANTHROPIC else "（Responses）")
                )
            if agent == "codex":
                capabilities = ("responses", "native_session")
            if model not in spec_provider.models:
                raise TargetError(
                    f"execution_targets.{target_id}: provider {provider} 未声明模型 {model}"
                )
            alias = target_alias(target_id)
        out[target_id] = ExecutionTarget(
            id=target_id,
            agent=agent,
            gateway=gateway,
            model=model,
            account_mode=account_mode,
            account_ref=account_ref,
            provider=provider,
            capabilities=capabilities,
            alias=alias,
        )
    return out


def parse_model_pools(
    raw: object, targets: dict[str, ExecutionTarget], aliases: dict
) -> dict[str, tuple[str, ...]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or (not raw and not all(t.native_session_only for t in targets.values())):
        raise TargetError("model_pools 必须是非空 mapping；仅原生会话目录可为空")
    out: dict[str, tuple[str, ...]] = {}
    for name, ids in raw.items():
        if not isinstance(name, str) or not _ID_RE.fullmatch(name):
            raise TargetError(f"model_pools 的池名 {name!r} 不合法")
        if name in aliases:
            raise TargetError(
                f"model_pools.{name} 与 model_aliases.{name} 重复；统一池只保留一份"
            )
        if not isinstance(ids, list) or not ids:
            raise TargetError(f"model_pools.{name} 必须是非空有序列表")
        if any(not isinstance(item, str) or item not in targets for item in ids):
            raise TargetError(f"model_pools.{name} 只能引用 execution_targets 中的 id")
        if name == "agentos-subordinate" and any("native_task" not in targets[item].capabilities
                                                  and "messages" not in targets[item].capabilities for item in ids):
            raise TargetError("Sub 池不能包含尚无 native_task 执行器的目标；Codex Sub 尚未验收")
        if len(set(ids)) != len(ids):
            raise TargetError(f"model_pools.{name} 不能包含重复目标")
        out[name] = tuple(ids)
    return out


def derive_aliases(
    targets: dict[str, ExecutionTarget], pools: dict[str, tuple[str, ...]]
) -> dict[str, tuple[tuple[str, str], ...]]:
    """由统一目录派生 HTTP Messages 能力投影；CLI-only 目标不进入投影。"""
    out: dict[str, tuple[tuple[str, str], ...]] = {}
    for pool_name, ids in pools.items():
        projection = tuple(
            (targets[item].provider, targets[item].model)
            for item in ids
            if targets[item].provider is not None
        )
        if projection:
            out[pool_name] = projection
    for target in targets.values():
        if target.provider is not None and target.alias is not None:
            out[target.alias] = ((target.provider, target.model),)
    return out
