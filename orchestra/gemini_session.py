"""Gemini CLI 原生连接；认证、配置、权限与会话记录仍由客户端持有。"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path


def prepare_gemini_session(cwd: str, model: str | None = None):
    from .super_session import SuperSession

    workspace = Path(cwd).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("--cwd 必须是存在的项目目录")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/\[\]-]{0,127}", model):
        raise ValueError("--model 必须是模型标识，不接受选项或空白")
    executable = shutil.which("gemini")
    if executable is None:
        raise ValueError("未找到 Gemini CLI；请独立安装官方客户端并确保 gemini 在 PATH 中")
    return SuperSession("gemini-native", str(workspace), model or "", executable, {}, dict(os.environ))


def gemini_arguments(session, *, login: bool = False, print_mode: bool = False,
                     prompt: str | None = None, resume: str | None = None) -> list[str]:
    if login:
        raise ValueError("Gemini 认证由原生 CLI 的登录界面处理；未实现独立浏览器认证协议，不会伪造登录 API")
    arguments = ["--model", session.model] if session.model else []
    if resume is not None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", resume):
            raise ValueError("--resume 必须是原生会话标识、序号或 latest")
        arguments.append("--resume=" + resume)
    if print_mode:
        arguments += ["--output-format", "json"]
    if prompt is not None:
        arguments.append(("--prompt=" if print_mode else "--prompt-interactive=") + prompt)
    # 无头任务由 PIPE stdin 触发原生 non-TTY 模式；不把任务正文放入 argv。
    return arguments
