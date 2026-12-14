#!/usr/bin/env python3
"""Zero-credential isolated launcher for the pinned official CLIProxyAPI (CPA) (minimal slice).

Boundaries (deliberately narrow):
  · Knows exactly one pinned binary and its SHA256; verified by streaming before execution, and never exec'd on mismatch.
  · Generates only a literal-loopback fake-upstream configuration; accepts neither a production configuration nor any real credential.
  · Run directory is 0700 and config is 0600; HOME/XDG/auth/kv/TMPDIR/cwd all point to private directories.
  · The child environment is rebuilt from an allowlist and does not inherit PGSTORE/GITSTORE/OBJECTSTORE/proxy/plugin variables.
  · Linux Landlock restricts only TCP connect and allows only the mock port; it does not claim to block UDP/DNS.
    If the ABI query or rule installation fails it reports an error explicitly and never silently relaxes.
  · Reclaims only the process group it started in its own session and never touches existing services; reports an error when reclamation is uncertain.

Usage:
    .venv/bin/python -B staging/cliproxyapi.py smoke \
        --output staging/results/cliproxyapi-smoke.json
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import hmac
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
STAGING_DIR = REPO_ROOT / "staging"
DEFAULT_BINARY = (
    STAGING_DIR
    / "cliproxyapi-official-v8.0.57-XQuw0c4S"
    / "binary"
    / "cli-proxy-api"
)
EXPECTED_SHA256 = "047e384525c93abe1c98cdf3769ed5b720f621030f9777254c2985c11904c985"

LOOPBACK_HOST = "127.0.0.1"
# Original gateway load-bearing 8000, legacy Node 8080, official legacy CPA 8317: never touch.
PROTECTED_PORTS = frozenset({8000, 8080, 8317})
DEFAULT_MODEL = "acct-a/mock-model"
DEFAULT_MOCK_NAME = "cliproxyapi-stage-mock"
FAKE_UPSTREAM_KEY = "sk-fake-mock-upstream"

MAX_LOG_BYTES = 512 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SSE_LINE_BYTES = 256 * 1024


class IsolationError(RuntimeError):
    """Isolated launch/restriction/probe failed; the caller must treat it as non-zero."""


class ProbeError(RuntimeError):
    """The real round trip did not meet the minimum criteria."""


# ---------------------------------------------------------------------------
# binary verification
# ---------------------------------------------------------------------------
def verify_binary(path: str | os.PathLike[str],
                  expected_sha256: str = EXPECTED_SHA256) -> str:
    """Verify the binary SHA256 by streaming; on mismatch raise IsolationError and never execute it."""
    target = Path(path)
    if not target.is_file():
        raise IsolationError(f"binary does not exist or is not a regular file: {target}")
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if not hmac.compare_digest(actual, expected_sha256):
        raise IsolationError(
            "binary SHA256 mismatch, refusing to execute: "
            f"expected={expected_sha256} actual={actual} path={target}"
        )
    return actual


# ---------------------------------------------------------------------------
# Ports and configuration
# ---------------------------------------------------------------------------
def validate_port(port: int, *, role: str,
                  exclude: frozenset[int] | set[int] = PROTECTED_PORTS) -> int:
    if not isinstance(port, int) or not (1 <= port <= 65535):
        raise IsolationError(f"{role} port is invalid: {port!r}")
    if port in exclude:
        raise IsolationError(
            f"{role} port {port} belongs to the protected/occupied set {sorted(exclude)}, refusing to use it"
        )
    return port


def pick_loopback_port(*, exclude: set[int] | frozenset[int] = (),
                       attempts: int = 100) -> int:
    """Ask the kernel for a free loopback port and exclude protected ports."""
    excluded = set(PROTECTED_PORTS) | set(exclude)
    for _ in range(attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((LOOPBACK_HOST, 0))
            port = int(sock.getsockname()[1])
        if port not in excluded:
            return port
    raise IsolationError("cannot find an available non-protected loopback port")


def build_mock_config(*, mock_port: int, cpa_port: int, auth_dir: Path,
                      kv_path: Path, client_key: str,
                      upstream_host: str = LOOPBACK_HOST) -> str:
    """Generate only a zero-credential, literal-loopback v8 configuration; any abnormal input is rejected outright."""
    validate_port(mock_port, role="mock")
    validate_port(cpa_port, role="CPA")
    if mock_port == cpa_port:
        raise IsolationError("mock and CPA ports must not be the same")
    if upstream_host != LOOPBACK_HOST:
        raise IsolationError(
            f"upstream must be literal {LOOPBACK_HOST}, refusing {upstream_host!r}"
        )
    if not client_key.startswith("sk-mock-"):
        raise IsolationError("client key must be a fake key generated by this tool (sk-mock- prefix)")
    if not Path(auth_dir).is_absolute() or not Path(kv_path).is_absolute():
        raise IsolationError("auth-dir / kv-store must be private absolute paths")

    return f"""# Generated by staging/cliproxyapi.py, only for zero-credential isolated smoke tests.
