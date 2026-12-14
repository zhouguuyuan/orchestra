"""Owned-group regression after normal CLI exit; local synthetic Python only."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import sys
import time

import pytest

from orchestra import sub_executor as sub
from orchestra.targets import ExecutionTarget


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Inspect only this test’s owned /proc state")
_TARGET = ExecutionTarget("synthetic", "claude_code", "cpa", "test-model", "auto", "provider",
                          "provider", ("messages",), "agentos-target-synthetic")
_SUCCESS = {"result": "local artifact", "subtype": "success", "is_error": False,
            "permission_denials": []}


def _running(pid):
    try:
        body = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return body[body.rfind(")") + 2:].split()[0] != "Z"


def _cli(tmp_path, monkeypatch, output, *, background):
    child = tmp_path / "child.py"
    child.write_text('''import os,pathlib,signal,time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path('child.ready').write_text(str(os.getpid()))
time.sleep(60)
''')
    leader = tmp_path / "synthetic-cli"
    leader.write_text("#!" + sys.executable + "\n" + f'''import pathlib,subprocess,sys,time
if {background!r}:
    subprocess.Popen([sys.executable, 'child.py'], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 3
    while not pathlib.Path('child.ready').exists():
        if time.monotonic() > deadline:
            raise RuntimeError('child did not start')
        time.sleep(0.01)
print({output!r})
''')
    leader.chmod(0o700)
    monkeypatch.setattr(sub.shutil, "which", lambda _: str(leader))
    owned = []
    original = sub.subprocess.Popen

    def capture(*args, **kwargs):
        process = original(*args, **kwargs)
        owned.append(process)
        return process

    monkeypatch.setattr(sub.subprocess, "Popen", capture)
    return owned


@pytest.mark.parametrize("payload,error", [
    (json.dumps(_SUCCESS), "process_group_remained"),
    ("not valid JSON", "process_group_remained"),
    (json.dumps({**_SUCCESS, "permission_denials": [{"tool_name": "Read"}]}), "permission_denied"),
])
def test_normal_exit_cleans_closed_stdio_descendants(tmp_path, monkeypatch, payload, error):
    owned = _cli(tmp_path, monkeypatch, payload, background=True)
    try:
        result, code, _ = sub.run_target(_TARGET, None, "local fixture", str(tmp_path), 5)
        pid = int((tmp_path / "child.ready").read_text())
        assert code == 1, "Zero leader exit must not hide this test’s background descendants"
        assert result["status"] == "error" and result["error"]["code"] == error
        assert result["native_exit_code"] == 0, "Preserve actual leader exit rather than inventing a process error code"
        assert result["descendants_at_exit"] is True
        if error == "permission_denied":
            assert result["permission_denials"] == [{"tool_name": "Read"}]
        deadline = time.monotonic() + 2
        while _running(pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not _running(pid), "This test’s background descendant is still running"
    finally:
        for process in owned:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)


def test_normal_terminal_without_descendants_still_succeeds(tmp_path, monkeypatch):
    _cli(tmp_path, monkeypatch, json.dumps(_SUCCESS), background=False)
    result, code, _ = sub.run_target(_TARGET, None, "local fixture", str(tmp_path), 5)
    assert code == 0 and result["response"] == "local artifact"
    assert result["native_exit_code"] == 0
