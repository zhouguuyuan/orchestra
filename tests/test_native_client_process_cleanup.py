"""验收器自有 CLI 进程组回归；可执行文件全为本次合成 Python 脚本。"""
from __future__ import annotations

import ctypes
import json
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
from staging import verify_native_messages as native  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="回收本次 Linux 孤儿后代")


@pytest.fixture
def synthetic_cli(tmp_path):
    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int()
    assert libc.prctl(37, ctypes.byref(previous), 0, 0, 0) == 0
    assert libc.prctl(36, 1, 0, 0, 0) == 0
    ready = tmp_path / "child.ready"
    done = threading.Event()
    reapers = []

    def create(*, background, hang=False):
        child_code = f'''import os,pathlib,signal,time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready=pathlib.Path({str(ready)!r})
ready.with_suffix('.tmp').write_text(str(os.getpid()))
ready.with_suffix('.tmp').replace(ready)
time.sleep(30)
'''
        cli = tmp_path / "synthetic-cli"
        cli.write_text("#!" + sys.executable + "\n" + f'''import json,pathlib,subprocess,sys,time
if {background!r}:
    subprocess.Popen([sys.executable, '-I', '-c', {child_code!r}],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline=time.monotonic()+3
    while not pathlib.Path({str(ready)!r}).exists():
        if time.monotonic()>deadline: raise RuntimeError('synthetic child not ready')
        time.sleep(0.01)
if {hang!r}: time.sleep(30)
pathlib.Path('output.txt').write_bytes(pathlib.Path('input.txt').read_bytes())
print(json.dumps({{"subtype":"success","is_error":False,"permission_denials":[],"result":"synthetic"}}))
''')
        cli.chmod(0o700)
        if background:
            def reap():
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if ready.exists():
                        pid = int(ready.read_text())
                        try:
                            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                                done.set()
                                return
                        except ChildProcessError:
                            if not Path(f"/proc/{pid}").exists():
                                done.set()
                                return
                    time.sleep(0.005)
            thread = threading.Thread(target=reap, daemon=True)
            thread.start()
            reapers.append(thread)
        return cli, ready, done

    try:
        yield create
    finally:
        try:
            if ready.exists() and not done.is_set():
                try:
                    os.kill(int(ready.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            for thread in reapers:
                thread.join(3)
                assert not thread.is_alive(), "本次合成后代未回收"
        finally:
            assert libc.prctl(36, previous.value, 0, 0, 0) == 0


@pytest.mark.parametrize("background", [True, False])
def test_native_verifier_does_not_accept_or_leave_cli_descendants(
    synthetic_cli, monkeypatch, tmp_path, background,
):
    cli, ready, done = synthetic_cli(background=background)
    monkeypatch.setattr(native.shutil, "which", lambda _: str(cli))
    monkeypatch.setattr(native.httpx, "get", lambda *a, **k: SimpleNamespace(status_code=200))

    def synthetic_contract(receipt):
        # 路由/模型由其他测试覆盖；此处只观察真实 CLI 生命周期与实际合成文件。
        assert receipt["exit_code"] == 0 and receipt["file_exact_match"] is True
        assert receipt["permission_denials"] == [] and receipt["is_error"] is False
    monkeypatch.setattr(native, "_check_result", synthetic_contract)
    output = tmp_path / "receipt.json"
    if background:
        with pytest.raises(RuntimeError, match="同组后代"):
            native.run(tmp_path / "unused", output, "http://127.0.0.1:1")
    else:
        assert native.run(tmp_path / "unused", output, "http://127.0.0.1:1")["status"] == "success"
    receipt = json.loads(output.read_text())
    assert receipt["status"] == ("error" if background else "success")
    assert receipt["exit_code"] == 0, "不把组长零退出码伪造成非零"
    if background:
        assert receipt["descendants_at_exit"] is True
        assert done.wait(1), "正常返回前必须完成同组后代的回收"


def test_client_timeout_cleans_owned_group_and_preserves_real_exit(synthetic_cli, tmp_path):
    cli, ready, done = synthetic_cli(background=True, hang=True)
    receipt = {}
    with pytest.raises(subprocess.TimeoutExpired):
        native._run_client([str(cli)], cwd=tmp_path, env={"PATH": os.defpath},
                           timeout=1.0, receipt=receipt)
    assert ready.exists(), "超时反例必须真的产生合成后代"
    assert done.wait(1), "超时后仍有本次同组后台进程"
    assert receipt["exit_code"] == -signal.SIGTERM
    assert "descendants_at_exit" not in receipt, "未正常返回的进程不能伪造正常退出观测"
