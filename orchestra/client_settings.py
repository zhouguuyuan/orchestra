"""Single source of deployment-wiring fields; merge routing only, not permissions or native login files."""
from __future__ import annotations

import fcntl
import json
import os
import uuid
from pathlib import Path

from .config import ConfigError
from .super_session import _ROUTE_RESET


def settings_path(state):
    saved = state.get("deployment", {}).get("client_settings_path")
    if saved:
        return Path(saved)
    directory = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return directory.expanduser().absolute() / "settings.json"


def client_mode(state):
    return state.get("deployment", {}).get("mode") or ("service-only" if os.environ.get("SSH_CONNECTION") else "local")


def available_pools(cfg):
    available = set(cfg.aliases)
    if cfg.settings.get("native_claude_bridge"):
        available.update(cfg.model_pools)
    return all(role in available for role in ("agentos-superior", "agentos-subordinate"))


def merged_settings(settings, state):
    if not isinstance(settings, dict) or not isinstance(settings.get("env", {}), dict):
        raise ConfigError("Claude Code settings.json and env must be objects; original file retained")
    binding = dict(_ROUTE_RESET)
    binding.update(ANTHROPIC_BASE_URL=f"http://127.0.0.1:{state['port']}",
                   ANTHROPIC_API_KEY="", ANTHROPIC_AUTH_TOKEN="local-gateway",
                   ANTHROPIC_MODEL="agentos-superior", CLAUDE_CODE_SUBAGENT_MODEL="agentos-subordinate",
                   CLAUDE_CODE_SUBAGENT_MODEL_FORCE="1")
    for family in ("SONNET", "OPUS", "FABLE", "HAIKU"):
        role = "agentos-subordinate" if family == "HAIKU" else "agentos-superior"
        binding[f"ANTHROPIC_DEFAULT_{family}_MODEL"] = role
        binding[f"ANTHROPIC_DEFAULT_{family}_MODEL_NAME"] = role
    env = {**settings.get("env", {}), **binding}
    for key in ("NO_PROXY", "no_proxy"):
        bypass = env.get(key, os.environ.get(key, ""))
        if not isinstance(bypass, str):
            raise ConfigError(f"Claude Code env.{key} must be a string; original file retained")
        env[key] = ",".join(dict.fromkeys(
            ["127.0.0.1", "localhost", "::1"] + [item.strip() for item in bypass.split(",") if item.strip()]))
    return {**settings, "env": env, "apiKeyHelper": "", "customHeadersHelper": ""}


def inspect_claude_settings(cfg, state):
    """Read-only diagnostics return key names, never authentication values or configuration contents."""
    from .service import _regular

    mode = client_mode(state)
    path = settings_path(state)
    result = {"mode": mode, "path": str(path), "drift": [],
              "backup": state.get("deployment", {}).get("backup"), "reason": None}
    if mode == "service-only" or not available_pools(cfg):
        return result | {"status": "skipped", "reason": "service_only" if mode == "service-only" else "canonical_pools_unavailable"}
    try:
        _regular(path)
        if not path.exists():
            return result | {"status": "missing", "reason": "settings_missing"}
        settings = json.loads(path.read_text())
        expected = merged_settings(settings, state)
        drift = ["env." + key for key, value in expected["env"].items() if settings.get("env", {}).get(key) != value]
        drift.extend(key for key in ("apiKeyHelper", "customHeadersHelper") if settings.get(key) != expected[key])
        return result | {"status": "drifted" if drift else "bound", "drift": drift}
    except (OSError, ValueError):
        return result | {"status": "error", "reason": "settings_unreadable_or_invalid"}


def sync_claude_settings(home, state):
    from .service import _atomic_write, _regular
    from .service_runner import load_configuration

    if client_mode(state) == "service-only":
        return {"status": "skipped", "reason": "service_only", "changed": False}
    cfg, setup = load_configuration(state["config"], setup_mode=True)
    if setup or not available_pools(cfg):
        return {"status": "skipped", "reason": "canonical_pools_unavailable", "changed": False}
    path = settings_path(state)
    _regular(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = path.parent / "orchestra-settings.lock"
    _regular(lock)
    with lock.open("a+") as stream:
        lock.chmod(0o600)
        fcntl.flock(stream, fcntl.LOCK_EX)
        original = path.read_text() if path.exists() else None
        settings = json.loads(original) if original is not None else {}
        updated = merged_settings(settings, state)
        result = {"status": "bound", "path": str(path), "changed": updated != settings}
        if updated == settings:
            return result
        backup = None
        if original is not None:
            backups = home / "backups"
            _regular(backups)
            backups.mkdir(mode=0o700, exist_ok=True)
            backup = backups / ("claude-settings-" + uuid.uuid4().hex + ".json")
            _atomic_write(backup, original)
        if (path.read_text() if path.exists() else None) != original:
            raise ConfigError("Claude Code settings.json changed concurrently; current file retained, rerun deployment explicitly")
        _atomic_write(path, json.dumps(updated, ensure_ascii=False, indent=2) + "\n")
        if backup is not None:
            result["backup"] = str(backup)
        return result
