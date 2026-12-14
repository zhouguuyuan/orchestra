"""Explicit native tasks without gateway configuration; reuse executors without adding role pools or permission systems."""
from __future__ import annotations

from dataclasses import dataclass

from .execution_policy import ExecutionPolicy
from .sub_executor import run_target, validate_task
from .super_session import prepare_session
from .targets import NATIVE_CHANNELS, ExecutionTarget

CHANNELS = ("claude-native", "claude-official", "gemini-native")


@dataclass(frozen=True)
class NativeTask:
    target: ExecutionTarget
    cwd: str
    timeout: float
    model_selection: str

    def describe(self) -> dict:
        return {"source": "explicit_native_request", "target_id": None, "pool": None,
                "channel": self.target.channel, "requested_model": self.target.model or None,
                "model_selection": self.model_selection,
                "execution_method": "headless_cli", "timeout_seconds": self.timeout,
                "permissions": "native_authority", "automatic_replay": False,
                "authentication_verified": False, "generation_verified": False,
                "task_completion_verified": False, "served_model": None, "selected_account": None}

    def run(self, prompt: str) -> tuple[dict, int, str]:
        payload, code, diagnostic = run_target(self.target, None, prompt, self.cwd, self.timeout)
        # An ephemeral request is not a canonical target; an empty model retains the native default without guessing the served model.
        return {**self.describe(), **payload, "source": "explicit_native_request", "target_id": None,
                "model": self.target.model or None, "requested_model": self.target.model or None}, code, diagnostic


def prepare_native_task(channel: str, cwd: str, model: str | None = None, timeout: float = 600,
                        policy: ExecutionPolicy | None = None) -> NativeTask:
    if channel not in CHANNELS:
        raise ValueError("Standalone native tasks support connected Claude/Gemini native channels only; Codex Sub remains blocked and no channel was substituted")
    if model is not None and not model:
        raise ValueError("--model cannot be empty; omit it to retain the native default")
    policy = policy or ExecutionPolicy()
    policy.check(channel, "headless_cli", timeout)
    invalid = validate_task("Native task pre-launch check", cwd, timeout, None)
    if invalid is not None:
        raise ValueError(invalid[1])
    session = prepare_session(channel, cwd, model)
    # One-shot, nonpersistent identity used only to reuse the executor; it never joins a catalog or model pool.
    agent, reference = NATIVE_CHANNELS[channel]
    target = ExecutionTarget("native-request", agent, channel, session.model,
                             "configured", reference, None, ("native_session", "native_task"), None)
    selection = "explicit" if model is not None else "native_default" if not session.model else "channel_default"
    return NativeTask(target, session.cwd, timeout, selection)
