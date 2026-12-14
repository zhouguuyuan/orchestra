"""Owned-group cleanup for zero-credential tools; no CPA or real models."""
from __future__ import annotations

import contextlib
import json
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from test_cpa_ops_process_cleanup import owned_process, running  # noqa: F401
from staging import cliproxyapi as cpa


@pytest.mark.parametrize("exited", [True, False])
@pytest.mark.parametrize("ignore_term", [True, False])
def test_stop_cleans_owned_descendants(owned_process, exited, ignore_term):
    child, pid = owned_process(exited=exited, ignore_term=ignore_term)
    started = time.monotonic()
    cpa._stop(child, "Synthetic isolated process")
    assert not running(pid), "Leader exit must not conceal remaining group descendants"
    assert child.poll() is not None
    assert time.monotonic() - started < 8
    if exited:
        assert child.returncode == 0, "Retain the actual leader exit code"


def test_unknown_group_state_is_not_success(monkeypatch):
    def denied(*args):
        raise PermissionError("synthetic private diagnostic")
    monkeypatch.setattr(cpa.os, "killpg", denied)
    with pytest.raises(cpa.IsolationError) as caught:
        cpa._stop(SimpleNamespace(pid=987654, poll=lambda: 0), "Synthetic isolated process")
    assert "Synthetic isolated process" in str(caught.value)
    assert "synthetic private diagnostic" not in str(caught.value)


def test_kill_deadline_failure_is_not_swallowed(monkeypatch):
    signals = []
    clock = iter([0, 10, 20, 30, 40, 50, 60, 70])
    monkeypatch.setattr(cpa.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(cpa.os, "killpg", lambda pid, sig: signals.append(sig))
    child = SimpleNamespace(pid=987654, poll=lambda: 0)
    with pytest.raises(cpa.IsolationError, match="reclamation incomplete"):
        cpa._stop(child, "Synthetic isolated process")
    assert [sig for sig in signals if sig] == [signal.SIGTERM, signal.SIGKILL]


@pytest.mark.parametrize("cleanup_fails", [True, False])
def test_stack_cleanup_attempts_every_owned_resource(monkeypatch, tmp_path, cleanup_fails):
    actions = []
    children = iter([
        SimpleNamespace(pid=987653, stderr=None),
        SimpleNamespace(pid=987654, stdout=None),
    ])
    monkeypatch.setattr(cpa, "verify_binary", lambda *args: "0" * 64)
    monkeypatch.setattr(cpa, "require_landlock", lambda: 6)
    monkeypatch.setattr(cpa.subprocess, "Popen", lambda *args, **kwargs: next(children))
    monkeypatch.setattr(cpa, "_wait_ready", lambda *args: None)

    class Reader:
        def __init__(self, stream, path):
            self.name = path.name

        def join(self):
            actions.append(self.name)

    def stop(proc, name):
        if proc is None:
            return
        actions.append(name)
        if cleanup_fails and name == "CPA":
            raise cpa.IsolationError("Synthetic CPA process group reclamation incomplete")

    monkeypatch.setattr(cpa, "_BoundedLog", Reader)
    monkeypatch.setattr(cpa, "_stop", stop)
    if cleanup_fails:
        with pytest.raises(cpa.IsolationError, match="reclamation incomplete"):
            with cpa.run_isolated(runtime_root=tmp_path / "runtime") as stack:
                assert stack.runtime_dir.is_dir()
    else:
        with cpa.run_isolated(runtime_root=tmp_path / "runtime") as stack:
            assert stack.runtime_dir.is_dir()
    assert actions[:2] == ["CPA", "mock upstream"]
    assert set(actions[2:]) == {"cpa.log", "mock.log"}
    assert stack.runtime_dir.exists() is cleanup_fails, "Retain private state while cleanup is unconfirmed; do not delete active writers’ state"


@pytest.mark.parametrize("cleanup_fails", [True, False])
def test_native_stack_cleanup_attempts_every_owned_resource(monkeypatch, tmp_path, cleanup_fails):
    from staging import cpa_native_matrix as matrix

    actions = []
    ports = iter([20101, 20102])
    monkeypatch.setattr(matrix.cpa, "verify_binary", lambda *args: "0" * 64)
    monkeypatch.setattr(matrix.cpa, "require_landlock", lambda: 6)
    monkeypatch.setattr(matrix.cpa, "pick_loopback_port", lambda **kwargs: next(ports))
    monkeypatch.setattr(matrix.subprocess, "Popen", lambda *a, **k: SimpleNamespace(stdout=None))
    monkeypatch.setattr(matrix.cpa, "_wait_ready", lambda *args: None)
    monkeypatch.setattr(matrix.cpa, "_BoundedLog", lambda *args: SimpleNamespace(join=lambda: actions.append("log")))

    class Mock:
        port = 20101

        def start(self):
            return self

        def stop(self):
            actions.append("mock")

    def stop(proc, name):
        actions.append(name)
        if cleanup_fails:
            raise matrix.cpa.IsolationError("Synthetic CPA process group reclamation incomplete")

    monkeypatch.setattr(matrix, "CloudCodeMock", Mock)
    monkeypatch.setattr(matrix.cpa, "_stop", stop)
    if cleanup_fails:
        with pytest.raises(matrix.cpa.IsolationError, match="reclamation incomplete"):
            with matrix.native_stack(runtime_root=tmp_path / "runtime") as stack:
                assert stack.runtime_dir.is_dir()
    else:
        with matrix.native_stack(runtime_root=tmp_path / "runtime") as stack:
            assert stack.runtime_dir.is_dir()
    assert actions == ["CPA", "mock", "log"]
    assert stack.runtime_dir.exists() is cleanup_fails


@pytest.mark.parametrize("cleanup_fails", [True, False])
def test_smoke_cleanup_failure_cannot_preserve_success(monkeypatch, tmp_path, cleanup_fails):
    cases = [{"name": name, "ok": True} for name in (
        "chat_nonstream", "messages_nonstream", "chat_sse", "messages_sse",
    )]

    @contextlib.contextmanager
    def stack(**kwargs):
        yield SimpleNamespace(
            binary_sha256="0" * 64, mock_port=20101, cpa_port=20102,
            model="synthetic-model", probe=lambda **kwargs: cases,
        )
        if cleanup_fails:
            raise cpa.IsolationError("Synthetic isolated group cleanup incomplete")

    monkeypatch.setattr(cpa, "run_isolated", stack)
    monkeypatch.setattr(cpa, "landlock_abi", lambda: 6)
    output = tmp_path / "synthetic-smoke.json"
    assert cpa.smoke(output) == int(cleanup_fails)
    evidence = json.loads(output.read_text())
    assert evidence["ok"] is (not cleanup_fails)
    assert evidence["requests"] == cases, "Preserve completed per-case results without inventing case failures"
    assert ("error" in evidence) is cleanup_fails


def test_standalone_help_keeps_standard_library_entrypoint(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", cpa.__file__, "--help"], cwd=tmp_path,
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert "smoke" in result.stdout
