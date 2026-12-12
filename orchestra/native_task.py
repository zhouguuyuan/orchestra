"""免网关配置的显式原生任务；复用既有执行器，不创建角色池或权限系统。"""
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
        # 临时请求不是 canonical 目标；空模型表示沿用原生默认，不猜实际模型。
        return {**self.describe(), **payload, "source": "explicit_native_request", "target_id": None,
                "model": self.target.model or None, "requested_model": self.target.model or None}, code, diagnostic


def prepare_native_task(channel: str, cwd: str, model: str | None = None, timeout: float = 600,
                        policy: ExecutionPolicy | None = None) -> NativeTask:
    if channel not in CHANNELS:
        raise ValueError("独立原生任务只支持 Claude/Gemini 已接通的原生渠道；Codex Sub 仍阻塞，未替换渠道")
    if model is not None and not model:
        raise ValueError("--model 不能是空字符串；省略参数才能沿用原生默认")
    policy = policy or ExecutionPolicy()
    policy.check(channel, "headless_cli", timeout)
    invalid = validate_task("原生任务启动前检查", cwd, timeout, None)
    if invalid is not None:
        raise ValueError(invalid[1])
    session = prepare_session(channel, cwd, model)
    # 仅用于复用执行器的单次、非持久化身份；不会加入目录或任何模型池。
    agent, reference = NATIVE_CHANNELS[channel]
    target = ExecutionTarget("native-request", agent, channel, session.model,
                             "configured", reference, None, ("native_session", "native_task"), None)
    selection = "explicit" if model is not None else "native_default" if not session.model else "channel_default"
    return NativeTask(target, session.cwd, timeout, selection)
