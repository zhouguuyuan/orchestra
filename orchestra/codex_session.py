"""Codex 原生连接绑定；不读取认证文件，不修改权限、规则或共享配置。"""
from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class CodexSession:
    channel: str
    cwd: str
    model: str | None
    executable: str
    environment: dict[str, str] = field(repr=False)
    overrides: tuple[str, ...] = ()
    target_id: str | None = None

    def command(self, *arguments: str) -> list[str]:
        options = [part for value in self.overrides for part in ("-c", value)]
        return [self.executable, *options, *arguments]


def prepare_codex_session(channel: str, cwd: str, model: str | None = None,
                          gateway_url: str | None = None) -> CodexSession:
    if channel not in {"codex-official", "codex-native", "codex-gateway"}:
        raise ValueError("未知 Codex 渠道")
    workspace = Path(cwd).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("--cwd 必须是存在的项目目录")
    executable = shutil.which("codex")
    if executable is None:
        raise ValueError("未找到官方 Codex CLI；请先安装并确保 codex 在 PATH 中")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", model):
        raise ValueError("Codex 模型须为安全标识，不接受空白或命令参数")
    environment = dict(os.environ)
    overrides = ()
    if channel == "codex-gateway":
        from .service import gateway_url as resolve_gateway_url

        gateway_url = resolve_gateway_url(gateway_url)
        parsed = urlsplit(gateway_url)
        if (parsed.scheme not in {"http", "https"}
                or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise ValueError("Codex 网关地址须为无凭据、无路径的本机 HTTP(S) 地址")
        # 整张子表替换，避免继承同名 provider 的认证头；不加载或转发原生 token。
        provider = ('{name="Orchestra",base_url=' + json.dumps(gateway_url.rstrip("/") + "/v1")
                    + ',wire_api="responses",requires_openai_auth=false,supports_websockets=false}')
        overrides = ('model_provider="orchestra"', "model_providers.orchestra=" + provider)
        for key in ("NO_PROXY", "no_proxy"):
            environment[key] = ",".join(dict.fromkeys(
                ["127.0.0.1", "localhost", "::1"]
                + [value.strip() for value in environment.get(key, "").split(",") if value.strip()]
            ))
        model = model or "agentos-superior"
    if channel == "codex-official":
        # 顶层覆盖保留原生权限与 managed requirements；不使用 ignore-user-config/rules。
        # Codex 原生 ChatGPT 登录由客户端自己读取/刷新，绝不转换为通用 API。
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"):
            environment.pop(key, None)
        binding = {
            "model_provider": "openai",
            "openai_base_url": "https://chatgpt.com/backend-api/codex",
            "chatgpt_base_url": "https://chatgpt.com/backend-api/",
            "forced_login_method": "chatgpt",
            "model_providers.openai.model_catalog_url": "https://chatgpt.com/backend-api/codex/models",
        }
        overrides = tuple(f"{key}={json.dumps(value)}" for key, value in binding.items())
    return CodexSession(channel, str(workspace), model, executable, environment, overrides)


def codex_arguments(session: CodexSession, *, login: bool = False, print_mode: bool = False,
                    prompt: str | None = None, resume: str | None = None) -> list[str]:
    if login:
        if session.channel != "codex-official":
            raise ValueError("原生配置连接请使用其自己的登录入口；不会替换认证方式")
        return ["login", "--device-auth"]
    if resume is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", resume):
        raise ValueError("--resume 须为明确的原生会话 ID")
    args = ["exec"] if print_mode else []
    if resume:
        args += ["resume", resume]
    if session.model:
        args += ["--model", session.model]
    if print_mode:
        args += ["--json"]
        if not resume:
            args += ["--ephemeral"]
    if prompt is not None:
        args += ["--", prompt]
    return args
