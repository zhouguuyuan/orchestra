"""运行中执行目录的公开投影；发现不启动客户端、不查询认证或额度。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from .backend_plugins import seatmux_enabled
from .native_task import CHANNELS as NATIVE_TASK_CHANNELS
from .super_session import CHANNELS

SCHEMA = "orchestra.execution-targets.v1"
POOL = "agentos-subordinate"


def _installed(executable: str | None) -> bool:
    return bool(executable and Path(executable).is_file() and os.access(executable, os.X_OK))


def execution_catalog(cfg=None, *, source: str = "configuration") -> dict:
    """只读取 canonical 配置与本机可执行文件；available 不是运行健康证明。"""
    clients = {name: _installed(shutil.which(name)) for name in ("claude", "codex", "gemini")}
    pools = cfg.model_pools if cfg is not None else {}
    targets = []
    for target in (cfg.execution_targets.values() if cfg is not None else ()):
        supported = target.agent in {"claude_code", "agy", "gemini_cli"}
        method = "seatmux_acp" if target.agent == "agy" else "headless_cli" if supported else None
        code = reason = None
        if not supported:
            code, reason = "executor_unavailable", "Codex Sub 结果解析仍阻塞；仅开放 Super 会话"
        elif target.agent == "agy":
            if not seatmux_enabled(cfg):
                code, reason = "backend_plugin_disabled", "SeatMux 后端已停用；不会启动任务"
            elif cfg.external_sub is None:
                code, reason = "backend_unconfigured", "尚未配置独立 SeatMux 后端"
            elif not _installed(cfg.external_sub.executable):
                code, reason = "cli_unavailable", "未发现配置的 SeatMux 可执行文件"
        elif not clients["gemini" if target.agent == "gemini_cli" else "claude"]:
            code, reason = "cli_unavailable", "未在服务进程 PATH 中发现对应的原生 CLI 可执行文件"
        targets.append({
            "id": target.id, "agent": target.agent, "model": target.model,
            "channel": target.channel, "capabilities": list(target.capabilities),
            "task_supported": supported, "available": supported and code is None,
            "reason_code": code, "reason": reason, "execution_method": method,
            "super_supported": target.agent in {"claude_code", "codex", "gemini_cli"},
            "pool_memberships": [name for name, members in pools.items() if target.id in members],
            "authentication_verified": False, "generation_verified": False,
            "served_model": None, "selected_account": None,
        })
    members = list(pools.get(POOL, ()))
    available = {target["id"] for target in targets if target["available"]}
    default_pool = ({"id": POOL, "selection": None, "targets": members,
                     "available": any(member in available for member in members)} if members else None)
    channels = []
    for name, description in CHANNELS.items():
        cli = "gemini" if name == "gemini-native" else "codex" if name.startswith("codex-") else "claude"
        channels.append({"id": name, **description, "cli_available": clients[cli],
                         "native_task_supported": name in NATIVE_TASK_CHANNELS,
                         "authentication_verified": False, "generation_verified": False})
    return {"schema": SCHEMA, "source": source if cfg is not None else "unconfigured",
            "executed": False, "targets": targets, "default_pool": default_pool,
            "channels": channels, "availability_scope": "local_prerequisites_only"}