# Contains no real credentials and does not accept manual replacement.
config-version: 8
models:
  catalog: ""
  codex-catalog: ""
  devin-catalog: ""
server:
  host: "{LOOPBACK_HOST}"
  port: {cpa_port}
  response-compression:
    enabled: false
  discovery:
    enabled: false
  kv-store:
    disabled: false
    path: {json.dumps(str(kv_path))}
management:
  allow-remote: false
  secret-key: ""
  disable-control-panel: true
  disable-auto-update-panel: true
access:
  api-keys:
    - {json.dumps(client_key)}
routing:
  strategy: "round-robin"
  force-model-prefix: true
  retry:
    request-retry: 0
    max-retry-credentials: 0
    max-retry-interval: 0
  cooldown:
    disable-cooling: true
oauth:
  auth-dir: {json.dumps(str(auth_dir))}
api-keys:
  openai-compatibility:
    - name: "mock"
      prefix: "acct-a"
      base-url: "http://{LOOPBACK_HOST}:{mock_port}/v1"
      keys:
        - api-key: {json.dumps(FAKE_UPSTREAM_KEY)}
      models:
        - name: "mock-model"
          alias: "mock-model"
observability:
  logs:
    debug: false
    logging-to-file: false
    request-log: false
  usage:
    usage-statistics-enabled: false
  pprof:
    enable: false
plugins:
  enabled: false
"""


# ---------------------------------------------------------------------------
# Landlock: set in a separate Python child, then exec the pinned binary
# ---------------------------------------------------------------------------
_LANDLOCK_CREATE_RULESET = 444
_LANDLOCK_ADD_RULE = 445
_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_CREATE_RULESET_VERSION = 1
_LANDLOCK_RULE_NET_PORT = 2
_LANDLOCK_ACCESS_NET_CONNECT_TCP = 1 << 1
_PR_SET_NO_NEW_PRIVS = 38

# Must be a separate, single-threaded Python process: first prctl(NO_NEW_PRIVS), then install Landlock,
# finally exec. Do not use preexec_fn in the parent process (unsafe under multithreading).
_BOOTSTRAP = r'''
import ctypes, os, sys

SYS_CREATE = 444
SYS_ADD_RULE = 445
SYS_RESTRICT = 446
CREATE_VERSION = 1
RULE_NET_PORT = 2
ACCESS_NET_CONNECT_TCP = 1 << 1
PR_SET_NO_NEW_PRIVS = 38


def fail(message):
    sys.stderr.write("cliproxyapi-bootstrap: " + message + "\n")
    sys.stderr.flush()
    os._exit(125)


if len(sys.argv) != 4:
    fail("expected <binary> <config> <mock-port>")
binary, config, mock_port = sys.argv[1], sys.argv[2], int(sys.argv[3])

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
libc.prctl.restype = ctypes.c_int

abi = libc.syscall(SYS_CREATE, None, 0, CREATE_VERSION)
if abi < 0:
    fail("landlock ABI query failed: errno=%d" % ctypes.get_errno())
if abi < 4:
    fail("landlock ABI %d lacks TCP connect rules (need >= 4)" % abi)


class RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64),
                ("handled_access_net", ctypes.c_uint64)]


class NetPortAttr(ctypes.Structure):
    _fields_ = [("allowed_access", ctypes.c_uint64),
                ("port", ctypes.c_uint64)]


if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
    fail("prctl(NO_NEW_PRIVS) failed: errno=%d" % ctypes.get_errno())

ruleset = RulesetAttr(0, ACCESS_NET_CONNECT_TCP)
fd = libc.syscall(SYS_CREATE, ctypes.byref(ruleset), ctypes.sizeof(ruleset), 0)
if fd < 0:
    fail("landlock_create_ruleset failed: errno=%d" % ctypes.get_errno())

rule = NetPortAttr(ACCESS_NET_CONNECT_TCP, mock_port)
if libc.syscall(SYS_ADD_RULE, fd, RULE_NET_PORT, ctypes.byref(rule), 0) != 0:
    fail("landlock_add_rule(tcp:%d) failed: errno=%d"
         % (mock_port, ctypes.get_errno()))
if libc.syscall(SYS_RESTRICT, fd, 0) != 0:
    fail("landlock_restrict_self failed: errno=%d" % ctypes.get_errno())
os.close(fd)

os.execve(binary, [binary, "--config", config, "--local-model"], os.environ)
'''


def landlock_abi() -> int:
    """Query the Landlock ABI; raise IsolationError when unavailable (never silently relax)."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    abi = libc.syscall(
        _LANDLOCK_CREATE_RULESET, None, 0, _LANDLOCK_CREATE_RULESET_VERSION
    )
    if abi < 0:
        raise IsolationError(
            f"Landlock ABI query failed errno={ctypes.get_errno()}; refusing unconstrained launch"
        )
    return int(abi)


