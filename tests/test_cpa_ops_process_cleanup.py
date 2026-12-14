"""Managed wrapper real local process-group regression; no CPA, models or services."""
from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from staging import cpa_ops as ops  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux owned-child reaping")


def running(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat[stat.rfind(")") + 2:].split()[0] != "Z"


@pytest.fixture
def owned_process(tmp_path):
    # Adopt/waitpid only this pytest process’s orphan descendants, preventing test zombies under PID 1.
    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int()
    assert libc.prctl(37, ctypes.byref(previous), 0, 0, 0) == 0
    assert libc.prctl(36, 1, 0, 0, 0) == 0
    owned = []
    reapers = []

    def start(*, exited, ignore_term):
        ready = tmp_path / f"ready-{len(owned)}"
        background = f'''import os,pathlib,signal,time
signal.signal(signal.SIGTERM, signal.SIG_IGN if {ignore_term!r} else signal.SIG_DFL)
pathlib.Path({str(ready)!r}).write_text(str(os.getpid()))
time.sleep(30)
'''
        leader = f'''import pathlib,subprocess,sys,time
subprocess.Popen([sys.executable, '-I', '-c', {background!r}],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
deadline=time.monotonic()+3
while not pathlib.Path({str(ready)!r}).exists():
    if time.monotonic()>deadline: raise RuntimeError('synthetic child not ready')
    time.sleep(0.01)
if not {exited!r}: time.sleep(30)
'''
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", leader], cwd=tmp_path,
            env={"PATH": os.defpath}, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        owned.append(child)
        deadline = time.monotonic() + 5
        while not ready.exists():
            assert time.monotonic() < deadline, "Synthetic process not ready"
            time.sleep(0.01)
        pid = int(ready.read_text())
        if exited:
            assert child.wait(timeout=5) == 0

        def reap():
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    if os.waitpid(pid, os.WNOHANG)[0] == pid:
                        return
                except ChildProcessError:
                    if not Path(f"/proc/{pid}").exists():
                        return
                time.sleep(0.005)

        thread = threading.Thread(target=reap, daemon=True)
        thread.start()
        reapers.append(thread)
        return child, pid

    try:
        yield start
    finally:
        try:
            for child in owned:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=5)
            for thread in reapers:
                thread.join(3)
                assert not thread.is_alive(), "Test descendant was not reaped with waitpid"
        finally:
            assert libc.prctl(36, previous.value, 0, 0, 0) == 0


@pytest.mark.parametrize("exited", [True, False])
@pytest.mark.parametrize("ignore_term", [True, False])
def test_terminate_cleans_group_even_after_leader_exit(owned_process, exited, ignore_term):
    child, pid = owned_process(exited=exited, ignore_term=ignore_term)
    started = time.monotonic()
    ops._terminate_child(child, timeout=0.1)
    assert not running(pid), "Leader exit must not leave same-group background writers"
    assert child.poll() is not None
    assert time.monotonic() - started < 3


def test_normal_leader_exit_with_descendant_is_not_success(owned_process, monkeypatch, tmp_path):
    child, pid = owned_process(exited=True, ignore_term=True)
    actions = []
    monkeypatch.setattr(ops, "_run_helper", lambda *a, **k: actions.append(a[0]))
    monkeypatch.setattr(ops, "load_manifest", lambda *a: {})
    monkeypatch.setattr(ops, "_verify_manifest", lambda *a: (tmp_path / "binary", tmp_path / "config"))
    monkeypatch.setattr(ops, "_private_env", lambda *a: {})
    monkeypatch.setattr(ops, "_spawn", lambda *a: child)
    monkeypatch.setattr(ops, "_checkpoint_once", lambda *a: actions.append("checkpoint"))
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    with pytest.raises(ops.OpsTransientError, match="same-group descendants"):
        ops._serve_locked(tmp_path / "manifest", tmp_path / "vault", tmp_path / "runtime",
                          checkpoint_interval=1, terminate_timeout=0.1)
    assert child.returncode == 0, "Retain the leader’s actual zero exit code without inventing a process error code"
    assert not running(pid)
    assert actions == ["materialize"]
    assert {sig: signal.getsignal(sig) for sig in previous} == previous


def test_unknown_group_state_is_not_reported_clean(monkeypatch):
    def denied(*a):
        raise PermissionError("synthetic sensitive diagnostic")
    monkeypatch.setattr(ops.os, "killpg", denied)
    with pytest.raises(ops.OpsError) as caught:
        ops._terminate_child(SimpleNamespace(pid=987654, poll=lambda: 0, wait=lambda **k: 0), 0.01)
    assert type(caught.value) is ops.OpsError
    assert "synthetic sensitive diagnostic" not in str(caught.value)


def test_incomplete_cleanup_is_nonretryable_and_not_repeated(monkeypatch):
    signals = []
    monkeypatch.setattr(ops, "_owned_group_exists", lambda pid: True)
    monkeypatch.setattr(ops, "_wait_owned_group", lambda *a: False)
    monkeypatch.setattr(ops, "_signal_owned_child", lambda child, sig: signals.append(sig))
    with pytest.raises(ops.OpsError, match="reclamation incomplete") as caught:
        ops._terminate_child(SimpleNamespace(pid=987654, poll=lambda: 0), 0.01)
    assert type(caught.value) is ops.OpsError
    assert signals == [signal.SIGTERM, signal.SIGKILL]


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), -float("inf"), -1.0])
def test_invalid_cleanup_deadline_never_sends_signal(monkeypatch, timeout):
    def forbidden(*a):
        pytest.fail("Invalid deadlines must not probe or signal arbitrary process groups")
    monkeypatch.setattr(ops, "_owned_group_exists", forbidden)
    monkeypatch.setattr(ops, "_signal_owned_child", forbidden)
    with pytest.raises(ops.OpsError, match="finite non-negative"):
        ops._terminate_child(SimpleNamespace(pid=987654, poll=lambda: 0), timeout)
