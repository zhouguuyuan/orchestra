"""Orchestra 托管执行入口的限制策略；不授予工具权限，不约束宿主旁路。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import yaml

CHANNELS = frozenset({"gateway", "seatmux", "claude-official", "codex-official", "claude-native", "codex-native", "codex-gateway", "gemini-native"})
METHODS = frozenset({"headless_cli", "seatmux_acp", "native_agent", "native_teammate", "interactive_cli"})


@dataclass(frozen=True)
class ExecutionPolicy:
    allowed_channels: frozenset[str] = CHANNELS
    allowed_methods: frozenset[str] = METHODS
    max_task_seconds: float = 3600
    prefer_same_harness: bool = True

    def check(self, channel: str, method: str, timeout: float | None = None) -> None:
        if channel not in self.allowed_channels:
            raise ValueError(f"执行策略不允许渠道 {channel}；未启动任务或替换渠道")
        if method not in self.allowed_methods:
            raise ValueError(f"执行策略不允许方式 {method}；未启动任务或扩大权限")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                   or not math.isfinite(timeout) or not 1 <= timeout <= self.max_task_seconds):
            raise ValueError(f"执行策略要求任务超时为 1–{self.max_task_seconds:g} 秒")

    def public(self) -> dict:
        return {"allowed_channels": sorted(self.allowed_channels), "allowed_methods": sorted(self.allowed_methods),
                "max_task_seconds": self.max_task_seconds, "prefer_same_harness": self.prefer_same_harness,
                "scope": "orchestra_managed_entries", "timeout_scope": "sub_tasks", "grants_tools": False,
                "host_bypass_enforced": False, "replay_after_start": False}


def load_policy(path: str | Path | None = None) -> ExecutionPolicy:
    if path is None:
        return ExecutionPolicy()
    try:
        raw = yaml.safe_load(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError("无法读取执行策略；请选择有效的 YAML 文件") from exc
    fields = {"allowed_channels", "allowed_methods", "max_task_seconds", "prefer_same_harness"}
    if not isinstance(raw, dict) or set(raw) - fields:
        raise ValueError("执行策略只接受 allowed_channels/allowed_methods/max_task_seconds/prefer_same_harness")
    values = {}
    for key, supported in (("allowed_channels", CHANNELS), ("allowed_methods", METHODS)):
        if key in raw:
            items = raw[key]
            if (not isinstance(items, list) or not items or any(not isinstance(item, str) for item in items)
                    or set(items) - supported or len(set(items)) != len(items)):
                raise ValueError(f"{key} 须为已支持值的非空、不重复列表；不接受通配符")
            values[key] = frozenset(items)
    if "max_task_seconds" in raw:
        limit = raw["max_task_seconds"]
        if (isinstance(limit, bool) or not isinstance(limit, (int, float))
                or not math.isfinite(limit) or not 1 <= limit <= 3600):
            raise ValueError("max_task_seconds 须为 1–3600 秒")
        values["max_task_seconds"] = limit
    if "prefer_same_harness" in raw:
        if type(raw["prefer_same_harness"]) is not bool:
            raise ValueError("prefer_same_harness 须为布尔值")
        values["prefer_same_harness"] = raw["prefer_same_harness"]
    return ExecutionPolicy(**values)
