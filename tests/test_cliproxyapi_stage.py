"""Minimal tests for the pinned official CPA zero-credential isolated launcher.

Run only:
    .venv/bin/python -B -m pytest -o addopts= -q tests/test_cliproxyapi_stage.py
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import http.server
import json
import os
import socket
import stat
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
STAGING_DIR = REPO_ROOT / "staging"
sys.path.insert(0, str(STAGING_DIR))

import cliproxyapi as cpa  # noqa: E402


def _make_script(path: Path, body: str) -> str:
    text = f"#!{sys.executable}\n{body}\n"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o700)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _wait_file(path: Path, timeout: float = 8.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return path.read_text(encoding="utf-8")
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for file: {path}")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pids_with_token(token: str) -> list[int]:
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode(
                "utf-8", errors="replace"
            )
        except OSError:
            continue
        if token in cmdline:
            found.append(int(entry.name))
    return found


ENV_PROBE = """
import json, os, sys, time

payload = {"cwd": os.getcwd(), "env": dict(os.environ), "argv": sys.argv}
with open("probe.json", "w", encoding="utf-8") as handle:
    json.dump(payload, handle)
time.sleep(60)
"""


def test_landlock_abi_is_available() -> None:
    abi = cpa.require_landlock()
    assert abi >= 4, f"Landlock ABI={abi} does not support TCP connect rules"


def test_tampered_binary_is_rejected_before_exec(tmp_path: Path) -> None:
    marker = tmp_path / "executed-marker"
    script = tmp_path / "tampered-cpa"
    _make_script(script, f"""
import pathlib, time
pathlib.Path({str(marker)!r}).write_text("executed", encoding="utf-8")
time.sleep(60)
""")
    runtime_root = tmp_path / "runtime-root"

    with pytest.raises(cpa.IsolationError, match="SHA256"):
        with cpa.run_isolated(
            binary=script,
            expected_sha256="0" * 64,
            runtime_root=runtime_root,
            startup_ready=False,
        ):
            pass

    assert not marker.exists(), "Binary executed despite SHA mismatch"
    assert not runtime_root.exists(), "No runtime directory should exist before verification succeeds"


def test_protected_ports_and_non_loopback_are_rejected(tmp_path: Path) -> None:
    auth_dir = tmp_path / "auth"
    kv_path = tmp_path / "kv.db"
    for port in sorted(cpa.PROTECTED_PORTS):
        with pytest.raises(cpa.IsolationError):
            cpa.build_mock_config(
                mock_port=port, cpa_port=9001, auth_dir=auth_dir,
                kv_path=kv_path, client_key="sk-mock-test",
            )
    with pytest.raises(cpa.IsolationError):
        cpa.build_mock_config(
            mock_port=9002, cpa_port=8080, auth_dir=auth_dir,
            kv_path=kv_path, client_key="sk-mock-test",
        )
    with pytest.raises(cpa.IsolationError):
        cpa.build_mock_config(
            mock_port=9002, cpa_port=9001, auth_dir=auth_dir,
            kv_path=kv_path, client_key="sk-mock-test",
            upstream_host="0.0.0.0",
        )
    with pytest.raises(cpa.IsolationError):
        cpa.build_mock_config(
            mock_port=9002, cpa_port=9001, auth_dir=auth_dir,
            kv_path=kv_path, client_key="sk-real-looking-key",
        )
    with pytest.raises(cpa.IsolationError):
        cpa.validate_port(8317, role="CPA")


def test_private_permissions_cwd_and_env(tmp_path: Path, monkeypatch) -> None:
    script = tmp_path / "env-probe"
    sha = _make_script(script, ENV_PROBE)
    token = f"stage-env-{uuid.uuid4().hex}"

    monkeypatch.setenv("PGSTORE", "/should/not/leak")
    monkeypatch.setenv("GITSTORE", "/should/not/leak")
    monkeypatch.setenv("OBJECTSTORE", "/should/not/leak")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9")
    monkeypatch.setenv("CLIPROXYAPI_PLUGIN_DIR", "/should/not/leak")
    monkeypatch.setenv("PYTHONPATH", "/should/not/leak")
    monkeypatch.setenv("HOME", "/should/not/leak")

    with cpa.run_isolated(
        binary=script, expected_sha256=sha,
        runtime_root=tmp_path / "runtime-root",
        startup_ready=False, mock_name=token,
    ) as stack:
        probe = json.loads(_wait_file(stack.runtime_dir / "work" / "probe.json"))
        env = probe["env"]

        assert probe["cwd"] == str(stack.runtime_dir / "work")
        assert stat.S_IMODE(os.stat(stack.runtime_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(stack.config_path).st_mode) == 0o600
        for name in ("home", "auth", "logs", "tmp", "xdg-run"):
            assert stat.S_IMODE(
                os.stat(stack.runtime_dir / name).st_mode
            ) == 0o700

        assert env["HOME"] == str(stack.runtime_dir / "home")
        for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                    "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "TMPDIR"):
            assert env[key].startswith(str(stack.runtime_dir)), key
        for forbidden in ("PGSTORE", "GITSTORE", "OBJECTSTORE",
                          "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY",
                          "CLIPROXYAPI_PLUGIN_DIR", "PYTHONPATH"):
            assert forbidden not in env, f"{forbidden} Leaked into CPA environment"
        assert env["HOME"] != "/should/not/leak"
        assert env.get("PATH")

        config = stack.config_path.read_text(encoding="utf-8")
        assert "127.0.0.1" in config
        assert "0.0.0.0" not in config
        assert "https://" not in config
        assert f"http://127.0.0.1:{stack.mock_port}/v1" in config
        assert "sk-mock-client-" in config
        assert "sk-real-looking-key" not in config
        assert "disable-control-panel: true" in config
        assert "disable-auto-update-panel: true" in config
        assert "force-model-prefix: true" in config
        assert "plugins:\n  enabled: false" in config
        assert "pprof:\n    enable: false" in config

        pid = stack.cpa_proc.pid
        assert stack.cpa_proc.poll() is None

    assert stack.cpa_proc.poll() is not None, "CPA process not cleaned up at exit"
    assert not stack.runtime_dir.exists(), "Private runtime directory not cleaned up"
    assert not _pid_alive(pid)
    assert _pids_with_token(token) == []


LANDLOCK_PROBE = """
import json, os, socket, sys, time