def require_landlock() -> int:
    abi = landlock_abi()
    if abi < 4:
        raise IsolationError(
            f"Landlock ABI={abi} does not support TCP connect rules (need >= 4); "
            "refusing to silently relax"
        )
    return abi


# ---------------------------------------------------------------------------
# Private environment and processes
# ---------------------------------------------------------------------------
def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _write_private(path: Path, text: str, mode: int = 0o600) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, mode)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, mode)


def _prepare_runtime(root: Path | None) -> tuple[Path, dict[str, Path]]:
    runtime = Path(tempfile.mkdtemp(prefix="cliproxyapi-isolated-",
                                    dir=str(root) if root else None))
    os.chmod(runtime, 0o700)
    dirs: dict[str, Path] = {}
    for name in ("home", "xdg-config", "xdg-data", "xdg-cache", "xdg-state",
                 "xdg-run", "auth", "logs", "tmp", "work"):
        dirs[name] = _private_dir(runtime / name)
    return runtime, dirs


def build_child_env(runtime: Path, dirs: dict[str, Path]) -> dict[str, str]:
    """Keep only necessary items; HOME/XDG/TMPDIR point to private directories and proxy/PGSTORE etc. are not inherited."""
    env: dict[str, str] = {}
    for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"):
        value = os.environ.get(key)
        if value:
            env[key] = value
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.update({
        "HOME": str(dirs["home"]),
        "XDG_CONFIG_HOME": str(dirs["xdg-config"]),
        "XDG_DATA_HOME": str(dirs["xdg-data"]),
        "XDG_CACHE_HOME": str(dirs["xdg-cache"]),
        "XDG_STATE_HOME": str(dirs["xdg-state"]),
        "XDG_RUNTIME_DIR": str(dirs["xdg-run"]),
        "TMPDIR": str(dirs["tmp"]),
        "TMP": str(dirs["tmp"]),
        "TEMP": str(dirs["tmp"]),
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    })
    return env


class _BoundedLog:
    """Write child-process output to disk with a bound; keep draining after the cap so the child does not block on writes."""

    def __init__(self, stream, path: Path, cap: int = MAX_LOG_BYTES) -> None:
        self._stream = stream
        self.path = path
        self.cap = cap
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                written = 0
                while True:
                    chunk = self._stream.read(65536)
                    if not chunk:
                        break
                    if written < self.cap:
                        take = min(self.cap - written, len(chunk))
                        handle.write(chunk[:take])
                        handle.flush()
                        written += take
        except Exception:
            pass

    def join(self, timeout: float = 5.0) -> None:
        self._thread.join(timeout)
        try:
            self._stream.close()
        except Exception:
            pass


