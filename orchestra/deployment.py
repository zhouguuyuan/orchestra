"""部署场景和只读诊断；登记与运行配置是唯一真源，不执行模型请求。"""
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
        raise RuntimeError("仍有活动原生会话；重启会中断工具续接。等待会话结束后再部署，不自动重放任务")


def describe(home, *, cfg=None, active_native_sessions=None, runtime_version=None):
    """可由 CLI 或本实例 API 消费；不暴露设置内容、密钥或候选正文。"""
    warnings = []
    try:
        state = service._state(home)
        observed = service.status(home)
    except (OSError, ValueError):
        state = None
        observed = {"status": "unmanaged"}
        warnings.append("服务登记或 unit 已漂移；不会接管未知服务，请核对本实例登记")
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
            warnings.append("配置无法通过载入检查；保留原文件，请先修复配置")
    if state and cfg is not None and configuration["status"] != "invalid":
        client = client_settings.inspect_claude_settings(cfg, state)
    else:
        client = {"mode": "local", "status": "skipped", "path": None, "reason": "instance_unavailable", "drift": [], "backup": None}
    if client["mode"] == "service-only":
        warnings.append("仅服务模式不修改客户端；服务器上的设置不等于访问者电脑的设置")
    if configuration["status"] == "setup":
        warnings.append("首次设置控制台已启动，但尚无可执行模型配置；先配置连接和角色池，再部署")
    if runtime_version and runtime_version != version:
        warnings.append("安装包与运行进程版本不同；部署时需重载服务代码，先确认没有在途原生任务")
    if active_native_sessions:
        warnings.append("存在活动原生会话；不要重启服务，以免中断工具续接")
    if active_native_sessions is None:
        warnings.append("活动原生会话状态未知；未证明可以安全重启")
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
        if running_version and running_version != importlib.metadata.version("orchestra-harness"):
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
    return result
