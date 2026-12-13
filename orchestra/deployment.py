"""部署场景和只读诊断；登记与运行配置是唯一真源，不执行模型请求。"""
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
        raise RuntimeError("仍有活动原生会话；重启会中断工具续接。等待会话结束后再部署，不自动重放任务")


def describe(home, *, cfg=None, active_native_sessions=None, runtime_version=None, runtime_url=None):
    """可由 CLI 或本实例 API 消费；不暴露设置内容、密钥或候选正文。"""
    warnings = []
    try:
        state = service._state(home)
        observed = service.status(home)
    except (OSError, ValueError):
        state = None
        observed = {"status": "unmanaged"}
        warnings.append("服务登记或 unit 已漂移；不会接管未知服务，请核对本实例登记")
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
            warnings.append("配置无法通过载入检查；保留原文件，请先修复配置")
    if not state and cfg is not None:
        configuration['status'] = 'setup' if not (cfg.providers or cfg.execution_targets or cfg.aliases) else 'configured'
    if state and cfg is not None and configuration["status"] != "invalid":
        client = client_settings.inspect_claude_settings(cfg, state)
    else:
        client = {"mode": "local", "status": "skipped", "path": None, "reason": "instance_unavailable", "drift": [], "backup": None}
    if client["mode"] == "service-only":
        warnings.append("仅服务模式不修改客户端；服务器上的设置不等于访问者电脑的设置")
    if configuration["status"] == "setup":
        warnings.append("首次设置控制台已启动，但尚无可执行模型配置；先配置连接和角色池，再部署")
    manager = service.manager_details(state) if state is not None else {"available": service.user_manager()}
    if not manager["available"]:
        warnings.append("没有可用的用户级 systemd；不会创建常驻 unit。容器/WSL/CI 请用 orchestra run 前台运行，"
                        "用 orchestra health 做健康检查")
    elif state and manager.get("unit_file_state") not in {None, "enabled"}:
        warnings.append("自有 unit 未启用，重启或登录后不会自动运行；执行 orchestra on 恢复")
    if state and os.environ.get("SSH_CONNECTION") and manager.get("linger") is False:
        warnings.append("当前用户未启用 linger，SSH 登出后用户服务会停止；确需常驻时显式运行 "
                        "orchestra deploy --enable-linger")
    if state and observed.get("status") == "off" and observed.get("port_in_use"):
        warnings.append(f"登记端口 {state['port']} 已被其他进程占用（可能是前台 orchestra run 或别的程序）；"
                        "先确认占用者再 orchestra on，不会改用其他端口")
    if state and observed.get("status") == "starting":
        warnings.append("unit 已运行但健康检查未通过；查看 journalctl --user -u " + state["unit"])
    if state:
        for path in missing_env_files(state):
            warnings.append(f"配置依赖的环境文件缺失：{path}；通常由 CPA 等上游服务在登录后生成，"
                            "先启动该上游（unit 的 ExecStartPre 会等待它），再 orchestra restart")
    if runtime_version and runtime_version != version:
        warnings.append("安装包与运行进程版本不同；部署时需重载服务代码，先确认没有在途原生任务")
    if active_native_sessions:
        warnings.append("存在活动原生会话；不要重启服务，以免中断工具续接")
    if active_native_sessions is None:
        warnings.append("活动原生会话状态未知；未证明可以安全重启")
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
    """显式 --check 校验候选和客户端格式；不创建实例或修改文件。"""
    state = service._state(home)
    errors = []
    if state:
        candidate = Path(state["config"]).with_name("providers.candidate.yaml")
        service._regular(candidate)
        try:
            load_configuration(candidate if candidate.exists() else state["config"], setup_mode=True)
        except (OSError, ValueError):
            errors.append("配置无法通过载入检查；请修复运行配置或候选")
        if (mode or client_settings.client_mode(state)) == "local":
            path = client_settings.settings_path(state)
            try:
                service._regular(path)
                if path.exists():
                    client_settings.merged_settings(json.loads(path.read_text()), state)
            except (OSError, ValueError):
                errors.append("客户端设置无法通过格式检查；保留原文件，请先修复")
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
            raise ValueError("已有实例的配置、账本和端口保持登记值；迁移请先 off / configure")
        running = runtime_snapshot(home)
        running_version = running.get("instance", {}).get("running_version") if running else None
        if running_version and running_version != install_source()["build"]:
            restart = True
        live = Path(state["config"])
        candidate = live.with_name("providers.candidate.yaml")
        service._regular(candidate)
        load_configuration(candidate if candidate.exists() else live, setup_mode=True)
        # 在发布/重启之前识别损坏设置；只服务模式无需读取私人客户端文件。
        if selected_mode == "local":
            path = client_settings.settings_path(state)
            service._regular(path)
            if path.exists():
                client_settings.merged_settings(json.loads(path.read_text()), state)
        if candidate.exists() and candidate.read_bytes() != live.read_bytes():
            result = service.publish(home)
            restart = False  # publish 已经重启；不能再次中断刚启动的实例。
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
