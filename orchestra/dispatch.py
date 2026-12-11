"""Sub 派工声明；宿主原生工具由宿主执行，CLI 不冒充已调用 Agent/teammate。"""
from __future__ import annotations


def dispatch_plan(target, *, harness: str | None = None, host_channel: str | None = None) -> dict:
    same_official = (target.native_session_only and harness == "claude-code"
                     and host_channel == "claude-official")
    if target.agent == "agy" and target.gateway == "seatmux":
        methods, recommended, owner = ["seatmux_acp"], "seatmux_acp", "gateway"
    elif target.agent == "claude_code":
        methods = ["headless_cli"]
        if same_official:
            methods = ["native_agent", "native_teammate", *methods]
        recommended, owner = methods[0], "host" if same_official else "gateway"
    else:
        methods, recommended, owner = [], None, None
    return {"target_id": target.id, "harness": target.agent, "channel": target.channel,
            "requested_model": target.model, "methods": methods, "recommended": recommended,
            "execution_owner": owner, "executed": False,
            "permissions": "native_authority", "replay": "never_after_start",
            "note": "原生 Agent/teammate 须由宿主调用；本网关只执行声明的 CLI/ACP 入口"}


def ordered_targets(cfg, *, harness: str | None = None, host_channel: str | None = None) -> list[str]:
    order = list(cfg.model_pools.get("agentos-subordinate", ()))
    if harness == "claude-code" and host_channel == "claude-official":
        # 只调整本次显式宿主上下文的启动前偏好；不改配置，不把未登记目标加入池。
        order.sort(key=lambda target_id: not cfg.execution_targets[target_id].native_session_only)
    return order