def _tail_file(path: Path, limit: int = 4096) -> str:
    try:
        data = path.read_bytes()[-limit:]
    except OSError as exc:
        return f"<cannot read log {path}: {exc}>"
    return data.decode("utf-8", errors="replace")


def _wait_ready(proc: subprocess.Popen, port: int, timeout: float,
                log_path: Path, name: str) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            raise IsolationError(
                f"{name} failed to start: process already exited rc={code}; log tail:\n"
                f"{_tail_file(log_path)}"
            )
        try:
            with socket.create_connection((LOOPBACK_HOST, port), timeout=0.25):
                return
        except OSError as exc:
            last_error = exc
            time.sleep(0.05)
    raise IsolationError(
        f"{name} not ready within {timeout:.1f}s ({LOOPBACK_HOST}:{port}, "
        f"last_error={last_error}); log tail:\n{_tail_file(log_path)}"
    )


def _stop(proc: subprocess.Popen | None, name: str) -> None:
    """Reclaim the whole group of this run's own session; never kill by port or process name."""
    if proc is None:
        return

    def group_exists() -> bool:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return False
        return True

    # Keep this isolation tool dependent on the standard library only; do not pull in the production wrapper's YAML/configuration modules.
    # Like the managed wrapper, poll reclaims the group leader, but success also requires confirming that all descendants in the same group have exited.
    try:
        if proc.poll() is not None and not group_exists():
            return
        for sig, timeout in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 2.0)):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + timeout
            while True:
                if proc.poll() is not None and not group_exists():
                    return
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
    except OSError:
        raise IsolationError(f"{name} own process group state unknown; keeping the run directory, check process permissions") from None
    raise IsolationError(f"{name} own process group reclamation incomplete; keeping the run directory, confirm the processes before retrying")


@dataclass
class Stack:
    binary: Path
    binary_sha256: str
    mock_port: int
    mock_internal_port: int
    cpa_port: int
    runtime_dir: Path
    config_path: Path
    client_key: str
    model: str
    mock_name: str
    mock_proc: subprocess.Popen
    cpa_proc: subprocess.Popen
    cpa_log: Path
    mock_log: Path
    _readers: tuple[_BoundedLog, ...]

    @property
    def base_url(self) -> str:
        return f"http://{LOOPBACK_HOST}:{self.cpa_port}"

    def log_tail(self, limit: int = 4096) -> str:
        return _tail_file(self.cpa_log, limit)

    def probe(self, *, timeout: float = 15.0) -> list[dict]:
        return probe_roundtrips(
            self.base_url, self.client_key, self.model,
            expected_text=f"hello from {self.mock_name}", timeout=timeout,
        )


