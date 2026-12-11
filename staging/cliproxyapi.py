#!/usr/bin/env python3
"""固定版官方 CLIProxyAPI（CPA）的零凭据隔离启动工具（最小切片）。

边界（刻意做窄）：
  · 只认识一个固定 binary 及其 SHA256；执行前流式核验，不匹配绝不 exec。
  · 只生成 literal-loopback 的假上游配置，不接受生产配置或任何真实凭据。
  · 运行目录 0700、config 0600，HOME/XDG/auth/kv/TMPDIR/cwd 全部指向私有目录。
  · 子进程环境用白名单重建，不继承 PGSTORE/GITSTORE/OBJECTSTORE/代理/插件变量。
  · Linux Landlock 只限制 TCP connect，且只放行 mock 端口；不声称拦截 UDP/DNS。
    ABI 查询或规则安装失败时明确报错，绝不静默放宽。
  · 只回收自己以独立 session 启动的进程组，不碰既有服务；回收不明时报错。

用法：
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
# 原网关承重 8000、旧 Node 8080、官方旧 CPA 8317：一律不碰。
PROTECTED_PORTS = frozenset({8000, 8080, 8317})
DEFAULT_MODEL = "acct-a/mock-model"
DEFAULT_MOCK_NAME = "cliproxyapi-stage-mock"
FAKE_UPSTREAM_KEY = "sk-fake-mock-upstream"

MAX_LOG_BYTES = 512 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SSE_LINE_BYTES = 256 * 1024


class IsolationError(RuntimeError):
    """隔离启动/约束/探针失败；调用方必须按非 0 处理。"""


class ProbeError(RuntimeError):
    """真实往返未满足最小判据。"""


# ---------------------------------------------------------------------------
# binary 核验
# ---------------------------------------------------------------------------
def verify_binary(path: str | os.PathLike[str],
                  expected_sha256: str = EXPECTED_SHA256) -> str:
    """流式核验 binary SHA256；不匹配抛 IsolationError，绝不执行它。"""
    target = Path(path)
    if not target.is_file():
        raise IsolationError(f"binary 不存在或不是普通文件：{target}")
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if not hmac.compare_digest(actual, expected_sha256):
        raise IsolationError(
            "binary SHA256 不匹配，拒绝执行："
            f"expected={expected_sha256} actual={actual} path={target}"
        )
    return actual


# ---------------------------------------------------------------------------
# 端口与配置
# ---------------------------------------------------------------------------
def validate_port(port: int, *, role: str,
                  exclude: frozenset[int] | set[int] = PROTECTED_PORTS) -> int:
    if not isinstance(port, int) or not (1 <= port <= 65535):
        raise IsolationError(f"{role} 端口非法：{port!r}")
    if port in exclude:
        raise IsolationError(
            f"{role} 端口 {port} 属于受保护/已占用集合 {sorted(exclude)}，拒绝使用"
        )
    return port


def pick_loopback_port(*, exclude: set[int] | frozenset[int] = (),
                       attempts: int = 100) -> int:
    """向内核要一个空闲 loopback 端口，并排除受保护端口。"""
    excluded = set(PROTECTED_PORTS) | set(exclude)
    for _ in range(attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((LOOPBACK_HOST, 0))
            port = int(sock.getsockname()[1])
        if port not in excluded:
            return port
    raise IsolationError("无法找到可用的非受保护 loopback 端口")


def build_mock_config(*, mock_port: int, cpa_port: int, auth_dir: Path,
                      kv_path: Path, client_key: str,
                      upstream_host: str = LOOPBACK_HOST) -> str:
    """只生成零凭据、literal-loopback 的 v8 配置；任何异常输入直接拒绝。"""
    validate_port(mock_port, role="mock")
    validate_port(cpa_port, role="CPA")
    if mock_port == cpa_port:
        raise IsolationError("mock 与 CPA 端口不能相同")
    if upstream_host != LOOPBACK_HOST:
        raise IsolationError(
            f"上游必须是 literal {LOOPBACK_HOST}，拒绝 {upstream_host!r}"
        )
    if not client_key.startswith("sk-mock-"):
        raise IsolationError("客户端 key 必须是本工具生成的假 key（sk-mock- 前缀）")
    if not Path(auth_dir).is_absolute() or not Path(kv_path).is_absolute():
        raise IsolationError("auth-dir / kv-store 必须是私有绝对路径")

    return f"""# 由 staging/cliproxyapi.py 生成，仅用于零凭据隔离冒烟。
