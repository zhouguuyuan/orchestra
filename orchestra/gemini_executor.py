"""Gemini JSON 终态适配；进程生命周期复用现有原生执行器。"""
from __future__ import annotations

import json
import shutil
import time

from .gemini_session import gemini_arguments, prepare_gemini_session
from .sub_executor import NativeAgentExecutor, SubResult, _failure


def _counter(mapping, key):
    if key not in mapping:
        return None
    value = mapping[key]
    if type(value) is not int or value < 0:
        raise ValueError("无效原生工具统计")
    return value


class GeminiAgentExecutor(NativeAgentExecutor):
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
        try:
            payload = json.loads(stdout)
            if not isinstance(payload, dict):
                raise TypeError("原生终态不是对象")
            stats = payload.get("stats")
            if stats is not None and not isinstance(stats, dict):
                raise TypeError("原生统计不是对象")
            tools = (stats or {}).get("tools", {})
            if not isinstance(tools, dict):
                raise TypeError("原生工具统计不是对象")
            decisions = tools.get("totalDecisions", {})
            if not isinstance(decisions, dict):
                raise TypeError("原生工具决策不是对象")
            rejected, failed = _counter(decisions, "reject"), _counter(tools, "totalFail")
            warnings = payload.get("warnings", [])
            if not isinstance(warnings, list) or any(not isinstance(item, str) for item in warnings):
                raise ValueError("原生警告不是字符串数组")
        except (ValueError, TypeError, UnicodeDecodeError):
            return _failure(target, "invalid_result", "Gemini CLI 未返回有效 JSON 终态或统计", 1,
                            diagnostic, native_exit_code=proc.returncode, descendants_at_exit=descendants_at_exit)
        response = payload.get("response")
        error = ("process_group_remained" if descendants_at_exit else "permission_denied" if rejected
                 else "native_tool_failed" if failed else "native_warning" if warnings
                 else "native_agent_failed" if proc.returncode != 0 or payload.get("error") is not None
                 or not isinstance(response, str) or not response.strip() else None)
        models = (stats or {}).get("models")
        result = {"status": "error" if error else "success", "channel": channel, "native_cli": "gemini",
                  "execution_method": "headless_cli", "native_exit_code": proc.returncode,
                  "exit_code": proc.returncode, "response": response if isinstance(response, str) else None,
                  "session_id": payload.get("session_id") if isinstance(payload.get("session_id"), str) else None,
                  "served_model": None, "selected_account": None, "task_completion_verified": False,
                  "native_stats": stats, "native_warnings": warnings, "native_error": payload.get("error"),
                  "permission_denials": ([{"source": "native_stats.tools.totalDecisions.reject", "count": rejected}]
                                        if rejected else [] if rejected == 0 else None),
                  "usage": {"models": models} if isinstance(models, dict) and models else None,
                  "usage_format": "gemini_session_metrics" if isinstance(models, dict) and models else None,
                  "duration_seconds": round(time.monotonic() - started, 4),
                  "descendants_at_exit": descendants_at_exit}
        if error:
            result["error"] = {"code": error, "message": "Gemini CLI 退出、工具决策、警告或终态未满足成功契约；不重放"}
        return SubResult(target, result, 1 if error else 0, diagnostic)
