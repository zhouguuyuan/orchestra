"""Test fixtures: fake upstreams running as real processes.

E2E must use real HTTP rather than in-memory upstream mocks; otherwise pre-first-byte failover,
429 header parsing and SSE usage settlement are not exercised where they can actually fail.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def registered_service(tmp_path, monkeypatch):
    """Default endpoint tests consume only this test’s registration, never host services or a legacy gateway."""
    import json

    home = tmp_path / "orchestra-instance"
    config = tmp_path / "xdg-config"
    monkeypatch.setenv("ORCHESTRA_HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    home.mkdir()
    unit = config / "systemd/user/orchestra-test.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\nExecStart=/synthetic/orchestra\n")
    state = {"schema": "orchestra.service/1", "home": str(home), "port": 18931,
             "config": str(home / "providers.yaml"), "unit": unit.name,
             "unit_path": str(unit), "unit_content": unit.read_text()}
    (home / "service.json").write_text(json.dumps(state))
    return state


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class MockUpstream:
    def __init__(self, name: str, port: int, proc: subprocess.Popen) -> None:
        self.name = name
        self.port = port
        self.proc = proc

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def reset(self) -> None:
        req = urllib.request.Request(f"{self.base_url}/_mock/reset", method="POST", data=b"")
        urllib.request.urlopen(req, timeout=5).read()

    def stats(self) -> dict:
        import json

        with urllib.request.urlopen(f"{self.base_url}/_mock/stats", timeout=5) as r:
            return json.loads(r.read())

    def set_fail_mode(self, mode: str = "none") -> None:
        """Change the runtime verdict: this entrypoint models an upstream failing and later recovering."""
        req = urllib.request.Request(
            f"{self.base_url}/_mock/fail?mode={mode}", method="POST", data=b""
        )
        urllib.request.urlopen(req, timeout=5).read()


class MockFarm:
    def __init__(self) -> None:
        self.procs: list[subprocess.Popen] = []
        self.mocks: dict[str, MockUpstream] = {}

    def start(self, name: str, **opts) -> MockUpstream:
        port = free_port()
        cmd = [sys.executable, "-m", "orchestra.mock_upstream",
               "--port", str(port), "--name", name]
        for k, v in opts.items():
            if v is None:
                continue
            cmd += [f"--{k.replace('_', '-')}", str(v)]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen(
            cmd, cwd=ROOT, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        mu = MockUpstream(name, port, proc)
        self.procs.append(proc)
        self.mocks[name] = mu
        _wait_ready(mu)
        return mu

    def stop(self) -> None:
        for p in self.procs:
            p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


def _wait_ready(mu: MockUpstream, timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    last: Exception | None = None
    while time.time() < deadline:
        if mu.proc.poll() is not None:
            err = mu.proc.stderr.read().decode("utf-8", "replace") if mu.proc.stderr else ""
            raise RuntimeError(f"Fake upstream {mu.name} exited during startup:\n {err[-2000:]}")
        try:
            urllib.request.urlopen(f"{mu.base_url}/_mock/stats", timeout=1).read()
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.15)
    raise RuntimeError(f"Fake upstream {mu.name} was not ready within {timeout_s} seconds: {last}")


@pytest.fixture(scope="session", autouse=True)
def mock_keys():
    """The fake upstream ignores keys, but the Gateway requires a nonempty value before sending."""
    for name in ("MOCK_KEY_PLAN_A", "MOCK_KEY_PLAN_B", "MOCK_KEY_PLAN_C",
                 "MOCK_KEY_PAYG", "MOCK_KEY_A", "MOCK_KEY_B"):
        os.environ.setdefault(name, "sk-mock-test")
    yield


@pytest.fixture(scope="session")
def farm():
    f = MockFarm()
    try:
        yield f
    finally:
        f.stop()
