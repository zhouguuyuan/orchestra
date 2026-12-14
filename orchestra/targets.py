"""Unified execution target with agent/gateway/model/account identity attributes.

agent is the actual executor (Claude Code/agy), not a Super/Sub Role; gateway is
the actual integration (WorkBuddy/CPA/SeatMux), never inferred from names. account
records selection policy/stable reference, not credentials. HTTP provider binding is backend detail;
native targets have no fabricated HTTP provider; SeatMux ACP/MCP bridges complete-pool Messages.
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
    """Invalid configured execution target; callers should expose ConfigError."""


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
        """Configured account-selection policy, not an actually selected account."""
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
        """Expose public identity/derived connectivity only, never URLs/authentication headers/credentials."""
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
    """Derive a single-target HTTP alias per catalog target so FORCE cannot select another pool member."""
    return f"agentos-target-{target_id}"


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not _TEXT_RE.fullmatch(value):
        raise TargetError(f"execution_targets.{field} must be a nonempty safe identifier")
    return value


def _parse_account(raw: object, target_id: str) -> tuple[str, str | None]:
    if not isinstance(raw, dict) or set(raw) != _ACCOUNT_FIELDS:
        raise TargetError(
            f"execution_targets.{target_id}.account must contain exactly mode and ref"
        )
    mode = raw.get("mode")
    if mode not in _ACCOUNT_MODES:
        raise TargetError(
            f"execution_targets.{target_id}.account.mode must be configured or auto"
        )
    ref = raw.get("ref")
    if ref is not None and (not isinstance(ref, str) or not _TEXT_RE.fullmatch(ref)):
        raise TargetError(
            f"execution_targets.{target_id}.account.ref must be a nonempty safe identifier or null"
        )
    if mode == "configured" and ref is None:
        raise TargetError(
            f"execution_targets.{target_id}.account.ref must be nonempty in configured mode"
        )
    return str(mode), ref


def parse_execution_targets(raw: object, providers: dict, external_sub) -> dict[str, ExecutionTarget]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise TargetError("execution_targets must be a nonempty mapping")
    out: dict[str, ExecutionTarget] = {}
    for target_id, spec in raw.items():
        if not isinstance(target_id, str) or not _ID_RE.fullmatch(target_id):
            raise TargetError(f"execution_targets ID {target_id!r} is invalid")
        if not isinstance(spec, dict) or set(spec) != _TARGET_FIELDS:
            raise TargetError(
                f"execution_targets.{target_id} must contain exactly agent/gateway/model/account/provider"
            )
        agent = spec.get("agent")
        if agent not in _AGENTS:
            raise TargetError(f"execution_targets.{target_id}.agent must be claude_code, codex, gemini_cli or agy")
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
                    f"execution_targets.{target_id}: {gateway} must use {expected_agent}、"
                    f"provider=null with configured/{expected_ref} native login reference"
                )
            if gateway == "claude-official" and not (
                model.startswith("claude-") or model in {"opus", "sonnet", "haiku", "fable", "opusplan"}
            ):
                raise TargetError(f"execution_targets.{target_id}: official channels require a Claude model or native alias")
            capabilities = ("native_session", "native_task") if agent in {"claude_code", "gemini_cli"} else ("native_session",)
            alias = None
        elif agent == "agy":
            if gateway != "seatmux" or (account_mode, account_ref) != ("auto", "antigravity"):
                raise TargetError(
                    f"execution_targets.{target_id}: agy requires seatmux and the antigravity automatic account pool"
                )
            if provider is not None:
                raise TargetError(
                    f"execution_targets.{target_id}: agy targets cannot bind an HTTP provider"
                )
            if external_sub is None:
                raise TargetError(
                    f"execution_targets.{target_id}: configure external_sub before using agy"
                )
            from .external_sub import MODEL as HYDROGEN_MODEL

            if model != HYDROGEN_MODEL:
                raise TargetError(
                    f"execution_targets.{target_id}.model must be {HYDROGEN_MODEL}"
                )
            alias = None
        elif agent == "gemini_cli":
            raise TargetError(f"execution_targets.{target_id}: Gemini CLI currently supports gemini-native connections only")
        else:
            if not isinstance(provider, str) or provider not in providers:
                raise TargetError(
                    f"execution_targets.{target_id}.provider must name a declared HTTP provider"
                )
            if gateway == "seatmux" or account_ref != provider:
                raise TargetError(
                    f"execution_targets.{target_id}: HTTP targets must use their provider’s account policy, never seatmux"
                )
            spec_provider = providers[provider]
            from .core.candidates import outbound_for
            from .providers import PROTOCOL_ANTHROPIC, PROTOCOL_RESPONSES

            protocol = PROTOCOL_RESPONSES if agent == "codex" else PROTOCOL_ANTHROPIC
            if outbound_for(spec_provider, protocol) is None:
                raise TargetError(
                    f"execution_targets.{target_id}: provider does not support {protocol} native protocol"
                    + ("(Anthropic Messages)" if protocol == PROTOCOL_ANTHROPIC else "(Responses)")
                )
            if agent == "codex":
                capabilities = ("responses", "native_session")
            if model not in spec_provider.models:
                raise TargetError(
                    f"execution_targets.{target_id}: provider {provider} model not declared {model}"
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
        raise TargetError("model_pools must be a nonempty mapping; native-session-only catalogs may omit members")
    out: dict[str, tuple[str, ...]] = {}
    for name, ids in raw.items():
        if not isinstance(name, str) or not _ID_RE.fullmatch(name):
            raise TargetError(f"model_pools pool name {name!r} is invalid")
        if name in aliases:
            raise TargetError(
                f"model_pools.{name} conflicts with model_aliases.{name} ; unified pools keep one definition only"
            )
        if not isinstance(ids, list) or not ids:
            raise TargetError(f"model_pools.{name} must be a nonempty ordered list")
        if any(not isinstance(item, str) or item not in targets for item in ids):
            raise TargetError(f"model_pools.{name} may reference execution_targets IDs only")
        if name == "agentos-subordinate" and any("native_task" not in targets[item].capabilities
                                                  and "messages" not in targets[item].capabilities for item in ids):
            raise TargetError("Sub pools cannot include targets lacking native_task executors; Codex Sub remains unaccepted")
        if len(set(ids)) != len(ids):
            raise TargetError(f"model_pools.{name} must not contain duplicate targets")
        out[name] = tuple(ids)
    return out


def derive_aliases(
    targets: dict[str, ExecutionTarget], pools: dict[str, tuple[str, ...]]
) -> dict[str, tuple[tuple[str, str], ...]]:
    """Derive HTTP Messages capability projections from the unified catalog, excluding CLI-only targets."""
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
