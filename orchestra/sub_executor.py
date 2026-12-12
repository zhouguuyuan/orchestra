"""统一 Sub 任务契约；后端只适配执行，账号轮换与 HTTP 协议仍由原系统持有。"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess as subprocess  # 保留旧测试/调用者的标准库补丁入口。
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from .external_sub import ExternalSub, external_status, run_external_sub
from .targets import ExecutionTarget


@dataclass(frozen=True)
class SubTask:
    prompt: str
    cwd: str
    timeout: float = 600


@dataclass(frozen=True)
class SubResult:
    target: ExecutionTarget
    payload: dict
    exit_code: int
    diagnostic: str = ""

    def to_dict(self) -> dict:
        # 选择策略和实际账号分开：HTTP CLI 不提供真实账号时保持未知。
        return {
            **self.payload,
            "target_id": self.target.id,
            "agent": self.target.agent,
            "gateway": self.target.gateway,
            "model": self.target.model,
            "requested_model": self.target.model,
            "account": self.target.account,
            "account_ref": self.target.account_ref,
            "selected_account": self.payload.get("selected_account"),
            "served_model": self.payload.get("served_model"),
        }


def _failure(target: ExecutionTarget, code: str, message: str, exit_code: int = 1,
             diagnostic: str = "", *, native_exit_code: int | None = None,
             descendants_at_exit: bool | None = None) -> SubResult:
    payload = {"status": "error", "error": {"code": code, "message": message}}
    if native_exit_code is not None:
        payload.update(native_exit_code=native_exit_code, exit_code=native_exit_code)
    if descendants_at_exit is not None:
        payload["descendants_at_exit"] = descendants_at_exit
    return SubResult(target, payload, exit_code, diagnostic)


def _invalid_cwd(cwd: str, state_home: Path | None = None) -> bool:
    try:
        workspace = Path(cwd).expanduser().resolve()
        state = state_home.resolve() if state_home is not None else None
        return (not workspace.is_dir() or workspace in (Path("/"), Path.home().resolve())
                or (state is not None and (workspace == state or workspace in state.parents
                                          or state in workspace.parents)))
    except (OSError, RuntimeError, TypeError, ValueError):
        return True


class SubExecutor(ABC):
    @abstractmethod
    def execute(self, task: SubTask, target: ExecutionTarget) -> SubResult:
        """只执行一次，不在账号、模型或后端之间重放。"""

    @abstractmethod
    def status(self, target: ExecutionTarget) -> dict:
        """只读入口信息，不证明实际任务健康。"""


class SeatMuxExecutor(SubExecutor):
    def __init__(self, external: ExternalSub | None):
        self.external = external

    def status(self, target: ExecutionTarget) -> dict:
        return {"target": target.to_dict(), "backend": external_status(self.external)}

    def execute(self, task: SubTask, target: ExecutionTarget) -> SubResult:
        spec = replace(self.external, timeout=task.timeout) if self.external is not None else None
        payload, code, diagnostic = run_external_sub(spec, task.prompt, task.cwd)
        return SubResult(target, {**payload, "native_agent": payload.get("agent"),
                                  "selected_account": payload.get("account")}, code, diagnostic)


class NativeAgentExecutor(SubExecutor):
    def __init__(self, gateway_url: str | None = None):
        from .service import gateway_url as resolve_gateway_url

        gateway_url = resolve_gateway_url(gateway_url)
        # 本入口只接本机网关，不将宿主凭据发送给任意 URL。
        parsed = urlsplit(gateway_url)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/", "/v1", "/v1/"}):
            raise ValueError("gateway_url 须为本机 HTTP 网关地址")
        self.gateway_url = gateway_url.rstrip("/")

    def status(self, target: ExecutionTarget) -> dict:
        return {"target": target.to_dict(), "cli_available": shutil.which("claude") is not None,
                "generation_verified": False}

    def execute(self, task: SubTask, target: ExecutionTarget) -> SubResult:
        cli = shutil.which("claude")
        if not cli:
            return _failure(target, "cli_unavailable", "未找到官方 Claude Code CLI")
        if not target.alias:
            return _failure(target, "alias_missing", "目标缺少派生 HTTP alias", 2)
        if any(os.environ.get(key, "").lower() in {"1", "true"} for key in (
            "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
        )):
            return _failure(target, "gateway_binding_conflict", "宿主云厂商模式与本机网关入口冲突；未启动任务", 2)
        # 只覆盖本调用的入口与占位认证；保留 CLAUDECODE/FORCE/权限上下文。
        binding = {"ANTHROPIC_BASE_URL": self.gateway_url,
                   "ANTHROPIC_AUTH_TOKEN": "local-gateway", "ANTHROPIC_API_KEY": ""}
        env = {**os.environ, **binding}
        argv = [cli, "-p", "--model", target.alias, "--output-format", "json",
                "--no-session-persistence", "--settings", json.dumps({"env": binding})]
        return self._execute_cli(task, target, argv, env, "gateway")

    def _execute_cli(self, task: SubTask, target: ExecutionTarget, argv: list[str],
                     env: dict, channel: str) -> SubResult:
        from types import SimpleNamespace
        from .native_plugin import module

        try:
            backend = module("process")
        except ValueError as exc:
            return _failure(target, "native_plugin_unavailable", str(exc), 2)

        def parse(stdout, diagnostic, returncode, descendants, channel, started):
            result = self._parse_cli_result(target, stdout, diagnostic,
                SimpleNamespace(returncode=returncode), descendants, channel, started)
            return result.payload, result.exit_code, result.diagnostic

        payload, code, diagnostic = backend.run_cli(task.prompt, task.cwd, task.timeout,
                                                   argv, env, channel, result_parser=parse)
        return SubResult(target, payload, code, diagnostic)

    def _parse_cli_result(self, target, stdout, diagnostic, proc, descendants_at_exit, channel, started):
        from .native_plugin import module

        payload, code, diagnostic = module("process").parse_cli_result(
            stdout, diagnostic, proc.returncode, descendants_at_exit, channel, started)
        return SubResult(target, payload, code, diagnostic)


class OfficialAgentExecutor(NativeAgentExecutor):
    """独立官方无头会话；复用同一终态和进程清理契约，不复刻模型工具循环。"""
    def __init__(self):
        # 仅复用 CLI 执行和解析；原生任务不解析或依赖 HTTP 网关。
        pass

    def execute(self, task: SubTask, target: ExecutionTarget) -> SubResult:
        from .super_session import prepare_session, session_status

        try:
            session = prepare_session(target.channel, task.cwd, target.model)
        except ValueError as exc:
            return _failure(target, "official_unavailable", str(exc), 2)
        _status, code = session_status(session)
        if code:
            return _failure(target, "official_login_required", "未确认官方原生认证；未启动任务", 2)
        arguments = ["--print", "--output-format", "json", "--no-session-persistence"]
        if session.model:
            arguments += ["--model", session.model]
        argv = session.command(*arguments)
        return self._execute_cli(task, target, argv, session.environment, target.channel)


def validate_task(prompt: str, cwd: str, timeout: float,
                  external: ExternalSub | None) -> tuple[str, str] | None:
    """选择、配额刷新和执行共用输入边界；非法任务不触发外部动作。"""
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 1 <= timeout <= 3600):
        return "invalid_timeout", "任务超时须为1–3600秒"
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 2 * 1024 * 1024:
        return "invalid_prompt", "任务须非空且不超过2MiB"
    if _invalid_cwd(cwd, Path(external.home) if external is not None else None):
        return "invalid_cwd", "请选择具体项目目录，不能使用HOME、根目录或SeatMux状态目录"
    return None


def run_target(target: ExecutionTarget, external: ExternalSub | None, prompt: str, cwd: str,
               timeout: float, gateway_url: str | None = None) -> tuple[dict, int, str]:
    """统一选择结果进入同一契约；不自动回退到其他目标。"""
    def done(result: SubResult) -> tuple[dict, int, str]:
        return result.to_dict(), result.exit_code, result.diagnostic

    invalid = validate_task(prompt, cwd, timeout, external)
    if invalid is not None:
        return done(_failure(target, *invalid, 2))
    if target.agent == "codex":
        return done(_failure(target, "executor_unavailable", "Codex Sub 结果解析仍阻塞；未启动任务或改用 Claude", 2))
    if target.agent == "agy":
        from .external_sub import MODEL
        if (target.gateway != "seatmux" or target.provider is not None or target.model != MODEL
                or target.account != {"mode": "auto", "ref": "antigravity"}):
            return done(_failure(target, "invalid_target", "agy 目标与 SeatMux 账号池不一致", 2))
        executor = SeatMuxExecutor(external)
    elif target.agent == "gemini_cli":
        if (target.channel != "gemini-native" or target.provider is not None
                or target.account != {"mode": "configured", "ref": "gemini-cli"}):
            return done(_failure(target, "invalid_target", "Gemini CLI 目标须使用原生连接与原生认证引用", 2))
        from .gemini_executor import GeminiAgentExecutor

        executor = GeminiAgentExecutor()
    elif target.native_session_only:
        if "native_task" not in target.capabilities:
            return done(_failure(target, "executor_unavailable", "该目标仅支持原生会话；Codex Sub 结果解析仍阻塞，未启动任务", 2))
        if target.provider is not None or target.account != {"mode": "configured", "ref": "claude-code"}:
            return done(_failure(target, "invalid_target", "官方原生目标不能绑定 HTTP 凭据", 2))
        executor = OfficialAgentExecutor()
    elif target.agent == "claude_code":
        if (not target.provider or target.account_ref != target.provider or target.gateway == "seatmux"):
            return done(_failure(target, "invalid_target", "HTTP 目标与账号策略绑定不一致", 2))
        try:
            executor = NativeAgentExecutor(gateway_url)
        except ValueError:
            return done(_failure(target, "invalid_gateway", "gateway_url 须为本机 HTTP 网关地址", 2))
    else:
        return done(_failure(target, "unknown_agent", "未知执行器", 2))
    return done(executor.execute(SubTask(prompt, str(Path(cwd).expanduser().resolve()), timeout), target))