@contextlib.contextmanager
def run_isolated(*, binary: str | os.PathLike[str] = DEFAULT_BINARY,
                 expected_sha256: str = EXPECTED_SHA256,
                 runtime_root: str | os.PathLike[str] | None = None,
                 startup_timeout: float = 25.0,
                 startup_ready: bool = True,
                 keep_runtime: bool = False,
                 mock_name: str = DEFAULT_MOCK_NAME,
                 model: str = DEFAULT_MODEL):
    """Start the existing mock + a real CPA constrained by Landlock, and guarantee that only its own processes are cleaned up."""
    binary_path = Path(binary)
    actual_sha = verify_binary(binary_path, expected_sha256)
    require_landlock()

    root = Path(runtime_root) if runtime_root else None
    if root is not None:
        _private_dir(root)

    runtime: Path | None = None
    cpa_proc: subprocess.Popen | None = None
    mock_proc: subprocess.Popen | None = None
    readers: list[_BoundedLog] = []
    try:
        runtime, dirs = _prepare_runtime(root)
        # CPA connects directly to the existing mock; Landlock allows only this one mock port.
        mock_port = pick_loopback_port()
        cpa_port = pick_loopback_port(exclude={mock_port})
        # Compatible with the public Stack fields: there is no second mock service, and the two fields are equal.
        mock_internal_port = mock_port
        client_key = f"sk-mock-client-{uuid.uuid4().hex}"
        config_path = runtime / "config.yaml"
        _write_private(config_path, build_mock_config(
            mock_port=mock_port, cpa_port=cpa_port,
            auth_dir=dirs["auth"], kv_path=runtime / "kv.db",
            client_key=client_key,
        ))
        env = build_child_env(runtime, dirs)
        mock_log = dirs["logs"] / "mock.log"
        cpa_log = dirs["logs"] / "cpa.log"

        mock_proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "orchestra.mock_upstream",
             "--host", LOOPBACK_HOST, "--port", str(mock_port),
             "--name", mock_name],
            cwd=str(REPO_ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        readers.append(_BoundedLog(mock_proc.stderr, mock_log))
        _wait_ready(mock_proc, mock_port, 10.0, mock_log, "mock upstream")

        cpa_proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", _BOOTSTRAP,
             str(binary_path), str(config_path), str(mock_port)],
            cwd=str(dirs["work"]), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        readers.append(_BoundedLog(cpa_proc.stdout, cpa_log))
        if startup_ready:
            _wait_ready(cpa_proc, cpa_port, startup_timeout, cpa_log, "CPA")

        stack = Stack(
            binary=binary_path, binary_sha256=actual_sha,
            mock_port=mock_port, mock_internal_port=mock_internal_port,
            cpa_port=cpa_port,
            runtime_dir=runtime, config_path=config_path,
            client_key=client_key, model=model, mock_name=mock_name,
            mock_proc=mock_proc, cpa_proc=cpa_proc,
            cpa_log=cpa_log, mock_log=mock_log, _readers=tuple(readers),
        )
        yield stack
    finally:
        # Even if reclaiming one group fails, still try the other owned resources; the run directory is not deleted on failure.
        with contextlib.ExitStack() as cleanup:
            for reader in readers:
                cleanup.callback(reader.join)
            cleanup.callback(_stop, mock_proc, "mock upstream")
            cleanup.callback(_stop, cpa_proc, "CPA")
        if runtime is not None and not keep_runtime:
            shutil.rmtree(runtime, ignore_errors=True)


# ---------------------------------------------------------------------------
# Minimal real HTTP / SSE round trip
# ---------------------------------------------------------------------------
def _connection(base_url: str, timeout: float) -> tuple[http.client.HTTPConnection,
                                                         str]:
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname != LOOPBACK_HOST:
        raise ProbeError(f"only literal loopback HTTP is allowed, refusing {base_url!r}")
    return http.client.HTTPConnection(parsed.hostname, parsed.port or 80,
                                      timeout=timeout), base_url


def _headers(key: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
    }


def _read_bounded(response: http.client.HTTPResponse,
                  cap: int = MAX_RESPONSE_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > cap:
            raise ProbeError(f"response body exceeds the {cap}-byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _post_json(base_url: str, path: str, payload: dict, key: str,
               timeout: float) -> tuple[int, bytes]:
    conn, _ = _connection(base_url, timeout)
    try:
        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"),
                     headers=_headers(key))
        response = conn.getresponse()
        return response.status, _read_bounded(response)
    finally:
        conn.close()


