"""Gemini 的执行目标适配；原生进程和 JSON 契约统一由 CliWeave 实现。"""
import shutil

from .gemini_session import gemini_arguments, prepare_gemini_session
from .sub_executor import NativeAgentExecutor, SubResult, _failure


class GeminiAgentExecutor(NativeAgentExecutor):
    def __init__(self):
        # 只复用进程执行契约；原生 Gemini 不需要也不能隐式解析 HTTP 网关。
        pass

    def status(self, target):
        return {"target": target.to_dict(), "cli_available": shutil.which("gemini") is not None,
                "authentication_verified": False, "generation_verified": False}

    def execute(self, task, target):
        try:
            session = prepare_gemini_session(task.cwd, target.model or None)
        except ValueError as exc:
            return _failure(target, "native_unavailable", str(exc), 2)
        return self._execute_cli(task, target, session.command(*gemini_arguments(session, print_mode=True)),
                                 session.environment, "gemini-native")

    def _parse_cli_result(self, target, stdout, diagnostic, proc, descendants_at_exit, channel, started):
        from .native_plugin import module

        payload, code, diagnostic = module("gemini_result").parse_result(
            stdout, diagnostic, proc.returncode, descendants_at_exit, channel, started)
        return SubResult(target, payload, code, diagnostic)
