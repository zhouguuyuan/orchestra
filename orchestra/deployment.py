"""Deployment scenarios/read-only diagnostics; registration/runtime config are sole truth, without model requests."""
from __future__ import annotations

import getpass
import importlib.metadata
import json
import os
import shlex
import socket
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from . import client_settings, service
from .service_runner import load_configuration


def install_source():
    """按 PEP 610 direct_url.json 识别安装方式；构建标识用于发现同版本号的代码差异。"""
    dist = importlib.metadata.distribution("orchestra-harness")
    info = {"version": dist.version, "kind": "index", "url": None, "commit": None}
    try:
        raw = json.loads(dist.read_text("direct_url.json") or "null")
    except ValueError:
        raw = None
    if isinstance(raw, dict) and isinstance(raw.get("url"), str):
        info["url"] = raw["url"]
        if isinstance(raw.get("vcs_info"), dict):
            info["kind"], info["commit"] = "git", raw["vcs_info"].get("commit_id")
        elif isinstance(raw.get("dir_info"), dict):
            info["kind"] = "editable" if raw["dir_info"].get("editable") else "local"
        elif isinstance(raw.get("archive_info"), dict):
            info["kind"] = "wheel" if raw["url"].endswith(".whl") else "archive"
    if info["commit"]:
        info["build"] = f"{dist.version} · git {info['commit'][:12]}"
    else:
        info["build"] = dist.version
    return info


def install_command(source):
    """生成同一安装方式的重装命令；源码可编辑安装由检出目录自身管理，返回 None。"""
    url = source.get("url") or ""
    if source.get("kind") == "git" and url:
        ref = source.get("commit")
        return "uv tool install --force " + shlex.quote("git+" + url + ("@" + ref if ref else ""))
    if source.get("kind") in {"local", "wheel", "archive"} and url.startswith("file://"):
        reinstall = " --reinstall" if source["kind"] == "local" else ""
        return f"uv tool install --force{reinstall} " + shlex.quote(unquote(urlparse(url).path))
    return None


def record_install(home):
    """部署成功后记录运行中的安装来源；变化时保留上一版本供回滚。"""
    state = service._state(home)
    if state is None:
        return
    current = {key: value for key, value in install_source().items() if key != "build"}
    metadata = dict(state.get("deployment", {}))
    if metadata.get("installed") != current:
        if metadata.get("installed"):
            metadata["previous_install"] = metadata["installed"]
        metadata["installed"] = current
        service._atomic_write(home / "service.json", json.dumps(state | {"deployment": metadata}))


def system_commands(home, state):
    """只生成命令文本，不执行；端口与目录全部来自本实例登记。"""
    flag = " --home " + shlex.quote(str(home))
    source = install_source()
    commands = {"restart": "orchestra restart" + flag, "uninstall": "orchestra uninstall" + flag,
                "health": "orchestra health" + flag, "foreground": "orchestra run" + flag}
    upgrade = install_command({**source, "commit": None}) if source["kind"] == "git" else install_command(source)
    if source["kind"] == "local" and source.get("url"):
        upgrade = "git -C " + shlex.quote(unquote(urlparse(source["url"]).path)) + " pull --ff-only && " + upgrade
    if upgrade:
        commands["upgrade"] = upgrade + " && orchestra deploy --restart" + flag
    previous = (state or {}).get("deployment", {}).get("previous_install")
    rollback = install_command(previous) if previous else None
    if rollback:
        commands["rollback"] = rollback + " && orchestra deploy --restart" + flag
    if state:
        port = state["port"]
        host = socket.gethostname()
        commands["ssh_tunnel"] = f"ssh -N -L {port}:127.0.0.1:{port} {getpass.getuser()}@{host}"
        commands["remote_client"] = (f"ANTHROPIC_BASE_URL=http://127.0.0.1:{port} ANTHROPIC_AUTH_TOKEN=local-gateway "
                                     "ANTHROPIC_API_KEY= ANTHROPIC_MODEL=agentos-superior "
                                     "CLAUDE_CODE_SUBAGENT_MODEL=agentos-subordinate claude")
        commands["linger"] = "orchestra deploy --enable-linger" + flag
    return commands


def missing_env_files(state):
    """ExecStartPre/上游（如 CPA）生成的 env 文件缺失会让载入失败；只报路径，不读内容。"""
    import yaml

    try:
        raw = yaml.safe_load(Path(state["config"]).read_text()) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return []
    settings = raw.get("settings") if isinstance(raw, dict) else None
    if not isinstance(settings, dict):
        return []
    files = settings.get("env_files") if isinstance(settings.get("env_files"), list) else [settings.get("env_file")]
    return [str(item) for item in files
            if isinstance(item, str) and item and not Path(os.path.expandvars(item)).expanduser().is_file()]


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


