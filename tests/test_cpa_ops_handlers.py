"""CPA wrapper signal restoration on failure; runtime/helpers/children are substitutes."""
from __future__ import annotations

import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from staging import cpa_ops as ops  # noqa: E402


@pytest.mark.parametrize("failure", ["spawn", "cleanup", "loop", None])
def test_wrapper_restores_handlers_on_every_exit(monkeypatch, tmp_path, failure):
    actions = []
    runtime = tmp_path / "runtime"
    monkeypatch.setattr(ops, "_run_helper", lambda *a, **k: actions.append(a[0]))
    monkeypatch.setattr(ops, "load_manifest", lambda *a: {})
    monkeypatch.setattr(ops, "_verify_manifest", lambda *a: (
        tmp_path / "fake-binary", tmp_path / "fake-config",
    ))
    monkeypatch.setattr(ops, "_private_env", lambda *a: {})
    monkeypatch.setattr(ops, "_checkpoint_once", lambda *a: actions.append("checkpoint"))

    def forbidden(*a, **k):
        pytest.fail("Signal-restoration tests must not run real helpers or children")
    monkeypatch.setattr(ops.subprocess, "Popen", forbidden)
    monkeypatch.setattr(ops.subprocess, "run", forbidden)

    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}

    def assert_installed():
        assert all(signal.getsignal(sig) is not old for sig, old in previous.items())

    polls = 0

    def poll():
        nonlocal polls
        polls += 1
        if failure in ("cleanup", "loop") and polls == 1:
            raise ops.OpsError("synthetic loop failed")
        return None if failure == "cleanup" else 0

    child = SimpleNamespace(pid=987654, poll=poll)
    monkeypatch.setattr(ops, "_owned_group_exists", lambda _pid: False)

    def spawn(*a):
        assert_installed()
        actions.append("spawn")
        if failure == "spawn":
            raise ops.OpsError("synthetic spawn failed")
        return child

    def terminate(*a):
        assert_installed()
        actions.append("terminate")
        raise ops.OpsError("synthetic cleanup failed")

    monkeypatch.setattr(ops, "_spawn", spawn)
    monkeypatch.setattr(ops, "_terminate_child", terminate)
    try:
        args = (tmp_path / "manifest.json", tmp_path / "vault", runtime)
        kwargs = {"checkpoint_interval": 1, "terminate_timeout": 0.01}
        if failure:
            message = "loop" if failure == "loop" else failure
            with pytest.raises(ops.OpsError, match=f"synthetic {message} failed"):
                ops._serve_locked(*args, **kwargs)
            assert "checkpoint" not in actions
        else:
            assert ops._serve_locked(*args, **kwargs) == 0
            assert actions == ["materialize", "spawn", "checkpoint"]
        assert {sig: signal.getsignal(sig) for sig in previous} == previous
        if failure == "cleanup":
            assert actions == ["materialize", "spawn", "terminate"]
    finally:
        # Even the pre-fix counterexample restores this pytest child’s real handlers to avoid contamination.
        for sig, handler in previous.items():
            signal.signal(sig, handler)
