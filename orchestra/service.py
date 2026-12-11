"""与当前目录无关的用户级常驻服务入口；只管理自己创建的 unit。"""
from __future__ import annotations

import argparse
import fcntl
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


def _regular(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("服务状态路径不能包含链接")


def _systemctl(*arguments):
    return subprocess.run(["systemctl", "--user", *arguments], capture_output=True, text=True, timeout=20)


def _quote(value):
    text = str(value)
    if any(ord(c) < 32 for c in text):
        raise ValueError("服务路径不能包含控制字符")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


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
    observed = _systemctl("is-active", state["unit"])
    active = observed.returncode == 0 and observed.stdout.strip() == "active"
    ready = False
    if active:
        try:
            with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{state['port']}/healthz", timeout=2) as response:
                ready = response.status == 200
        except OSError:
            pass
    return {"status": "ready" if ready else ("starting" if active else "off"), "running": active,
            "url": f"http://127.0.0.1:{state['port']}", "home": str(home), "unit": state["unit"],
            "configured": False, "provider_status": "not_verified"}


def on(home, *, config=None, port=0):
    _regular(home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    state = _state(home)
    if state is not None and status(home)["status"] == "ready":
        return status(home) | {"changed": False}
    configuration = (Path(config).expanduser().absolute() if config else
                     Path(state["config"]) if state else home / "providers.yaml")
    _regular(configuration)
    if not configuration.exists():
        if config:
            raise ValueError("指定配置不存在；不会改用或复制生产配置")
        with configuration.open("x") as stream:
            stream.write("settings:\n  env_file: ''\nproviders: {}\nmodel_aliases: {}\n")
        configuration.chmod(0o600)
    if state is None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))
            selected_port = listener.getsockname()[1]
        units = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user"
        _regular(units)
        units.mkdir(parents=True, exist_ok=True)
        name = "orchestra-" + uuid.uuid4().hex[:16] + ".service"
        unit = units / name
        text = ("[Unit]\nDescription=Orchestra isolated local service\n[Service]\nType=simple\n"
                f"WorkingDirectory={str(home).replace('%', '%%')}\n"
                f"ExecStart={_quote(sys.executable)} -I -m orchestra.service_runner --setup-mode --config {_quote(configuration)} "
                f"--ledger {_quote(home / 'ledger.sqlite3')} --host 127.0.0.1 --port {selected_port}\n"
                "KillMode=control-group\nTimeoutStopSec=10\nUMask=0077\n[Install]\nWantedBy=default.target\n")
        with unit.open("x") as stream:
            stream.write(text)
        state = {"schema": "orchestra.service/1", "home": str(home), "unit": name,
                 "unit_path": str(unit), "port": selected_port, "config": str(configuration), "unit_content": text}
        path = home / "service.json"
        with path.open("x") as stream:
            json.dump(state, stream)
        path.chmod(0o600)
    elif state["config"] != str(configuration):
        raise ValueError("已有服务使用不同配置；先明确停止并保留原登记，不隐式切换配置")
    unit = Path(state["unit_path"])
    _regular(unit)
    if not unit.is_file() or unit.read_text() != state["unit_content"]:
        raise ValueError("服务 unit 已漂移；不会覆盖或启动未知服务")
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
    if observed["running"]:
        raise RuntimeError("服务仍在运行；不能把请求已发送当作停止成功")
    return observed | {"changed": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Orchestra 常驻服务；不改客户端设置，不接管既有网关")
    parser.add_argument("action", choices=("on", "off", "status"))
    parser.add_argument("--home", type=Path, default=default_home())
    parser.add_argument("--config", type=Path)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)
    home = args.home.expanduser().absolute()
    try:
        _regular(home)
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = home / "service.lock"
        _regular(lock)
        with lock.open("a+") as stream:
            os.chmod(lock, 0o600)
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = on(home, config=args.config, port=args.port) if args.action == "on" else (off(home) if args.action == "off" else status(home))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "error", "error": str(exc), "home": str(home)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
