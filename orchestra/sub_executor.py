"""统一 Sub 任务契约；后端只适配执行，账号轮换与 HTTP 协议仍由原系统持有。"""
from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import time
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
        started = time.monotonic()
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, cwd=task.cwd, env=env,
                                    start_new_session=True)
        except OSError:
            return _failure(target, "cli_unavailable", "无法启动官方 CLI")
        try:
            stdout, stderr = proc.communicate(task.prompt.encode(), timeout=task.timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            # 包含已经退出的组长留下的后代；仅操作本调用拥有的进程组。
            _signal_group(proc.pid, signal.SIGTERM)
            try:
                _, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                _signal_group(proc.pid, signal.SIGKILL)
                _, stderr = proc.communicate()
            finally:
                _signal_group(proc.pid, signal.SIGKILL)
            cancelled = isinstance(exc, KeyboardInterrupt)
            return _failure(target, "cancelled" if cancelled else "timeout",
                            "任务已停止；不会自动重放", 130 if cancelled else 124,
                            stderr.decode(errors="replace"), native_exit_code=proc.returncode)
        diagnostic = stderr.decode(errors="replace")
        descendants_at_exit = _group_exists(proc.pid)
        if descendants_at_exit:
            # EOF 只证明输出已关闭；正常退出也必须回收本次自有组，不算任务成功。
            _signal_group(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + 0.3
            while _group_exists(proc.pid) and time.monotonic() < deadline:
                time.sleep(0.01)
            if _group_exists(proc.pid):
                _signal_group(proc.pid, signal.SIGKILL)
        return self._parse_cli_result(target, stdout, diagnostic, proc, descendants_at_exit, channel, started)

    def _parse_cli_result(self, target, stdout, diagnostic, proc, descendants_at_exit, channel, started):
        try:
            payload = json.loads(stdout)
            if not isinstance(payload, dict):
                raise ValueError("结果不是 JSON 对象")
        except (ValueError, UnicodeDecodeError):
            return _failure(
                target, "process_group_remained" if descendants_at_exit else "invalid_result",
                "CLI 退出后仍有本次同组后代；已尝试回收，不计成功" if descendants_at_exit
                else "官方 CLI 未返回有效 JSON 终态", 1, diagnostic,
                native_exit_code=proc.returncode, descendants_at_exit=descendants_at_exit,
            )
        response = payload.get("result")
        valid = (not descendants_at_exit and proc.returncode == 0 and payload.get("is_error") is False
                 and payload.get("subtype") == "success" and isinstance(response, str)
                 and bool(response.strip()) and not payload.get("permission_denials"))
        result = {
            "status": "success" if valid else "error", "channel": channel,
            "native_cli": "claude", "execution_method": "headless_cli", "native_exit_code": proc.returncode,
            "exit_code": proc.returncode, "subtype": payload.get("subtype"),
            "is_error": payload.get("is_error"), "response": response if isinstance(response, str) else None,
            "session_id": payload.get("session_id"), "permission_denials": payload.get("permission_denials"),
            "usage": payload.get("usage"), "served_model": None, "selected_account": None,
            "duration_seconds": round(time.monotonic() - started, 4),
            "descendants_at_exit": descendants_at_exit,
        }
        if not valid:
            error_code = ("permission_denied" if payload.get("permission_denials")
                          else "process_group_remained" if descendants_at_exit
                          else "native_agent_failed")
            result["error"] = {
                "code": error_code,
                "message": "CLI 退出后仍有本次同组后代；已尝试回收，不计成功" if descendants_at_exit
                else "官方 CLI 退出状态、权限或终态未满足成功契约",
            }
        return SubResult(target, result, 0 if valid else 1, diagnostic)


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


def _group_exists(pid: int) -> bool:
    """只探测本次 start_new_session 创建的组；无法确认时不声称已清理。"""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _signal_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass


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