def describe(home, *, cfg=None, active_native_sessions=None, runtime_version=None, runtime_url=None):
    """Consumed by CLI or this instance API without exposing settings, keys or candidate bodies."""
    warnings = []
    try:
        state = service._state(home)
        observed = service.status(home)
    except (OSError, ValueError):
        state = None
        observed = {"status": "unmanaged"}
        warnings.append("Service registration/unit drifted; inspect instance registration without taking over unknown services")
    source = install_source()
    version = source["build"]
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
    if not state and cfg is not None:
        configuration['status'] = 'setup' if not (cfg.providers or cfg.execution_targets or cfg.aliases) else 'configured'
    if state and cfg is not None and configuration["status"] != "invalid":
        client = client_settings.inspect_claude_settings(cfg, state)
    else:
        client = {"mode": "local", "status": "skipped", "path": None, "reason": "instance_unavailable", "drift": [], "backup": None}
    if client["mode"] == "service-only":
        warnings.append("Service-only mode leaves clients unchanged; server settings are not visitor-machine settings")
    if configuration["status"] == "setup":
        warnings.append("First-setup console started without executable model configuration; configure connections/Role pools before deployment")
    manager = service.manager_details(state) if state is not None else {"available": service.user_manager()}
    if not manager["available"]:
        warnings.append("No user systemd available; no persistent unit will be created. In containers, WSL or CI use orchestra run in the foreground and "
                        "orchestra health to check readiness")
    elif state and manager.get("unit_file_state") not in {None, "enabled"}:
        warnings.append("The owned unit is disabled and will not start on reboot or login; run orchestra on")
    if state and os.environ.get("SSH_CONNECTION") and manager.get("linger") is False:
        warnings.append("Linger is disabled; the user service will stop on SSH logout. To persist explicitly run "
                        "orchestra deploy --enable-linger")
    if state and observed.get("status") == "off" and observed.get("port_in_use"):
        warnings.append(f"Registered port {state['port']} is in use by another process, possibly orchestra run. "
                        "Check its owner before orchestra on; the port will not change automatically")
    if state and observed.get("status") == "starting":
        warnings.append("The unit is running but the health check failed; see journalctl --user -u " + state["unit"])
    if state:
        for path in missing_env_files(state):
            warnings.append(f"Required environment file missing: {path}. It is normally generated by CPA or another upstream after login. "
                            "Start the upstream first (ExecStartPre waits for it), then run orchestra restart")
    if runtime_version and runtime_version != version:
        warnings.append("Installed package and running process versions differ; reload service code during deployment only after confirming no in-flight native tasks")
    if active_native_sessions:
        warnings.append("Active native sessions exist; do not restart and interrupt tool continuation")
    if active_native_sessions is None:
        warnings.append("Active native-session state unknown; safe restart not established")
    if not state:
        observed['status'] = 'foreground' if runtime_url else 'unmanaged'
        if runtime_url:
            observed['url'] = runtime_url
    commands = system_commands(home, state)
    if not state and runtime_url:
        port = urlparse(runtime_url).port or 80
        flag = ' --home ' + shlex.quote(str(home))
        commands['health'] = f'orchestra health --port {port}' + flag
        commands['foreground'] = f'orchestra run --port {port}' + flag
        commands['ssh_tunnel'] = f'ssh -N -L {port}:127.0.0.1:{port} {getpass.getuser()}@{socket.gethostname()}'
    command = "orchestra deploy --home " + shlex.quote(str(home))
    return {"schema": "orchestra.deployment.v1",
            "instance": {"registered": state is not None, "status": observed["status"],
                         "home": str(home), "url": observed.get("url"),
                         "config": state["config"] if state else getattr(cfg, 'source_path', None), "version": version,
                         "running_version": runtime_version,
                         "listen": f"127.0.0.1:{state['port']}" if state else urlparse(runtime_url).netloc if runtime_url else None, "exposure": "loopback",
                         "install": {key: source[key] for key in ("kind", "commit")}},
            "system": {"service_manager": manager, "unit": state["unit"] if state else None,
                       "mode": client["mode"]},
            "configuration": configuration, "client": client,
            "runtime": {"generation_verified": False, "active_native_sessions": active_native_sessions,
                        "restart_safe": active_native_sessions == 0 if active_native_sessions is not None else None},
            "commands": {"deploy_local": command + " --mode local",
                         "deploy_service_only": command + " --mode service-only",
                         "check": "orchestra doctor --home " + shlex.quote(str(home)),
                         **commands}, "warnings": warnings}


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
        # 首份备份才是部署前的原始设置；卸载据此恢复被覆盖的字段。
        metadata.setdefault("original_backup", result["backup"])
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
        if running_version and running_version != install_source()["build"]:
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
    if result.get("status") == "ready":
        record_install(home)
    return result