def _post_sse(base_url: str, path: str, payload: dict, key: str,
              timeout: float) -> tuple[int, list[str]]:
    conn, _ = _connection(base_url, timeout)
    try:
        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"),
                     headers=_headers(key))
        response = conn.getresponse()
        if response.status != 200:
            body = _read_bounded(response)
            raise ProbeError(f"HTTP {response.status}: {body[:500]!r}")
        lines: list[str] = []
        total = 0
        while True:
            # Use HTTPResponse.readline(), which handles chunked decoding; reading fp directly would
            # treat chunk boundaries as body and wait until EOF on a keep-alive connection.
            line = response.readline(MAX_SSE_LINE_BYTES + 1)
            if not line:
                break
            if len(line) > MAX_SSE_LINE_BYTES:
                raise ProbeError("a single SSE line exceeds the limit")
            total += len(line)
            if total > MAX_RESPONSE_BYTES:
                raise ProbeError(f"total SSE bytes exceed the {MAX_RESPONSE_BYTES} limit")
            text_line = line.decode("utf-8", errors="replace").rstrip("\r\n")
            lines.append(text_line)
            # Stop as soon as the terminal event arrives; do not rely on the server closing the keep-alive connection.
            if text_line.strip() == "data: [DONE]":
                break
            if text_line.startswith("event:"):
                if text_line[6:].strip() == "message_stop":
                    break
            elif text_line.startswith("data:"):
                payload = text_line[5:].strip()
                if payload and payload != "[DONE]":
                    try:
                        item = json.loads(payload)
                    except json.JSONDecodeError:
                        item = None
                    if isinstance(item, dict) and item.get("type") == "message_stop":
                        break
        return response.status, lines
    finally:
        conn.close()


