"""Resource ownership for the native verifier’s isolated gateway; fake processes and real temporary sockets/files."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from staging import verify_native_messages as native  # noqa: E402


@pytest.mark.parametrize("failure", [None, "client", "start", "proxy", "cleanup"])
def test_gateway_setup_and_cleanup_never_leak_or_preserve_false_success(
    monkeypatch, tmp_path, failure,
):
    sockets = []
    logs = []
    launches = []
    stops = []
    original_socket = native.socket.socket

    def socket(*args, **kwargs):
        owned = original_socket(*args, **kwargs)
        sockets.append(owned)
        return owned

    class Child:
        pid = 987654
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, **kwargs):
            return self.returncode

    child = Child()

    def spawn(*args, **kwargs):
        launches.append(kwargs)
        logs.append(kwargs["stdout"])
        assert kwargs["pass_fds"] and all(fd >= 0 for fd in kwargs["pass_fds"])
        if failure == "start":
            raise OSError("synthetic gateway start failed")
        return child

    def stop(process, timeout):
        assert process is child
        stops.append(timeout)
        if failure == "cleanup":
            raise RuntimeError("synthetic gateway cleanup failed")
        child.returncode = -15

    def client(*args, **kwargs):
        if failure == "client":
            raise RuntimeError("synthetic client failed")
        kwargs["receipt"]["descendants_at_exit"] = False
        workspace = kwargs["cwd"]
        (workspace / "output.txt").write_bytes((workspace / "input.txt").read_bytes())
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({
            "subtype": "success", "is_error": False, "permission_denials": [],
        }))

    def synthetic_contract(receipt):
        assert receipt["file_exact_match"] is True
        assert receipt["exit_code"] == 0 and receipt["descendants_at_exit"] is False

    monkeypatch.setattr(native.socket, "socket", socket)
    monkeypatch.setattr(native.subprocess, "Popen", spawn)
    monkeypatch.setattr(native, "_run_client", client)
    monkeypatch.setattr(native, "_terminate_child", stop)
    monkeypatch.setattr(native.shutil, "which", lambda _: "/synthetic/claude")
    monkeypatch.setattr(native.httpx, "get", lambda *a, **k: SimpleNamespace(status_code=200))
    monkeypatch.setattr(native, "_check_result", synthetic_contract)
    if failure == "proxy":
        def broken_proxy(*args, **kwargs):
            raise OSError("synthetic proxy start failed")
        monkeypatch.setattr(native, "ThreadingHTTPServer", broken_proxy)

    output = tmp_path / "receipt.json"
    try:
        if failure in {"start", "proxy"}:
            with pytest.raises(OSError, match="synthetic"):
                native.run(tmp_path / "unused", output)
        elif failure == "client":
            with pytest.raises(RuntimeError, match="synthetic client failed"):
                native.run(tmp_path / "unused", output)
        elif failure == "cleanup":
            with pytest.raises(RuntimeError, match="resource cleanup failed"):
                native.run(tmp_path / "unused", output)
        else:
            assert native.run(tmp_path / "unused", output)["status"] == "success"
        assert all(sock.fileno() == -1 for sock in sockets)
        assert all(log.closed for log in logs)
        assert stops == ([] if failure == "start" else [8.0])
        assert launches[0].get("start_new_session") is True
        if failure not in {"start", "proxy"}:
            receipt = json.loads(output.read_text())
            assert receipt["status"] == ("success" if failure is None else "error")
            if failure == "cleanup":
                assert "synthetic gateway cleanup failed" in receipt["cleanup_error"]
                assert receipt["gateway_exit_code"] is None
    finally:
        # The pre-fix counterexample closes its retained handles too, avoiding fixture leaks into later tests.
        for sock in sockets:
            sock.close()
        for log in logs:
            log.close()