config = sys.argv[sys.argv.index("--config") + 1]
mock_port = None
with open(config, encoding="utf-8") as handle:
    for line in handle:
        if "base-url:" in line:
            mock_port = int(line.rsplit(":", 1)[1].split("/")[0])
assert mock_port is not None

def attempt(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return {"ok": True, "errno": 0}
    except OSError as exc:
        return {"ok": False, "errno": exc.errno, "error": str(exc)}

payload = {"mock": attempt(mock_port), "forbidden": attempt(__FORBIDDEN__)}
with open("landlock.json", "w", encoding="utf-8") as handle:
    json.dump(payload, handle)
time.sleep(60)
"""


def test_landlock_allows_only_mock_tcp_port(tmp_path: Path) -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        forbidden_port = listener.getsockname()[1]
        script = tmp_path / "landlock-probe"
        body = LANDLOCK_PROBE.replace("__FORBIDDEN__", str(forbidden_port))
        sha = _make_script(script, body)

        with cpa.run_isolated(
            binary=script, expected_sha256=sha,
            runtime_root=tmp_path / "runtime-root",
            startup_ready=False,
        ) as stack:
            payload = json.loads(
                _wait_file(stack.runtime_dir / "work" / "landlock.json")
            )
            assert payload["mock"]["ok"] is True, payload
            assert payload["forbidden"]["ok"] is False, payload
            assert payload["forbidden"]["errno"] in (
                errno.EACCES, errno.EPERM
            ), payload
    finally:
        listener.close()


def test_startup_failure_is_reported_and_cleaned(tmp_path: Path) -> None:
    pid_path = tmp_path / "fake-cpa.pid"
    script = tmp_path / "failing-cpa"
    body = f"""
import os, sys
with open({str(pid_path)!r}, "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
sys.stderr.write("intentional startup failure\\n")
sys.stderr.flush()
raise SystemExit(3)
"""
    sha = _make_script(script, body)
    token = f"stage-fail-{uuid.uuid4().hex}"
    runtime_root = tmp_path / "runtime-root"

    with pytest.raises(cpa.IsolationError) as excinfo:
        with cpa.run_isolated(
            binary=script, expected_sha256=sha,
            runtime_root=runtime_root, startup_timeout=5.0,
            startup_ready=True, mock_name=token,
        ):
            pass

    message = str(excinfo.value)
    assert "Startup failed" in message or "rc=3" in message
    assert pid_path.is_file()
    pid = int(pid_path.read_text(encoding="utf-8"))
    assert not _pid_alive(pid), "Failed CPA process not cleaned up"
    assert _pids_with_token(token) == [], "Mock process not cleaned up"
    assert not any(runtime_root.iterdir()), "Runtime directory not cleaned up"


CHAT_SSE_CHUNK = {
    "id": "chatcmpl-negative",
    "object": "chat.completion.chunk",
    "model": cpa.DEFAULT_MODEL,
    "choices": [{
        "index": 0,
        "delta": {"content": f"hello from {cpa.DEFAULT_MOCK_NAME}"},
        "finish_reason": None,
    }],
}


@contextlib.contextmanager
def _one_shot_sse(body: bytes):
    """Synthetic loopback server returning one SSE response for probe negative controls."""
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_chat_sse_without_done_is_rejected() -> None:
    """Complete success text without [DONE] must fail rather than appear cleanly terminated."""
    body = (
        f"data: {json.dumps(CHAT_SSE_CHUNK)}\n\n".encode("utf-8")
    )
    with _one_shot_sse(body) as base_url:
        with pytest.raises(cpa.ProbeError, match="lacks the terminal event"):
            cpa._probe_chat_sse(
                base_url, "sk-mock-negative", cpa.DEFAULT_MODEL,
                f"hello from {cpa.DEFAULT_MOCK_NAME}", 5.0,
            )


def test_chat_sse_truncated_stream_is_rejected() -> None:
    """Upstream disconnect during an event without [DONE] must fail; never append a success ending."""
    complete = f"data: {json.dumps(CHAT_SSE_CHUNK)}\n\n"
    truncated = (
        'data: {"id":"chatcmpl-negative","object":"chat.completion.chunk",'
        '"model":"acct-a/mock-model","choices":[{"index":0,'
        '"delta":{"content":"tail-cut'
    )
    with _one_shot_sse((complete + truncated).encode("utf-8")) as base_url:
        with pytest.raises(cpa.ProbeError, match="lacks the terminal event"):
            cpa._probe_chat_sse(
                base_url, "sk-mock-negative", cpa.DEFAULT_MODEL,
                f"hello from {cpa.DEFAULT_MOCK_NAME}", 5.0,
            )


def test_real_cpa_minimal_roundtrips() -> None:
    """Do not mock CPA: execute the pinned binary with the existing mock upstream for four minimal round trips."""
    assert cpa.DEFAULT_BINARY.is_file(), f"Pinned binary missing: {cpa.DEFAULT_BINARY}"
    with cpa.run_isolated() as stack:
        assert stack.binary_sha256 == cpa.EXPECTED_SHA256
        # Direct existing mock connection: no second mock service; compatibility field equals actual port.
        assert stack.mock_internal_port == stack.mock_port
        ports = {stack.mock_port, stack.cpa_port}
        assert len(ports) == 2
        assert not (ports & cpa.PROTECTED_PORTS)
        results = stack.probe(timeout=20.0)

    names = [item["name"] for item in results]
    assert names == [
        "chat_nonstream", "messages_nonstream", "chat_sse", "messages_sse"
    ]
    failures = [item for item in results if not item.get("ok")]
    assert not failures, json.dumps(failures, ensure_ascii=False, indent=2)
    for item in results:
        assert item["ok"] is True
        assert item["detail"]["content"] == f"hello from {cpa.DEFAULT_MOCK_NAME}"
    assert results[2]["detail"]["termination"] == "[DONE]"
    assert results[3]["detail"]["termination"] == "message_stop"


def test_smoke_failure_writes_nonzero_evidence(tmp_path: Path) -> None:
    script = tmp_path / "bad-binary"
    _make_script(script, "import time\ntime.sleep(5)\n")
    output = tmp_path / "smoke-failure.json"

    assert cpa.smoke(output, binary=str(script)) == 1
    evidence = json.loads(output.read_text(encoding="utf-8"))
    assert evidence["ok"] is False
    assert "SHA256" in evidence["error"]
    assert evidence["requests"] == []


def test_smoke_success_writes_evidence(tmp_path: Path) -> None:
    output = tmp_path / "smoke-success.json"

    assert cpa.smoke(output, timeout=20.0) == 0
    evidence = json.loads(output.read_text(encoding="utf-8"))
    assert evidence["ok"] is True
    assert evidence["binary_sha256"] == cpa.EXPECTED_SHA256
    assert evidence["landlock_abi"] >= 4
    assert [item["name"] for item in evidence["requests"]] == [
        "chat_nonstream", "messages_nonstream", "chat_sse", "messages_sse"
    ]
    assert all(item["ok"] for item in evidence["requests"])