def _json_body(raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProbeError(f"response is not JSON: {raw[:500]!r}") from exc
    if not isinstance(body, dict):
        raise ProbeError(f"response JSON is not an object: {type(body).__name__}")
    return body


def _sse_events(lines: list[str]) -> tuple[list[str], list[object], bool]:
    events: list[str] = []
    data: list[object] = []
    done = False
    for line in lines:
        if line.startswith("event:"):
            events.append(line[6:].strip())
        elif line.startswith("data:"):
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
                continue
            try:
                data.append(json.loads(payload))
            except json.JSONDecodeError:
                continue
    return events, data, done


def _probe_chat_nonstream(base_url: str, key: str, model: str,
                          expected: str, timeout: float) -> dict:
    status, raw = _post_json(base_url, "/v1/chat/completions", {
        "model": model, "max_tokens": 64, "stream": False,
        "messages": [{"role": "user", "content": "ping"}],
    }, key, timeout)
    if status != 200:
        raise ProbeError(f"HTTP {status}: {raw[:500]!r}")
    body = _json_body(raw)
    try:
        choice = body["choices"][0]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProbeError(f"chat response shape mismatch: {body}") from exc
    if expected not in str(content):
        raise ProbeError(f"chat body does not contain {expected!r}: {content!r}")
    if choice.get("finish_reason") != "stop":
        raise ProbeError(f"chat finish_reason abnormal: {choice.get('finish_reason')!r}")
    return {"status": status, "content": content,
            "finish_reason": choice.get("finish_reason")}


def _probe_messages_nonstream(base_url: str, key: str, model: str,
                              expected: str, timeout: float) -> dict:
    status, raw = _post_json(base_url, "/v1/messages", {
        "model": model, "max_tokens": 64, "stream": False,
        "messages": [{"role": "user", "content": "ping"}],
    }, key, timeout)
    if status != 200:
        raise ProbeError(f"HTTP {status}: {raw[:500]!r}")
    body = _json_body(raw)
    blocks = body.get("content")
    if not isinstance(blocks, list):
        raise ProbeError(f"messages response shape mismatch: {body}")
    text = "".join(str(b.get("text", "")) for b in blocks
                   if isinstance(b, dict) and b.get("type") == "text")
    if expected not in text:
        raise ProbeError(f"messages body does not contain {expected!r}: {text!r}")
    if body.get("stop_reason") != "end_turn":
        raise ProbeError(f"messages stop_reason abnormal: {body.get('stop_reason')!r}")
    return {"status": status, "content": text,
            "stop_reason": body.get("stop_reason")}


def _probe_chat_sse(base_url: str, key: str, model: str,
                    expected: str, timeout: float) -> dict:
    status, lines = _post_sse(base_url, "/v1/chat/completions", {
        "model": model, "max_tokens": 64, "stream": True,
        "messages": [{"role": "user", "content": "ping"}],
    }, key, timeout)
    _events, data, done = _sse_events(lines)
    text = ""
    for item in data:
        if not isinstance(item, dict):
            continue
        for choice in item.get("choices") or []:
            piece = (choice.get("delta") or {}).get("content")
            if piece:
                text += str(piece)
    if expected not in text:
        raise ProbeError(
            f"chat SSE body does not contain {expected!r}: {text!r}; tail={lines[-20:]!r}"
        )
    if not done:
        raise ProbeError(
            "chat SSE lacks the terminal event data: [DONE]; "
            f"tail={lines[-40:]!r}"
        )
    return {"status": status, "content": text,
            "termination": "[DONE]", "lines": len(lines)}


def _probe_messages_sse(base_url: str, key: str, model: str,
                        expected: str, timeout: float) -> dict:
    status, lines = _post_sse(base_url, "/v1/messages", {
        "model": model, "max_tokens": 64, "stream": True,
        "messages": [{"role": "user", "content": "ping"}],
    }, key, timeout)
    events, data, _done = _sse_events(lines)
    text = ""
    for item in data:
        if not isinstance(item, dict):
            continue
        delta = item.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "text_delta":
            text += str(delta.get("text", ""))
    if expected not in text:
        raise ProbeError(
            f"messages SSE body does not contain {expected!r}: {text!r}; tail={lines[-20:]!r}"
        )
    has_stop = "message_stop" in events or any(
        isinstance(item, dict) and item.get("type") == "message_stop"
        for item in data
    )
    if not has_stop:
        raise ProbeError(
            f"messages SSE lacks the terminal event message_stop; tail={lines[-40:]!r}"
        )
    return {"status": status, "content": text,
            "termination": "message_stop", "lines": len(lines)}


def probe_roundtrips(base_url: str, client_key: str, model: str, *,
                     expected_text: str, timeout: float = 15.0) -> list[dict]:
    """Real four-way run: chat/messages x non-streaming/SSE; each item is recorded independently and failures are not masked."""
    checks = (
        ("chat_nonstream", _probe_chat_nonstream),
        ("messages_nonstream", _probe_messages_nonstream),
        ("chat_sse", _probe_chat_sse),
        ("messages_sse", _probe_messages_sse),
    )
    results: list[dict] = []
    for name, func in checks:
        try:
            detail = func(base_url, client_key, model, expected_text, timeout)
            results.append({"name": name, "ok": True, "detail": detail})
        except Exception as exc:  # probe failures must leave per-item evidence
            results.append({
                "name": name, "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            })
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _write_evidence(path: Path, evidence: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".tmp-{os.getpid()}")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(evidence, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    finally:
        if temp.exists():
            os.replace(temp, path)


def smoke(output: Path | None = None, *, binary: str = str(DEFAULT_BINARY),
          timeout: float = 15.0) -> int:
    output = output or (STAGING_DIR / "results" / "cliproxyapi-smoke.json")
    evidence: dict = {
        "ok": False,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "binary": str(binary),
        "expected_sha256": EXPECTED_SHA256,
        "requests": [],
    }
    try:
        with run_isolated(binary=binary) as stack:
            evidence.update({
                "binary_sha256": stack.binary_sha256,
                "mock_port": stack.mock_port,
                "cpa_port": stack.cpa_port,
                "model": stack.model,
                "landlock_abi": landlock_abi(),
                "requests": stack.probe(timeout=timeout),
            })
            evidence["ok"] = all(item.get("ok") for item in evidence["requests"])
            if not evidence["ok"]:
                evidence["cpa_log_tail"] = stack.log_tail()
    except Exception as exc:
        evidence["ok"] = False
        evidence["error"] = f"{type(exc).__name__}: {exc}"
    _write_evidence(output, evidence)
    return 0 if evidence.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cliproxyapi-stage")
    sub = parser.add_subparsers(dest="command", required=True)
    smoke_parser = sub.add_parser("smoke", help="start mock + isolated real CPA and do the minimal round trip")
    smoke_parser.add_argument(
        "--output", type=Path,
        default=STAGING_DIR / "results" / "cliproxyapi-smoke.json",
        help="JSON evidence output path (also written on failure)",
    )
    smoke_parser.add_argument("--binary", default=str(DEFAULT_BINARY))
    smoke_parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)
    if args.command == "smoke":
        return smoke(args.output, binary=args.binary, timeout=args.timeout)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
