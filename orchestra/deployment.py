"""Deployment scenarios/read-only diagnostics; registration/runtime config are sole truth, without model requests."""
from __future__ import annotations

import importlib.metadata
import json
import shlex
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from . import client_settings, service
from .service_runner import load_configuration


def runtime_snapshot(home):
    state = service._state(home)
    if state is None:
        return None
    try:
        with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{state['port']}/admin/deployment", timeout=2) as response:
            data = json.load(response)
        return data if isinstance(data, dict) and data.get("schema") == "orchestra.deployment.v1" else None
    except (OSError, ValueError, URLError):
        return None


def ensure_restart_safe(home):
    observed = runtime_snapshot(home)
    if observed and observed.get("runtime", {}).get("restart_safe") is False:
        raise RuntimeError("Active native sessions remain; restart would interrupt tool continuation. Wait for completion before deployment, never replay tasks")


def describe(home, *, cfg=None, active_native_sessions=None, runtime_version=None):
    """Consumed by CLI or this instance API without exposing settings, keys or candidate bodies."""
    warnings = []
    try:
        state = service._state(home)
        observed = service.status(home)
    except (OSError, ValueError):
        state = None
        observed = {"status": "unmanaged"}
        warnings.append("Service registration/unit drifted; inspect instance registration without taking over unknown services")
    version = importlib.metadata.version("orchestra-harness")
    configuration = {"status": "invalid", "candidate_pending": None}
    if state:
        try:
            if cfg is None:
                cfg, setup = load_configuration(state["config"], setup_mode=True)
            else:
                setup = not (cfg.providers or cfg.execution_targets or cfg.aliases)
            configuration["status"] = "setup" if setup else "configured"
            live = Path(state["config"])
            candidate = live.with_name("providers.candidate.yaml")
            service._regular(candidate)
            configuration["candidate_pending"] = candidate.exists() and candidate.read_bytes() != live.read_bytes()
        except (OSError, ValueError):
            warnings.append("Configuration failed loader validation; original retained, repair first")
    if state and cfg is not None and configuration["status"] != "invalid":
        client = client_settings.inspect_claude_settings(cfg, state)
    else:
        client = {"mode": "local", "status": "skipped", "path": None, "reason": "instance_unavailable", "drift": [], "backup": None}
    if client["mode"] == "service-only":
        warnings.append("Service-only mode leaves clients unchanged; server settings are not visitor-machine settings")
    if configuration["status"] == "setup":
        warnings.append("First-setup console started without executable model configuration; configure connections/Role pools before deployment")
    if runtime_version and runtime_version != version:
        warnings.append("Installed package and running process versions differ; reload service code during deployment only after confirming no in-flight native tasks")
    if active_native_sessions:
        warnings.append("Active native sessions exist; do not restart and interrupt tool continuation")
    if active_native_sessions is None:
        warnings.append("Active native-session state unknown; safe restart not established")
    if not state:
        observed["status"] = "unmanaged"
    command = "orchestra deploy --home " + shlex.quote(str(home))
    return {"schema": "orchestra.deployment.v1",
            "instance": {"registered": state is not None, "status": observed["status"],
                         "home": str(home), "url": observed.get("url"),
                         "config": state["config"] if state else None, "version": version,
                         "running_version": runtime_version},
            "configuration": configuration, "client": client,
            "runtime": {"generation_verified": False, "active_native_sessions": active_native_sessions,
                        "restart_safe": active_native_sessions == 0 if active_native_sessions is not None else None},
            "commands": {"deploy_local": command + " --mode local",
                         "deploy_service_only": command + " --mode service-only",
                         "check": "orchestra doctor --home " + shlex.quote(str(home))}, "warnings": warnings}


def preflight(home, *, mode=None):
    """Explicit --check validates candidate/client format without creating an instance or changing files."""
    state = service._state(home)
    errors = []
    if state:
        candidate = Path(state["config"]).with_name("providers.candidate.yaml")
        service._regular(candidate)
        try:
            load_configuration(candidate if candidate.exists() else state["config"], setup_mode=True)
        except (OSError, ValueError):
            errors.append("Configuration failed loader validation; repair runtime configuration or candidate")
        if (mode or client_settings.client_mode(state)) == "local":
            path = client_settings.settings_path(state)
            try:
                service._regular(path)
                if path.exists():
                    client_settings.merged_settings(json.loads(path.read_text()), state)
            except (OSError, ValueError):
                errors.append("Client settings failed format validation; original retained, repair first")
    return {"status": "blocked" if errors else "checked", "errors": errors,
            "generation_verified": False, "changed": False}


def persist(home, *, mode=None, result=None):
    state = service._state(home)
    if state is None:
        return
    metadata = dict(state.get("deployment", {}))
    if mode is not None:
        metadata["mode"] = mode
        metadata["client_settings_path"] = str(client_settings.settings_path(state))
    if result and result.get("backup"):
        metadata["backup"] = result["backup"]
    if metadata != state.get("deployment", {}):
        service._atomic_write(home / "service.json", json.dumps(state | {"deployment": metadata}))


def deploy(home, *, mode=None, config=None, ledger=None, port=0, restart=False):
    state = service._state(home)
    selected_mode = mode or client_settings.client_mode(state or {})
    if state:
        if config is not None or ledger is not None or port:
            raise ValueError("Existing instance configuration/ledger/port remain registered values; migrate explicitly through off / configure")
        running = runtime_snapshot(home)
        running_version = running.get("instance", {}).get("running_version") if running else None
        if running_version and running_version != importlib.metadata.version("orchestra-harness"):
            restart = True
        live = Path(state["config"])
        candidate = live.with_name("providers.candidate.yaml")
        service._regular(candidate)
        load_configuration(candidate if candidate.exists() else live, setup_mode=True)
        # Detect corrupt settings before publish/restart; service-only mode need not read private client files.
        if selected_mode == "local":
            path = client_settings.settings_path(state)
            service._regular(path)
            if path.exists():
                client_settings.merged_settings(json.loads(path.read_text()), state)
        if candidate.exists() and candidate.read_bytes() != live.read_bytes():
            result = service.publish(home)
            restart = False  # publish already restarted; do not interrupt the just-started instance again.
        else:
            result = service.status(home) | {"changed": False}
        if restart and result["running"]:
            result = service.restart(home)
        elif result["status"] != "ready":
            result = service.on(home)
    else:
        if config is not None:
            load_configuration(config, setup_mode=True)
        result = service.on(home, config=config, ledger=ledger, port=port)
    persist(home, mode=selected_mode)
    return result
