"""Native Codex connection binding without authentication-file reads or permission/rule/shared-config changes."""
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
    if channel != "codex-gateway":
        from .native_plugin import module

        return module("codex_session").prepare_codex_session(channel, cwd, model)
    workspace = Path(cwd).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("--cwd must be an existing project directory")
    executable = shutil.which("codex")
    if executable is None:
        raise ValueError("Official Codex CLI not found; install it and ensure codex is on PATH")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", model):
        raise ValueError("Codex model must be a safe identifier without whitespace/command arguments")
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
            raise ValueError("Codex gateway must be a local HTTP(S) address without credentials/path")
        # Replace the whole subtable to avoid inherited same-name provider authentication headers; load/forward no native tokens.
        provider = ('{name="Orchestra",base_url=' + json.dumps(gateway_url.rstrip("/") + "/v1")
                    + ',wire_api="responses",requires_openai_auth=false,supports_websockets=false}')
        overrides = ('model_provider="orchestra"', "model_providers.orchestra=" + provider)
        for key in ("NO_PROXY", "no_proxy"):
            environment[key] = ",".join(dict.fromkeys(
                ["127.0.0.1", "localhost", "::1"]
                + [value.strip() for value in environment.get(key, "").split(",") if value.strip()]
            ))
        model = model or "agentos-superior"
    return CodexSession(channel, str(workspace), model, executable, environment, overrides)


def codex_arguments(session: CodexSession, *, login: bool = False, print_mode: bool = False,
                    prompt: str | None = None, resume: str | None = None) -> list[str]:
    from .native_plugin import module

    return module("codex_session").codex_arguments(session, login=login, print_mode=print_mode,
                                                  prompt=prompt, resume=resume)