# 不包含任何真实凭据，也不接受手工替换。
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
# Landlock：在独立 Python child 里设置，然后 exec 固定 binary
# ---------------------------------------------------------------------------
_LANDLOCK_CREATE_RULESET = 444
_LANDLOCK_ADD_RULE = 445
_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_CREATE_RULESET_VERSION = 1
_LANDLOCK_RULE_NET_PORT = 2
_LANDLOCK_ACCESS_NET_CONNECT_TCP = 1 << 1
_PR_SET_NO_NEW_PRIVS = 38

# 必须是独立的、单线程 Python 进程：先 prctl(NO_NEW_PRIVS)，再装 Landlock，
# 最后 exec。不要在父进程用 preexec_fn（多线程下不安全）。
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
    """查询 Landlock ABI；不可用时抛 IsolationError（不静默放宽）。"""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    abi = libc.syscall(
        _LANDLOCK_CREATE_RULESET, None, 0, _LANDLOCK_CREATE_RULESET_VERSION
    )
    if abi < 0:
        raise IsolationError(
            f"Landlock ABI 查询失败 errno={ctypes.get_errno()}；拒绝无约束启动"
        )
    return int(abi)


def require_landlock() -> int:
    abi = landlock_abi()
    if abi < 4:
        raise IsolationError(
            f"Landlock ABI={abi} 不支持 TCP connect 规则（需要 >= 4）；"
            "拒绝静默放宽"
        )
    return abi


# ---------------------------------------------------------------------------
# 私有环境与进程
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
    """只保留必要项；HOME/XDG/TMPDIR 指向私有目录，代理/PGSTORE 等不继承。"""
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
    """把子进程输出有界落盘；超出上限后继续 drain，避免子进程写阻塞。"""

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
        return f"<无法读取日志 {path}: {exc}>"
    return data.decode("utf-8", errors="replace")


def _wait_ready(proc: subprocess.Popen, port: int, timeout: float,
                log_path: Path, name: str) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            raise IsolationError(
                f"{name} 启动失败：进程已退出 rc={code}；日志尾部：\n"
                f"{_tail_file(log_path)}"
            )
        try:
            with socket.create_connection((LOOPBACK_HOST, port), timeout=0.25):
                return
        except OSError as exc:
            last_error = exc
            time.sleep(0.05)
    raise IsolationError(
        f"{name} 在 {timeout:.1f}s 内未就绪（{LOOPBACK_HOST}:{port}，"
        f"last_error={last_error}）；日志尾部：\n{_tail_file(log_path)}"
    )


def _stop(proc: subprocess.Popen | None, name: str) -> None:
    """回收本次独立 session 的整组；不按端口或进程名查杀。"""
    if proc is None:
        return

    def group_exists() -> bool:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return False
        return True

    # 保持本隔离工具只依赖标准库，不引入生产 wrapper 的 YAML／配置模块。
    # 与受管 wrapper 一样，poll 回收组长，但成功还须确认同组后代全部退出。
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
        raise IsolationError(f"{name} 自有进程组状态未知；保留运行目录，检查进程权限") from None
    raise IsolationError(f"{name} 自有进程组回收未完成；保留运行目录，确认进程后再重试")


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
    """启动既有 mock + 受 Landlock 约束的真实 CPA，并保证只清理自己的进程。"""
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
        # CPA 直接连既有 mock；Landlock 只放行这一个 mock 端口。
        mock_port = pick_loopback_port()
        cpa_port = pick_loopback_port(exclude={mock_port})
        # 兼容公开 Stack 字段：不存在第二个 mock 服务，两个字段相等。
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
        _wait_ready(mock_proc, mock_port, 10.0, mock_log, "mock 上游")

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
        # 即使某一组回收失败，也尝试其他自有资源；失败时不删除运行目录。
        with contextlib.ExitStack() as cleanup:
            for reader in readers:
                cleanup.callback(reader.join)
            cleanup.callback(_stop, mock_proc, "mock 上游")
            cleanup.callback(_stop, cpa_proc, "CPA")
        if runtime is not None and not keep_runtime:
            shutil.rmtree(runtime, ignore_errors=True)


