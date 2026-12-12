"""Super 的显式渠道入口；原生登录不转换成网关 HTTP provider。"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

OFFICIAL_ENDPOINT = "https://api.anthropic.com"
CHANNELS = {
    "gateway": {
        "transport": "http_gateway",
        "authentication": "gateway_managed",
        "description": "沿用网关 Super 池，包括已配置的 CPA/API 等渠道",
    },
    "codex-official": {"transport": "native_cli", "authentication": "codex_chatgpt_login",
                       "description": "官方 Codex 的 ChatGPT 登录，不转发订阅凭据"},
    "codex-gateway": {"transport": "http_gateway", "authentication": "gateway_managed",
                      "description": "Codex 经本机 Responses 网关使用已配置的 API 渠道，不转发订阅令牌"},
    "codex-native": {"transport": "native_cli", "authentication": "native_configured",
                    "description": "沿用 Codex 本机配置，不要求网关，不证明连接为官方"},
    "gemini-native": {"transport": "native_cli", "authentication": "native_configured",
                      "description": "沿用 Gemini CLI 本机连接与认证，不要求网关，不代理订阅凭据"},
    "claude-native": {"transport": "native_cli", "authentication": "native_configured",
                     "description": "沿用 Claude Code 本机配置，不要求网关，不切换连接"},
    "claude-official": {
        "transport": "native_cli",
        "authentication": "claude_code_login",
        "description": "官方 Claude Code 自行认证和连接；不转发订阅令牌",
    },
}
# 显式覆盖当前进程和 --settings 的同一组键，防止文件中的旧绑定重新生效。
# 不改变 HOME/CLAUDE_CONFIG_DIR，不读取、复制或输出原生登录凭据。
_ROUTE_RESET = {
    "ANTHROPIC_MODEL": "",
    "ANTHROPIC_DEFAULT_MODEL": "",
    "ANTHROPIC_SMALL_FAST_MODEL": "",
    "ANTHROPIC_SMALL_FAST_MODEL_AWS_REGION": "",
    "CLAUDE_CODE_SUBAGENT_MODEL": "",
    "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "0",
    "CLAUDE_CODE_USE_BEDROCK": "0",
    "CLAUDE_CODE_USE_VERTEX": "0",
    "CLAUDE_CODE_USE_FOUNDRY": "0",
    "ANTHROPIC_PROFILE": "",
    "ANTHROPIC_FEDERATION_RULE_ID": "",
    "ANTHROPIC_ORGANIZATION_ID": "",
    "ANTHROPIC_IDENTITY_TOKEN": "",
    "ANTHROPIC_IDENTITY_TOKEN_FILE": "",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "",
    "ANTHROPIC_WORKSPACE_ID": "",
    "ANTHROPIC_CUSTOM_HEADERS": "",
}
for _family in ("HAIKU", "SONNET", "OPUS", "FABLE"):
    for _suffix in ("MODEL", "MODEL_NAME"):
        _ROUTE_RESET[f"ANTHROPIC_DEFAULT_{_family}_{_suffix}"] = ""


@dataclass(frozen=True)
class SuperSession:
    channel: str
    cwd: str
    model: str
    executable: str
    settings: dict = field(repr=False)
    environment: dict[str, str] = field(repr=False)
    target_id: str | None = None

    def command(self, *arguments: str) -> list[str]:
        # 不使用 --bare/--setting-sources：用户与项目的权限、hooks 和沙箱继续生效，
        # 托管策略的优先级仍由官方客户端执行。
        return ([self.executable, *arguments] if self.channel in {"claude-native", "gemini-native"} else
                [self.executable, "--settings", json.dumps(self.settings), *arguments])


def prepare_session(channel: str, cwd: str, model: str | None = None,
                    gateway_url: str | None = None) -> SuperSession:
    if channel not in CHANNELS:
        raise ValueError("未知 Super 渠道")
    if channel == "gemini-native":
        from .gemini_session import prepare_gemini_session

        return prepare_gemini_session(cwd, model)
    if channel.startswith("codex-"):
        from .codex_session import prepare_codex_session

        return prepare_codex_session(channel, cwd, model, gateway_url)
    workspace = Path(cwd).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("--cwd 必须是存在的项目目录")
    executable = shutil.which("claude")
    if executable is None:
        raise ValueError("未找到官方 Claude Code；请先安装官方客户端并确保 claude 在 PATH 中")
    selected_model = model or ("claude-opus-5-5" if channel == "claude-official" else "agentos-superior")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/\[\]-]{0,127}", selected_model):
        raise ValueError("--model 必须是模型标识，不接受命令参数或空白")
    if channel == "claude-official" and not (
        selected_model in {"opus", "sonnet", "haiku", "fable", "opusplan"}
        or selected_model.startswith("claude-")
    ):
        raise ValueError("官方渠道需要 Claude 模型 ID 或原生别名，不能使用网关 alias")

    if channel == "claude-native":
        # 不预检或改写既有连接；未指定模型时保留原生默认模型。
        return SuperSession(channel, str(workspace), model or "", executable, {}, dict(os.environ))
    binding = dict(_ROUTE_RESET)
    settings: dict = {"apiKeyHelper": "", "customHeadersHelper": "", "env": binding}
    if channel == "claude-official":
        binding.update(ANTHROPIC_BASE_URL=OFFICIAL_ENDPOINT,
                       ANTHROPIC_API_KEY="", ANTHROPIC_AUTH_TOKEN="")
        # 禁止继承网关配置的跨模型回退；账号/渠道选择不由失败后的自动重放承担。
        settings["fallbackModel"] = []
        settings["modelOverrides"] = {selected_model: selected_model}
    else:
        from .service import gateway_url as resolve_gateway_url

        gateway_url = resolve_gateway_url(gateway_url)
        parsed = urlsplit(gateway_url)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/", "/v1", "/v1/"}):
            raise ValueError("--gateway-url 须为本机 HTTP 网关地址")
        binding.update(ANTHROPIC_BASE_URL=gateway_url.rstrip("/"),
                       ANTHROPIC_API_KEY="", ANTHROPIC_AUTH_TOKEN="local-gateway",
                       CLAUDE_CODE_SUBAGENT_MODEL="agentos-subordinate",
                       CLAUDE_CODE_SUBAGENT_MODEL_FORCE="1")
        for family in ("SONNET", "OPUS", "FABLE"):
            binding[f"ANTHROPIC_DEFAULT_{family}_MODEL"] = "agentos-superior"
        binding["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = "agentos-subordinate"
        # loopback 不交给宿主 HTTP 代理；保留其他网络出口和已有 bypass。
        for key in ("NO_PROXY", "no_proxy"):
            binding[key] = ",".join(dict.fromkeys(
                ["127.0.0.1", "localhost", "::1"]
                + [x.strip() for x in os.environ.get(key, "").split(",") if x.strip()]
            ))
    environment = {**os.environ, **binding}
    # 不移除 CLAUDECODE、权限/沙箱标记或任何原生嵌套保护。
    return SuperSession(channel, str(workspace), selected_model, executable, settings, environment)


def target_catalog(cfg) -> list[dict]:
    """从 canonical 目录派生可选渠道；不另存账号、模型或认证状态。"""
    return [{**target.to_dict(), "super_selectable": target.agent in {"claude_code", "codex", "gemini_cli"}}
            for target in cfg.execution_targets.values()]


def prepare_target_session(cfg, target_id: str, cwd: str,
                           gateway_url: str | None = None) -> SuperSession:
    target = cfg.execution_targets.get(target_id)
    if target is None:
        raise ValueError("未知执行目标；先使用 --list-targets 查询目录")
    if target.native_session_only:
        session = prepare_session(target.channel, cwd, target.model)
    elif target.agent == "codex" and target.provider and target.alias:
        session = prepare_session("codex-gateway", cwd, target.alias, gateway_url)
    elif target.agent == "claude_code" and target.provider and target.alias:
        session = prepare_session("gateway", cwd, target.alias, gateway_url)
    else:
        raise ValueError("该目标不支持 Super 原生会话；未启动任务或更换目标")
    return replace(session, target_id=target_id)


def session_status(session: SuperSession) -> tuple[dict, int]:
    if session.channel in {"claude-native", "codex-native", "codex-gateway", "gemini-native"}:
        return {"channel": session.channel, **CHANNELS[session.channel], "status": "configured",
                "requested_model": session.model or None, "target_id": session.target_id,
                "generation_verified": False, "authentication_verified": False}, 0
    if session.channel == "codex-official":
        import asyncio

        from .codex_auth import CodexAuth

        try:
            status = asyncio.run(CodexAuth().status())
            return {**status, "target_id": session.target_id, "requested_model": session.model}, (
                0 if status["status"] == "authenticated" else 1)
        except ValueError:
            return {"channel": session.channel, "status": "error", "generation_verified": False,
                    "error": {"code": "official_login_required", "message": "Codex 原生认证未确认"}}, 1
    result = {
        "channel": session.channel,
        **CHANNELS[session.channel],
        "requested_model": session.model,
        "target_id": session.target_id,
        "requested_endpoint": session.settings["env"]["ANTHROPIC_BASE_URL"],
        "generation_verified": False,
    }
    if session.channel == "gateway":
        # 不把客户端安装或配置当成服务探活、模型可用、账号额度证据。
        result["status"] = "configured"
        return result, 0
    try:
        process = subprocess.run(
            session.command("auth", "status"), cwd=session.cwd, env=session.environment,
            capture_output=True, text=True, timeout=15, check=False,
        )
    except subprocess.TimeoutExpired:
        result.update(status="error", error={"code": "auth_status_timeout",
                                             "message": "官方认证状态查询超时；未启动模型任务"})
        return result, 1
    except OSError:
        result.update(status="error", error={"code": "cli_unavailable",
                                             "message": "无法执行官方 Claude Code"})
        return result, 1
    result["native_exit_code"] = process.returncode
    try:
        payload = json.loads(process.stdout)
        if not isinstance(payload, dict):
            raise TypeError("认证状态不是对象")
    except (ValueError, TypeError):
        result.update(status="error", error={"code": "invalid_auth_status",
                                             "message": "官方客户端未返回有效认证 JSON；请检查客户端版本及原生策略"})
        return result, 1
    # 仅选择无凭据、无个人身份的字段；原始 stdout/stderr 不落盘、不转发。
    method = payload.get("authMethod")
    if not isinstance(method, str) or method not in {
        "none", "claude.ai", "oauth_token", "api_key", "api_key_helper", "third_party",
    }:
        method = "unknown"
    logged_in = payload.get("loggedIn") is True
    result["authentication_status"] = {"logged_in": logged_in, "method": method}
    valid = process.returncode == 0 and logged_in and method in {"claude.ai", "oauth_token"}
    result["status"] = "authenticated" if valid else "error"
    if not valid:
        result["error"] = {
            "code": "official_login_required",
            "message": "未确认 Claude 原生订阅认证；运行 super --channel claude-official --login。"
                       "若托管策略要求其他渠道，请联系管理员；不会自动改用 API/CPA。",
        }
    return result, 0 if valid else 1


def replace_with_native(session: SuperSession, *, login: bool = False,
                        print_mode: bool = False, prompt: str | None = None,
                        resume: str | None = None) -> None:
    if session.channel == "gemini-native":
        from .gemini_session import gemini_arguments

        arguments = gemini_arguments(session, login=login, print_mode=print_mode, prompt=prompt, resume=resume)
        os.chdir(session.cwd)
        os.execvpe(session.executable, session.command(*arguments), session.environment)
        return
    if session.channel.startswith("codex-"):
        from .codex_session import codex_arguments

        arguments = codex_arguments(session, login=login, print_mode=print_mode, prompt=prompt, resume=resume)
        os.chdir(session.cwd)
        os.execvpe(session.executable, session.command(*arguments), session.environment)
        return
    if login:
        if session.channel != "claude-official":
            raise ValueError("--login 仅用于 claude-official；其他渠道继续使用各自认证入口")
        arguments = ["auth", "login", "--claudeai"]
    else:
        arguments = ["--model", session.model] if session.model else []
        if print_mode:
            arguments += ["--print", "--output-format", "json"]
        if resume:
            arguments.append(f"--resume={resume}")
        if prompt is not None:
            arguments += ["--", prompt]
    os.chdir(session.cwd)
    # 直接交接终端和 PID；不自建后台任务，不代理权限，不在退出后切渠道重放。
    os.execvpe(session.executable, session.command(*arguments), session.environment)
