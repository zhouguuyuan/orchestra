"""Real local parent/child regression: leader exit is not group cleanup; no model calls."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from orchestra import external_sub


@pytest.mark.skipif(sys.platform != "linux", reason="Inspect only owned test-descendant state in Linux /proc")
@pytest.mark.parametrize("interruption", ["timeout", "cancelled"])
def test_timeout_cleans_descendant_even_when_leader_exits_and_pipes_close(tmp_path, monkeypatch, interruption):
    workspace = tmp_path / "project"
    workspace.mkdir()
    child_source = workspace / "child.py"
    child_source.write_text('''import os,pathlib,signal,time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path("child.ready").write_text(str(os.getpid()))
time.sleep(60)
''')
    executable = tmp_path / "synthetic-seatmux"
    executable.write_text("#!" + sys.executable + '''
import pathlib,subprocess,sys,time
subprocess.Popen([sys.executable, "child.py"], stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
while not pathlib.Path("child.ready").exists():
    time.sleep(0.01)
# Default SIGTERM ends the leader; descendants no longer hold its pipes.
time.sleep(60)
''')
    executable.chmod(0o700)
    original = subprocess.Popen
    owned = []

    class ShortWatchdog(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.first_communication = True
            owned.append(self)

        def communicate(self, input=None, timeout=None):
            if self.first_communication:
                self.first_communication = False
                # Shorten only the test watchdog, not production timeout+60; processes/signals remain real.
                timeout = 2
            try:
                return super().communicate(input=input, timeout=timeout)
            except subprocess.TimeoutExpired:
                if interruption == "cancelled":
                    raise KeyboardInterrupt from None
                raise

    monkeypatch.setattr(external_sub.subprocess, "Popen", ShortWatchdog)
    spec = external_sub.ExternalSub(str(executable), str(tmp_path / "seatmux-state"), 1)
    try:
        result, code, _ = external_sub.run_external_sub(spec, "fixture", str(workspace))
        assert code == (124 if interruption == "timeout" else 130)
        assert result["error"]["code"] == interruption
        assert result["seatmux_exit_code"] == -signal.SIGTERM
        ready = workspace / "child.ready"
        assert ready.is_file(), "Descendant must actually start; an unstarted process is not successful cleanup"
        pid = int(ready.read_text())
        status = Path(f"/proc/{pid}/status")
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                body = status.read_text()
            except (FileNotFoundError, ProcessLookupError):
                return
            if "State:\tZ" in body:
                return
            time.sleep(0.01)
        pytest.fail("Owned TERM-resistant descendant survives leader exit and closed pipes")
    finally:
        # Regardless of assertions, clean only this test’s actual exclusive Popen group and leave no test orphans.
        for process in owned:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
