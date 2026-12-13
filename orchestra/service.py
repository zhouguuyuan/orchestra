"""与当前目录无关的用户级常驻服务入口；只管理自己创建的 unit。"""
from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid
from urllib.request import ProxyHandler, build_opener


def default_home():
    return Path(os.environ.get("ORCHESTRA_HOME") or Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "orchestra").expanduser().absolute()


def gateway_url(explicit=None):
    """只从所选实例登记派生默认端点；绝不猜测旧网关或继承客户端端点。"""
    if explicit is not None:
        return explicit
    state = _state(default_home())
    if state is None:
        raise ValueError("尚未登记 Orchestra 实例；先运行 orchestra on，或显式传入 --gateway-url")
    return f"http://127.0.0.1:{state['port']}"


def configuration_path(explicit=None):
    if explicit is not None:
        return explicit
    state = _state(default_home())
    if state is None:
        raise ValueError("尚未登记 Orchestra 配置；先运行 orchestra on，或显式传入 --config")
    return state["config"]


def ledger_path():
    home = default_home()
    state = _state(home)
    return str(state.get("ledger", home / "ledger.sqlite3") if state else home / "ledger.sqlite3")


def _regular(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("服务状态路径不能包含链接")


def _systemctl(*arguments):
    try:
        return subprocess.run(["systemctl", "--user", *arguments], capture_output=True, text=True, timeout=20)
    except FileNotFoundError:
        raise RuntimeError(NO_USER_MANAGER) from None


NO_USER_MANAGER = ("没有可用的用户级 systemd（容器、WSL、CI 或精简系统常见）；"
                   "改用前台模式 orchestra run --port PORT，并用 orchestra health 检查")


def user_manager():
    """只读探测 systemd --user 是否可达；容器内缺少 systemctl 或 user bus 时返回 False。"""
    try:
        return _systemctl("show-environment").returncode == 0
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def manager_details(state):
    """unit 启用/运行、drop-in 与 linger；全部只读，未知保持 None。"""
    result = {"available": user_manager(), "unit_file_state": None, "active_state": None,
              "drop_ins": [], "linger": None}
    if result["available"] and state:
        observed = _systemctl("show", state["unit"], "-p", "UnitFileState,ActiveState,DropInPaths")
        if observed.returncode == 0:
            values = dict(line.split("=", 1) for line in observed.stdout.splitlines() if "=" in line)
            result["unit_file_state"] = values.get("UnitFileState") or None
            result["active_state"] = values.get("ActiveState") or None
            result["drop_ins"] = values.get("DropInPaths", "").split()
    try:
        observed = subprocess.run(["loginctl", "show-user", getpass.getuser(), "-p", "Linger", "--value"],
                                  capture_output=True, text=True, timeout=10)
        if observed.returncode == 0 and observed.stdout.strip() in {"yes", "no"}:
            result["linger"] = observed.stdout.strip() == "yes"
    except (OSError, subprocess.SubprocessError):
        pass
    return result


def enable_linger():
    """仅在用户显式 --enable-linger 时调用；让未登录时用户服务继续运行。"""
    try:
        result = subprocess.run(["loginctl", "enable-linger", getpass.getuser()],
                                capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("无法执行 loginctl enable-linger；请让管理员运行 sudo loginctl enable-linger "
                           + getpass.getuser()) from None
    if result.returncode:
        raise RuntimeError("loginctl enable-linger 失败（可能需要管理员授权）：" + result.stderr.strip()[:200])


def port_in_use(port):
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def probe_health(port):
    """前台模式与容器健康检查共用；只 GET /healthz。"""
    try:
        with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
            body = json.loads(response.read() or b"{}")
            return response.status == 200 and isinstance(body, dict) and body.get("ok") is True
    except (OSError, ValueError):
        return False


def _quote(value):
    text = str(value)
    if any(ord(c) < 32 for c in text):
        raise ValueError("服务路径不能包含控制字符")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace('$', '$$') + '"'


def _state(home):
    path = home / "service.json"
    _regular(path)
    if not path.exists():
        return None
    if path.stat().st_size > 16 * 1024:
        raise ValueError("服务登记超过预算")
    state = json.loads(path.read_text())
    if (not isinstance(state, dict) or state.get("schema") != "orchestra.service/1"
            or not isinstance(state.get("unit"), str) or not state["unit"].startswith("orchestra-")
            or not state["unit"].endswith(".service") or "/" in state["unit"]
            or type(state.get("port")) is not int or not 1 <= state["port"] <= 65535
            or state.get("home") != str(home)):
        raise ValueError("服务登记无效；不会接管其他服务")
    unit = Path(state.get("unit_path", ""))
    expected = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user" / state["unit"]
    _regular(unit)
    if unit != expected or not unit.is_file() or unit.read_text() != state.get("unit_content"):
        raise ValueError("服务 unit 已漂移；不会覆盖或操作未知服务")
    return state


def status(home):
    state = _state(home)
    if state is None:
        return {"status": "off", "running": False, "home": str(home), "configured": False}
    try:
        observed = _systemctl("is-active", state["unit"])
        active = observed.returncode == 0 and observed.stdout.strip() == "active"
        if observed.returncode and not observed.stdout.strip():
            active = None  # user bus 无法连接，不把缺少输出当作停止证明。
    except RuntimeError:
        active = None  # 没有用户管理器：unit 状态未知，不当作已停止的证明。
    ready = False
    if active:
        try:
            with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{state['port']}/healthz", timeout=2) as response:
                ready = response.status == 200
        except OSError:
            pass
    extra = {} if active else {"port_in_use": port_in_use(state["port"])}
    if active is None:
        extra["service_manager"] = "unavailable"
    return extra | {"status": "ready" if ready else ("unknown" if active is None else "starting" if active else "off"), "running": active,
            "url": f"http://127.0.0.1:{state['port']}", "home": str(home), "unit": state["unit"],
            "config": state["config"], "ledger": state.get("ledger", str(home / "ledger.sqlite3")),
            "configured": None, "provider_status": "not_verified"}


def _unit_content(home, configuration, ledger, port):
    return ("[Unit]\nDescription=Orchestra isolated local service\n[Service]\nType=simple\n"
            f"WorkingDirectory={str(home).replace('%', '%%')}\n"
            f"ExecStart={_quote(sys.executable)} -I -m orchestra.service_runner --setup-mode --config {_quote(configuration)} "
            f"--ledger {_quote(ledger)} --host 127.0.0.1 --port {port}\n"
            "KillMode=control-group\nTimeoutStopSec=10\nUMask=0077\n[Install]\nWantedBy=default.target\n")


def _atomic_write(path, text):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x") as stream:
            temporary.chmod(0o600)
            stream.write(text)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def configure(home, *, config, ledger):
    """显式重绑已停止的自有实例；保持端口、unit 和所有权校验。"""
    from .service_runner import load_configuration

    state = _state(home)
    if state is None:
        raise ValueError("尚未登记实例；先运行 orchestra on")
    if status(home)["running"] is not False:
        raise ValueError("服务仍在运行或状态未知；请先运行 orchestra off，确认停止写入后再迁移配置和账本")
    configuration = Path(config).expanduser().absolute()
    ledger = Path(ledger).expanduser().absolute()
    _regular(configuration)
    _regular(ledger)
    load_configuration(configuration, setup_mode=True)
    if not ledger.is_file():
        raise ValueError("指定账本不存在；请先使用 SQLite backup 迁移，不能隐式重置账本")
    unit = Path(state["unit_path"])
    updated = {**state, "config": str(configuration), "ledger": str(ledger),
               "unit_content": _unit_content(home, configuration, ledger, state["port"])}
    _atomic_write(unit, updated["unit_content"])
    try:
        _atomic_write(home / "service.json", json.dumps(updated))
        result = _systemctl("daemon-reload")
        if result.returncode:
            raise RuntimeError("systemd 重载失败；已恢复原登记")
    except BaseException:
        _atomic_write(unit, state["unit_content"])
        _atomic_write(home / "service.json", json.dumps(state))
        raise
    return status(home) | {"changed": True, "config": str(configuration), "ledger": str(ledger)}


def on(home, *, config=None, port=0, ledger=None):
    _regular(home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    state = _state(home)
    configuration = (Path(config).expanduser().absolute() if config else
                     Path(state["config"]) if state else home / "providers.yaml")
    ledger = (Path(ledger).expanduser().absolute() if ledger else
              Path(state.get("ledger", home / "ledger.sqlite3")) if state else home / "ledger.sqlite3")
    _regular(ledger)
    _regular(configuration)
    if not configuration.exists():
        if config:
            raise ValueError("指定配置不存在；不会改用或复制生产配置")
        with configuration.open("x") as stream:
            stream.write("settings:\n  env_file: ''\nproviders: {}\nmodel_aliases: {}\n")
        configuration.chmod(0o600)
    if state is None:
        if not user_manager():
            raise RuntimeError(NO_USER_MANAGER)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))
            selected_port = listener.getsockname()[1]
        units = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user"
        _regular(units)
        units.mkdir(parents=True, exist_ok=True)
        name = "orchestra-" + uuid.uuid4().hex[:16] + ".service"
        unit = units / name
        text = _unit_content(home, configuration, ledger, selected_port)
        with unit.open("x") as stream:
            stream.write(text)
        state = {"schema": "orchestra.service/1", "home": str(home), "unit": name,
                 "unit_path": str(unit), "port": selected_port, "config": str(configuration),
                 "ledger": str(ledger), "unit_content": text}
        path = home / "service.json"
        with path.open("x") as stream:
            json.dump(state, stream)
        path.chmod(0o600)
    elif (state["config"] != str(configuration)
          or state.get("ledger", str(home / "ledger.sqlite3")) != str(ledger)):
        raise ValueError("已有服务使用不同配置或账本；保留原登记，不隐式切换")
    unit = Path(state["unit_path"])
    _regular(unit)
    if not unit.is_file() or unit.read_text() != state["unit_content"]:
        raise ValueError("服务 unit 已漂移；不会覆盖或启动未知服务")
    if status(home)["status"] == "ready":
        return status(home) | {"changed": False}
    for arguments in (("daemon-reload",), ("enable", "--now", state["unit"])):
        result = _systemctl(*arguments)
        if result.returncode:
            raise RuntimeError("用户级 systemd 操作失败；检查 systemctl --user status " + state["unit"])
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        observed = status(home)
        if observed["status"] == "ready":
            return observed | {"changed": True}
        time.sleep(0.15)
    raise RuntimeError("服务未通过本机健康检查；保留日志，使用 journalctl --user -u " + state["unit"])


def off(home):
    state = _state(home)
    if state is None:
        return status(home) | {"changed": False}
    unit = Path(state["unit_path"])
    _regular(unit)
    if not unit.is_file() or unit.read_text() != state["unit_content"]:
        raise ValueError("服务 unit 已漂移；不会操作其他服务")
    result = _systemctl("disable", "--now", state["unit"])
    if result.returncode:
        raise RuntimeError("服务停止未确认；检查 systemctl --user status " + state["unit"])
    observed = status(home)
    if observed["running"] is not False:
        raise RuntimeError("服务仍在运行或停止状态未知；不能把请求已发送当作停止成功")
    return observed | {"changed": True}


def restart(home):
    state = _state(home)
    if state is None:
        raise ValueError("尚未登记 Orchestra 实例；先运行 orchestra on")
    from .deployment import ensure_restart_safe

    ensure_restart_safe(home)
    result = _systemctl("restart", state["unit"])
    if result.returncode:
        raise RuntimeError("服务重启失败；检查 systemctl --user status " + state["unit"])
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        observed = status(home)
        if observed["status"] == "ready":
            return observed
        time.sleep(0.15)
    raise RuntimeError("服务重启后未就绪；检查 journalctl --user -u " + state["unit"])


def publish(home):
    """校验并发布本实例候选；保存回滚配置，不调用模型或刷新账号。"""
    from .model_management import ModelConfigError, candidate_lock, _validate_candidate_with_loader

    state = _state(home)
    if state is None:
        raise ValueError("尚未登记 Orchestra 实例")
    live = Path(state["config"])
    if live.parent != home:
        raise ValueError("发布只管理实例自有配置；先用 orchestra configure 完成独立迁移")
    candidate = live.with_name("providers.candidate.yaml")
    _regular(candidate)
    _regular(live)
    with candidate_lock(candidate):
        text = candidate.read_text()
        original = live.read_text()
        if text == original:
            return status(home) | {"changed": False}
        temporary = home / ("validate-" + uuid.uuid4().hex + ".yaml")
        try:
            _atomic_write(temporary, text)
            _validate_candidate_with_loader(temporary)
        except ModelConfigError as exc:
            raise ValueError(exc.detail) from None
        finally:
            temporary.unlink(missing_ok=True)
        backups = home / "backups"
        _regular(backups)
        backups.mkdir(mode=0o700, exist_ok=True)
        backup = backups / ("providers-" + uuid.uuid4().hex + ".yaml")
        _atomic_write(backup, original)
        was_running = status(home)["running"]
        if was_running:
            from .deployment import ensure_restart_safe

            ensure_restart_safe(home)
        _atomic_write(live, text)
        try:
            result = restart(home) if was_running else status(home)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            _atomic_write(live, original)
            raise RuntimeError("发布重启未通过，配置已回滚；运行 orchestra restart 并检查日志，未自动重试") from None
    return result | {"changed": True, "backup": str(backup)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Orchestra 常驻服务；部署就绪后自动绑定 Claude Code，不接管既有网关")
    parser.add_argument("action", choices=("on", "off", "status", "url", "restart", "configure", "publish", "deploy", "doctor", "run", "health", "uninstall"))
    parser.add_argument("--home", type=Path, default=default_home())
    parser.add_argument("--config", type=Path)
    parser.add_argument("--ledger", type=Path, help="显式复用既有账本；不复制或重置额度数据")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-client-settings", action="store_true", help="只部署服务，不更新本机 Claude Code 接入设置")
    parser.add_argument("--mode", choices=("local", "service-only"), help="deploy：持久保存本机接入或仅服务模式；SSH 首次部署默认仅服务")
    parser.add_argument("--check", action="store_true", help="deploy：只读检查，不创建目录、发布、重启或修改设置")
    parser.add_argument("--restart", action="store_true", help="deploy：重载已升级的服务代码；存在活动原生会话时拒绝")
    parser.add_argument('--enable-linger', action='store_true', help='显式允许注销后常驻，仅与 deploy/on 同用')
    args = parser.parse_args(argv)
    home = args.home.expanduser().absolute()
    try:
        if args.enable_linger and args.action not in {'deploy', 'on'}:
            raise ValueError('--enable-linger 仅用于 deploy/on')
        if args.action == 'health':
            state = _state(home)
            port = args.port or (state['port'] if state else 0)
            healthy = 1 <= port <= 65535 and probe_health(port)
            print(json.dumps({'status': 'healthy' if healthy else 'unhealthy', 'port': port, 'generation_verified': False}))
            return 0 if healthy else 1
        if args.action == 'run':
            state = _state(home)
            configuration = args.config or (Path(state['config']) if state else home / 'providers.yaml')
            ledger = args.ledger or (Path(state.get('ledger', home / 'ledger.sqlite3')) if state else home / 'ledger.sqlite3')
            port = args.port or (state['port'] if state else 0)
            if not 1 <= port <= 65535:
                raise ValueError('前台运行需显式 --port 1–65535（或使用已登记端口）')
            if state and status(home)['running'] is not False:
                raise ValueError('已登记服务正在运行或状态未知；先确认 off，避免并发写入同一账本')
            from .service_runner import main as run_service
            return run_service(['--config', str(configuration), '--ledger', str(ledger), '--port', str(port), '--setup-mode'])
        if args.action == "doctor" or (args.action == "deploy" and args.check):
            from .deployment import describe, runtime_snapshot

            running = runtime_snapshot(home)
            runtime = running.get("runtime", {}) if running else {}
            result = describe(home, active_native_sessions=runtime.get("active_native_sessions"),
                              runtime_version=running.get("instance", {}).get("running_version") if running else None)
            if args.mode:
                result["requested_mode"] = args.mode
            if args.check:
                from .deployment import preflight

                result["preflight"] = preflight(home, mode=args.mode)
            print(json.dumps(result, ensure_ascii=False))
            return 2 if result.get("preflight", {}).get("status") == "blocked" else 0
        _regular(home)
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = home / "service.lock"
        _regular(lock)
        with lock.open("a+") as stream:
            os.chmod(lock, 0o600)
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action == "url":
                state = _state(home)
                if state is None:
                    raise ValueError("尚未登记 Orchestra 实例；先运行 orchestra on")
                print(f"http://127.0.0.1:{state['port']}")
                return 0
            if args.action == "deploy":
                from .deployment import deploy

                result = deploy(home, mode="service-only" if args.no_client_settings else args.mode, config=args.config, port=args.port,
                                ledger=args.ledger, restart=args.restart)
            elif args.action == "on":
                result = on(home, config=args.config, port=args.port, ledger=args.ledger)
            elif args.action == "uninstall":
                state = _state(home)
                if state is None:
                    result = {'status': 'uninstalled', 'changed': False, 'data_preserved': True}
                else:
                    from .deployment import ensure_restart_safe
                    from .client_settings import settings_path
                    path = settings_path(state)
                    if path.is_file():
                        settings = json.loads(path.read_text())
                        if settings.get('env', {}).get('ANTHROPIC_BASE_URL') == f"http://127.0.0.1:{state['port']}":
                            raise ValueError('客户端仍指向本实例；先按 doctor 的私有设置备份撤销接入字段，保留之后新增的 hooks/权限，再卸载')
                    ensure_restart_safe(home)
                    off(home)
                    Path(state['unit_path']).unlink()
                    reloaded = _systemctl('daemon-reload')
                    if reloaded.returncode:
                        raise RuntimeError('unit 已移除但 daemon-reload 失败；保留登记便于恢复')
                    (home / 'service.json').unlink()
                    result = {'status': 'uninstalled', 'changed': True, 'data_preserved': True, 'home': str(home)}
            elif args.action == "off":
                result = off(home)
            elif args.action == "restart":
                result = restart(home)
            elif args.action == "configure":
                if args.config is None or args.ledger is None:
                    raise ValueError("configure 需要显式 --config 和 --ledger")
                result = configure(home, config=args.config, ledger=args.ledger)
            elif args.action == "publish":
                result = publish(home)
            else:
                result = status(home)
            if args.action in {"on", "restart", "publish", "deploy"}:
                from .deployment import persist

                if args.no_client_settings:
                    persist(home, mode="service-only")
                else:
                    from .client_settings import client_mode

                    state = _state(home)
                    if state and not state.get("deployment", {}).get("mode"):
                        persist(home, mode=client_mode(state))
            if args.action in {"on", "restart", "publish", "deploy"} and not args.no_client_settings:
                if result["status"] == "ready":
                    from .client_settings import sync_claude_settings

                    try:
                        result["client_settings"] = sync_claude_settings(home, _state(home))
                        persist(home, result=result["client_settings"])
                    except (OSError, ValueError) as exc:
                        raise RuntimeError("服务已就绪，但 Claude Code 设置同步失败：" + str(exc)) from None
                else:
                    result["client_settings"] = {"status": "skipped", "reason": "service_not_ready", "changed": False}
        if args.enable_linger:
            enable_linger()
            result['linger_enabled'] = True
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "error", "error": str(exc), "home": str(home)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