# ---------------------------------------------------------------------------
# 真实 HTTP / SSE 最小往返
# ---------------------------------------------------------------------------
def _connection(base_url: str, timeout: float) -> tuple[http.client.HTTPConnection,
                                                         str]:
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname != LOOPBACK_HOST:
        raise ProbeError(f"只允许 literal loopback HTTP，拒绝 {base_url!r}")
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
            raise ProbeError(f"响应体超过 {cap} 字节上限")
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
            # 用 HTTPResponse.readline()，它负责 chunked 解码；直接读 fp 会
            # 把 chunk 边界当成正文，并且在 keep-alive 连接上一直等到 EOF。
            line = response.readline(MAX_SSE_LINE_BYTES + 1)
            if not line:
                break
            if len(line) > MAX_SSE_LINE_BYTES:
                raise ProbeError("SSE 单行超过上限")
            total += len(line)
            if total > MAX_RESPONSE_BYTES:
                raise ProbeError(f"SSE 总字节超过 {MAX_RESPONSE_BYTES} 上限")
            text_line = line.decode("utf-8", errors="replace").rstrip("\r\n")
            lines.append(text_line)
            # 终止事件到达即停，不依赖服务端关闭 keep-alive 连接。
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
        raise ProbeError(f"响应不是 JSON：{raw[:500]!r}") from exc
    if not isinstance(body, dict):
        raise ProbeError(f"响应 JSON 不是对象：{type(body).__name__}")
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
        raise ProbeError(f"chat 响应形状不符：{body}") from exc
    if expected not in str(content):
        raise ProbeError(f"chat 正文不含 {expected!r}: {content!r}")
    if choice.get("finish_reason") != "stop":
        raise ProbeError(f"chat finish_reason 异常：{choice.get('finish_reason')!r}")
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
        raise ProbeError(f"messages 响应形状不符：{body}")
    text = "".join(str(b.get("text", "")) for b in blocks
                   if isinstance(b, dict) and b.get("type") == "text")
    if expected not in text:
        raise ProbeError(f"messages 正文不含 {expected!r}: {text!r}")
    if body.get("stop_reason") != "end_turn":
        raise ProbeError(f"messages stop_reason 异常：{body.get('stop_reason')!r}")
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
            f"chat SSE 正文不含 {expected!r}: {text!r}; tail={lines[-20:]!r}"
        )
    if not done:
        raise ProbeError(
            "chat SSE 缺少终止事件 data: [DONE]; "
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
            f"messages SSE 正文不含 {expected!r}: {text!r}; tail={lines[-20:]!r}"
        )
    has_stop = "message_stop" in events or any(
        isinstance(item, dict) and item.get("type") == "message_stop"
        for item in data
    )
    if not has_stop:
        raise ProbeError(
            f"messages SSE 缺少终止事件 message_stop; tail={lines[-40:]!r}"
        )
    return {"status": status, "content": text,
            "termination": "message_stop", "lines": len(lines)}


def probe_roundtrips(base_url: str, client_key: str, model: str, *,
                     expected_text: str, timeout: float = 15.0) -> list[dict]:
    """真实 4 连：chat/messages × 非流式/SSE；每项独立记录，失败不掩盖。"""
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
        except Exception as exc:  # 探针失败必须逐项落证据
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
    smoke_parser = sub.add_parser("smoke", help="启动 mock + 隔离真实 CPA 并做最小往返")
    smoke_parser.add_argument(
        "--output", type=Path,
        default=STAGING_DIR / "results" / "cliproxyapi-smoke.json",
        help="JSON 证据落盘路径（失败也会写）",
    )
    smoke_parser.add_argument("--binary", default=str(DEFAULT_BINARY))
    smoke_parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)
    if args.command == "smoke":
        return smoke(args.output, binary=args.binary, timeout=args.timeout)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
