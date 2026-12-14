"""Dispatch modes/policy declarations; native host tools remain host-owned, never fabricated execution."""
from __future__ import annotations

from .execution_policy import ExecutionPolicy


def _same_connection(target, harness, host_channel):
    expected = {"claude_code": "claude-code", "codex": "codex", "gemini_cli": "gemini"}.get(target.agent)
    return target.native_session_only and harness == expected and host_channel == target.channel


def dispatch_plan(target, *, harness: str | None = None, host_channel: str | None = None,
                  policy: ExecutionPolicy | None = None) -> dict:
    policy = policy or ExecutionPolicy()
    same = _same_connection(target, harness, host_channel)
    if target.agent == "agy" and target.gateway == "seatmux":
        methods = ["seatmux_acp"]
    elif target.agent == "gemini_cli":
        methods = ["headless_cli"]
    elif target.agent == "claude_code":
        methods = ["headless_cli"]
        if same and policy.prefer_same_harness:
            methods = ["native_agent", "native_teammate", *methods]
    else:
        # Codex Sub terminal parsing is not delivered; session capability is not advertised as dispatch support.
        methods = []
    denied = []
    available = []
    for method in methods:
        try:
            policy.check(target.channel, method)
            available.append(method)
        except ValueError as exc:
            denied.append({"method": method, "reason": str(exc)})
    recommended = available[0] if available else None
    return {"target_id": target.id, "harness": target.agent, "channel": target.channel,
            "requested_model": target.model, "methods": available, "recommended": recommended,
            "execution_owner": ("host" if recommended in {"native_agent", "native_teammate"}
                                else "gateway" if recommended else None),
            "executed": False, "permissions": "native_authority", "replay": "never_after_start",
            "same_connection_declared": same, "denied_by_policy": denied,
            "host_capability_verified": False,
            "note": "Native Agents/teammates require host provision/invocation; Orchestra executes only connected CLI/ACP paths"}


def ordered_targets(cfg, *, harness: str | None = None, host_channel: str | None = None,
                    policy: ExecutionPolicy | None = None) -> list[str]:
    order = list(cfg.model_pools.get("agentos-subordinate", ()))
    if policy is None or policy.prefer_same_harness:
        order.sort(key=lambda target_id: not _same_connection(cfg.execution_targets[target_id], harness, host_channel))
    return order
