"""Directory-independent user-service entry point; manage only owned units."""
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


def gateway_url(explicit=None):
    """Derive default endpoints only from selected instance registration, never guessed legacy gateways or inherited client endpoints."""
    if explicit is not None:
        return explicit
    state = _state(default_home())
    if state is None:
        raise ValueError("No Orchestra instance registered; run orchestra on first or supply explicit --gateway-url")
    return f"http://127.0.0.1:{state['port']}"


def configuration_path(explicit=None):
    if explicit is not None:
        return explicit
    state = _state(default_home())
    if state is None:
        raise ValueError("No Orchestra configuration registered; run orchestra on first or supply explicit --config")
    return state["config"]


def ledger_path():
    home = default_home()
    state = _state(home)
    return str(state.get("ledger", home / "ledger.sqlite3") if state else home / "ledger.sqlite3")


def _regular(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("Service state paths must not contain links")


def _systemctl(*arguments):
    return subprocess.run(["systemctl", "--user", *arguments], capture_output=True, text=True, timeout=20)


def _quote(value):
    text = str(value)
    if any(ord(c) < 32 for c in text):
        raise ValueError("Service paths must not contain control characters")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _state(home):
    path = home / "service.json"
    _regular(path)
    if not path.exists():
        return None
    if path.stat().st_size > 16 * 1024:
        raise ValueError("Service registration exceeds budget")
    state = json.loads(path.read_text())
    if (not isinstance(state, dict) or state.get("schema") != "orchestra.service/1"
            or not isinstance(state.get("unit"), str) or not state["unit"].startswith("orchestra-")
            or not state["unit"].endswith(".service") or "/" in state["unit"]
            or type(state.get("port")) is not int or not 1 <= state["port"] <= 65535
            or state.get("home") != str(home)):
        raise ValueError("Invalid service registration; other services will not be adopted")
    unit = Path(state.get("unit_path", ""))
    expected = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user" / state["unit"]
    _regular(unit)
    if unit != expected or not unit.is_file() or unit.read_text() != state.get("unit_content"):
        raise ValueError("Service unit drifted; unknown services will not be overwritten or controlled")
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
    """Explicitly rebind a stopped owned instance while preserving port/unit/ownership checks."""
    from .service_runner import load_configuration

    state = _state(home)
    if state is None:
        raise ValueError("No instance registered; run orchestra on first")
    if status(home)["running"]:
        raise ValueError("Run orchestra off first; stop writes before migrating configuration and ledger")
    configuration = Path(config).expanduser().absolute()
    ledger = Path(ledger).expanduser().absolute()
    _regular(configuration)
    _regular(ledger)
    load_configuration(configuration, setup_mode=True)
    if not ledger.is_file():
        raise ValueError("Selected ledger does not exist; migrate with SQLite backup first, never implicitly reset the ledger")
    unit = Path(state["unit_path"])
    updated = {**state, "config": str(configuration), "ledger": str(ledger),
               "unit_content": _unit_content(home, configuration, ledger, state["port"])}
    _atomic_write(unit, updated["unit_content"])
    try:
        _atomic_write(home / "service.json", json.dumps(updated))
        result = _systemctl("daemon-reload")
        if result.returncode:
            raise RuntimeError("systemd reload failed; original registration restored")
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
            raise ValueError("Selected configuration does not exist; production configuration will not be substituted or copied")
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
        raise ValueError("Existing service uses another configuration/ledger; registration retained without implicit switching")
    unit = Path(state["unit_path"])
    _regular(unit)
    if not unit.is_file() or unit.read_text() != state["unit_content"]:
        raise ValueError("Service unit drifted; unknown services will not be overwritten or started")
    if status(home)["status"] == "ready":
        return status(home) | {"changed": False}
    for arguments in (("daemon-reload",), ("enable", "--now", state["unit"])):
        result = _systemctl(*arguments)
        if result.returncode:
            raise RuntimeError("User systemd operation failed; inspect systemctl --user status " + state["unit"])
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        observed = status(home)
        if observed["status"] == "ready":
            return observed | {"changed": True}
        time.sleep(0.15)
    raise RuntimeError("Service failed local health checks; retain logs and inspect journalctl --user -u " + state["unit"])


def off(home):
    state = _state(home)
    if state is None:
        return status(home) | {"changed": False}
    unit = Path(state["unit_path"])
    _regular(unit)
    if not unit.is_file() or unit.read_text() != state["unit_content"]:
        raise ValueError("Service unit drifted; other services will not be controlled")
    result = _systemctl("disable", "--now", state["unit"])
    if result.returncode:
        raise RuntimeError("Service stop unconfirmed; inspect systemctl --user status " + state["unit"])
    observed = status(home)
    if observed["running"]:
        raise RuntimeError("Service is still running; sending a stop request is not confirmed termination")
    return observed | {"changed": True}


def restart(home):
    state = _state(home)
    if state is None:
        raise ValueError("No Orchestra instance registered; run orchestra on first")
    from .deployment import ensure_restart_safe

    ensure_restart_safe(home)
    result = _systemctl("restart", state["unit"])
    if result.returncode:
        raise RuntimeError("Service restart failed; inspect systemctl --user status " + state["unit"])
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        observed = status(home)
        if observed["status"] == "ready":
            return observed
        time.sleep(0.15)
    raise RuntimeError("Service not ready after restart; inspect journalctl --user -u " + state["unit"])


def publish(home):
    """Validate/publish this instance’s candidate with rollback configuration, without model calls or account refresh."""
    from .model_management import ModelConfigError, candidate_lock, _validate_candidate_with_loader

    state = _state(home)
    if state is None:
        raise ValueError("No Orchestra instance registered")
    live = Path(state["config"])
    if live.parent != home:
        raise ValueError("Publishing manages owned instance configuration only; first complete independent migration with orchestra configure")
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
            raise RuntimeError("Publish restart failed and configuration rolled back; run orchestra restart and inspect logs, no automatic retry") from None
    return result | {"changed": True, "backup": str(backup)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Orchestra user service; bind Claude Code after readiness without taking over existing gateways")
    parser.add_argument("action", choices=("on", "off", "status", "url", "restart", "configure", "publish", "deploy", "doctor"))
    parser.add_argument("--home", type=Path, default=default_home())
    parser.add_argument("--config", type=Path)
    parser.add_argument("--ledger", type=Path, help="Explicitly reuse an existing ledger without copying/resetting quota data")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-client-settings", action="store_true", help="Deploy service only, without updating local Claude Code settings")
    parser.add_argument("--mode", choices=("local", "service-only"), help="deploy: persist local/service-only mode; initial SSH deployment defaults to service-only")
    parser.add_argument("--check", action="store_true", help="deploy: read-only inspection, without directories, publication, restart or settings changes")
    parser.add_argument("--restart", action="store_true", help="deploy: reload upgraded service code; reject while native sessions are active")
    args = parser.parse_args(argv)
    home = args.home.expanduser().absolute()
    try:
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
                    raise ValueError("No Orchestra instance registered; run orchestra on first")
                print(f"http://127.0.0.1:{state['port']}")
                return 0
            if args.action == "deploy":
                from .deployment import deploy

                result = deploy(home, mode="service-only" if args.no_client_settings else args.mode, config=args.config, port=args.port,
                                ledger=args.ledger, restart=args.restart)
            elif args.action == "on":
                result = on(home, config=args.config, port=args.port, ledger=args.ledger)
            elif args.action == "off":
                result = off(home)
            elif args.action == "restart":
                result = restart(home)
            elif args.action == "configure":
                if args.config is None or args.ledger is None:
                    raise ValueError("configure requires explicit --config and --ledger")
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
                        raise RuntimeError("Service ready, but Claude Code settings synchronization failed:" + str(exc)) from None
                else:
                    result["client_settings"] = {"status": "skipped", "reason": "service_not_ready", "changed": False}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "error", "error": str(exc), "home": str(home)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
