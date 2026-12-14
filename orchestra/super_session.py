"""Explicit Super channel entry points; native sign-in never becomes a gateway HTTP provider."""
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
        "description": "Use the gateway Super pool, including configured CPA/API channels",
    },
    "codex-official": {"transport": "native_cli", "authentication": "codex_chatgpt_login",
                       "description": "Official Codex ChatGPT sign-in; subscription credentials are never forwarded"},
    "codex-gateway": {"transport": "http_gateway", "authentication": "gateway_managed",
                      "description": "Codex uses configured API channels through the local Responses gateway; no subscription-token forwarding"},
    "codex-native": {"transport": "native_cli", "authentication": "native_configured",
                    "description": "Retain local Codex configuration without a gateway requirement or a claim of an official connection"},
    "gemini-native": {"transport": "native_cli", "authentication": "native_configured",
                      "description": "Retain the Gemini CLI's local connection and authentication; no gateway requirement or subscription-credential proxy"},
    "claude-native": {"transport": "native_cli", "authentication": "native_configured",
                     "description": "Retain local Claude Code configuration without requiring a gateway or switching connections"},
    "claude-official": {
        "transport": "native_cli",
        "authentication": "claude_code_login",
        "description": "Official Claude Code handles its own authentication and connection; no subscription-token forwarding",
    },
}
# Override the same keys in this process and --settings so stale file bindings cannot become active again.
# Do not change HOME/CLAUDE_CONFIG_DIR or read, copy, or print native sign-in credentials.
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
        # Do not use --bare/--setting-sources: user/project permissions, hooks, and sandbox remain active.
        # The official client continues to enforce managed-policy precedence.
        return ([self.executable, *arguments] if self.channel in {"claude-native", "gemini-native"} else
                [self.executable, "--settings", json.dumps(self.settings), *arguments])


def prepare_session(channel: str, cwd: str, model: str | None = None,
                    gateway_url: str | None = None) -> SuperSession:
    if channel not in CHANNELS:
        raise ValueError("Unknown Super channel")
    if channel not in {"gateway", "codex-gateway"}:
        from .native_plugin import module

        return module("native").prepare_session(channel, cwd, model)
    if channel == "codex-gateway":
        from .codex_session import prepare_codex_session

        return prepare_codex_session(channel, cwd, model, gateway_url)
    workspace = Path(cwd).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("--cwd must be an existing project directory")
    executable = shutil.which("claude")
    if executable is None:
        raise ValueError("Official Claude Code not found; install the official client and ensure claude is in PATH")
    selected_model = model or "agentos-superior"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/\[\]-]{0,127}", selected_model):
        raise ValueError("--model must be a model identifier, not command arguments or whitespace")
    binding = dict(_ROUTE_RESET)
    settings: dict = {"apiKeyHelper": "", "customHeadersHelper": "", "env": binding}
    from .service import gateway_url as resolve_gateway_url

    gateway_url = resolve_gateway_url(gateway_url)
    parsed = urlsplit(gateway_url)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {"", "/", "/v1", "/v1/"}):
        raise ValueError("--gateway-url must be a local HTTP gateway address")
    binding.update(ANTHROPIC_BASE_URL=gateway_url.rstrip("/"),
                   ANTHROPIC_API_KEY="", ANTHROPIC_AUTH_TOKEN="local-gateway",
                   CLAUDE_CODE_SUBAGENT_MODEL="agentos-subordinate",
                   CLAUDE_CODE_SUBAGENT_MODEL_FORCE="1")
    for family in ("SONNET", "OPUS", "FABLE"):
        binding[f"ANTHROPIC_DEFAULT_{family}_MODEL"] = "agentos-superior"
    binding["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = "agentos-subordinate"
    # Bypass the host HTTP proxy for loopback; preserve other egress settings and existing bypasses.
    for key in ("NO_PROXY", "no_proxy"):
        binding[key] = ",".join(dict.fromkeys(
            ["127.0.0.1", "localhost", "::1"]
            + [x.strip() for x in os.environ.get(key, "").split(",") if x.strip()]
        ))
    environment = {**os.environ, **binding}
    # Retain CLAUDECODE, permission/sandbox markers, and all native nested-session protections.
    return SuperSession(channel, str(workspace), selected_model, executable, settings, environment)


def target_catalog(cfg) -> list[dict]:
    """Derive available channels from the canonical catalog without storing account, model, or auth state separately."""
    return [{**target.to_dict(), "super_selectable": target.agent in {"claude_code", "codex", "gemini_cli"}}
            for target in cfg.execution_targets.values()]


def prepare_target_session(cfg, target_id: str, cwd: str,
                           gateway_url: str | None = None) -> SuperSession:
    target = cfg.execution_targets.get(target_id)
    if target is None:
        raise ValueError("Unknown execution target; query the catalog with --list-targets first")
    if target.native_session_only:
        session = prepare_session(target.channel, cwd, target.model)
    elif target.agent == "codex" and target.provider and target.alias:
        session = prepare_session("codex-gateway", cwd, target.alias, gateway_url)
    elif target.agent == "claude_code" and target.provider and target.alias:
        session = prepare_session("gateway", cwd, target.alias, gateway_url)
    else:
        raise ValueError("This target does not support native Super sessions; no task started or target changed")
    return replace(session, target_id=target_id)


def session_status(session: SuperSession) -> tuple[dict, int]:
    if session.channel not in {"gateway", "codex-gateway"}:
        from .native_plugin import module

        return module("native").session_status(session)
    if session.channel == "codex-gateway":
        return {"channel": session.channel, **CHANNELS[session.channel], "status": "configured",
                "requested_model": session.model or None, "target_id": session.target_id,
                "generation_verified": False, "authentication_verified": False}, 0
    result = {
        "channel": session.channel,
        **CHANNELS[session.channel],
        "requested_model": session.model,
        "target_id": session.target_id,
        "requested_endpoint": session.settings["env"]["ANTHROPIC_BASE_URL"],
        "generation_verified": False,
    }
    # API binding status is not a service health check or proof of model availability or quota.
    result["status"] = "configured"
    return result, 0


def replace_with_native(session: SuperSession, *, login: bool = False,
                        print_mode: bool = False, prompt: str | None = None,
                        resume: str | None = None) -> None:
    if session.channel not in {"gateway", "codex-gateway"}:
        from .native_plugin import module

        return module("native").replace_with_native(session, login=login, print_mode=print_mode,
                                                    prompt=prompt, resume=resume)
    if login:
        raise ValueError("Gateway API connections do not support native subscription sign-in")
    if session.channel == "codex-gateway":
        from .codex_session import codex_arguments

        arguments = codex_arguments(session, print_mode=print_mode, prompt=prompt, resume=resume)
    else:
        arguments = ["--model", session.model] if session.model else []
        if print_mode:
            arguments += ["--print", "--output-format", "json"]
        if resume:
            arguments.append(f"--resume={resume}")
        if prompt is not None:
            arguments += ["--", prompt]
    os.chdir(session.cwd)
    # Hand off the terminal and PID directly; no custom background tasks, permission proxying, or cross-channel replay after exit.
    os.execvpe(session.executable, session.command(*arguments), session.environment)
