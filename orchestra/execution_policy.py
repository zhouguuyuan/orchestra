"""Orchestra managed-execution limits grant no tool permissions and cannot constrain host bypass paths."""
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
    max_concurrent_tasks: int | None = None
    min_available_memory_mb: int | None = None
    max_load_per_cpu: float | None = None

    def __post_init__(self):
        for name, upper in (("max_concurrent_tasks", 64), ("min_available_memory_mb", 1048576)):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or not 1 <= value <= upper):
                raise ValueError(f"{name} must be an integer from 1 to {upper}; omission disables the limit")
        value = self.max_load_per_cpu
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                  or not math.isfinite(value) or not 0 < value <= 100):
            raise ValueError("max_load_per_cpu must be greater than 0 and at most 100; omission disables the limit")

    @property
    def resources_enabled(self) -> bool:
        return any(value is not None for value in (self.max_concurrent_tasks,
                   self.min_available_memory_mb, self.max_load_per_cpu))

    def resource_limits(self) -> dict:
        return {"enabled": self.resources_enabled, "max_concurrent_tasks": self.max_concurrent_tasks,
                "min_available_memory_mb": self.min_available_memory_mb, "max_load_per_cpu": self.max_load_per_cpu,
                "scope": "opt_in_task_sub_owner_lifetime", "reservation": False,
                "automatic_queue": False, "super_enforced": False}

    def check(self, channel: str, method: str, timeout: float | None = None) -> None:
        if channel not in self.allowed_channels:
            raise ValueError(f"Execution policy forbids channel {channel}; no task started or channel substituted")
        if method not in self.allowed_methods:
            raise ValueError(f"Execution policy forbids mode {method}; no task started or permission expanded")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                   or not math.isfinite(timeout) or not 1 <= timeout <= self.max_task_seconds):
            raise ValueError(f"Execution policy requires task timeout from 1 to {self.max_task_seconds:g} seconds")

    def public(self) -> dict:
        return {"allowed_channels": sorted(self.allowed_channels), "allowed_methods": sorted(self.allowed_methods),
                "max_task_seconds": self.max_task_seconds, "prefer_same_harness": self.prefer_same_harness,
                "scope": "orchestra_managed_entries", "timeout_scope": "sub_tasks", "grants_tools": False,
                "host_bypass_enforced": False, "replay_after_start": False, "resources": self.resource_limits()}


def load_policy(path: str | Path | None = None) -> ExecutionPolicy:
    if path is None:
        return ExecutionPolicy()
    try:
        raw = yaml.safe_load(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError("Cannot read execution policy; select a valid YAML file") from exc
    resources = {"max_concurrent_tasks", "min_available_memory_mb", "max_load_per_cpu"}
    fields = {"allowed_channels", "allowed_methods", "max_task_seconds", "prefer_same_harness"} | resources
    if not isinstance(raw, dict) or set(raw) - fields:
        raise ValueError("Execution policy accepts only " + "/".join(sorted(fields)))
    values = {name: raw[name] for name in resources if name in raw}
    if any(value is None for value in values.values()):
        raise ValueError("Resource limits cannot be null; omit fields to disable them")
    for key, supported in (("allowed_channels", CHANNELS), ("allowed_methods", METHODS)):
        if key in raw:
            items = raw[key]
            if (not isinstance(items, list) or not items or any(not isinstance(item, str) for item in items)
                    or set(items) - supported or len(set(items)) != len(items)):
                raise ValueError(f"{key} must be a nonempty distinct list of supported values, without wildcards")
            values[key] = frozenset(items)
    if "max_task_seconds" in raw:
        limit = raw["max_task_seconds"]
        if (isinstance(limit, bool) or not isinstance(limit, (int, float))
                or not math.isfinite(limit) or not 1 <= limit <= 3600):
            raise ValueError("max_task_seconds must be 1–3600 seconds")
        values["max_task_seconds"] = limit
    if "prefer_same_harness" in raw:
        if type(raw["prefer_same_harness"]) is not bool:
            raise ValueError("prefer_same_harness must be boolean")
        values["prefer_same_harness"] = raw["prefer_same_harness"]
    return ExecutionPolicy(**values)
