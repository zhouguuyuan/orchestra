"""真实本地父子进程回归：组长退出不等于本次进程组已清理；不调用模型。"""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from orchestra import external_sub


@pytest.mark.skipif(sys.platform != "linux", reason="检查 Linux /proc 中本测试拥有的后代状态")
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
# 默认 SIGTERM 结束组长，后代不再持有组长的管道。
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
                # 仅缩短测试 watchdog，不等待生产的 timeout+60；进程和信号均真实。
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
        assert ready.is_file(), "后代必须实际完成启动，不能以未启动冒充回收成功"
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
        pytest.fail("组长退出、管道关闭后，本次忽略 SIGTERM 的后代仍存活")
    finally:
        # 无论回归断言成败，只清理本测试实际 Popen 的独占组，不能留下测试孤儿。
        for process in owned:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
