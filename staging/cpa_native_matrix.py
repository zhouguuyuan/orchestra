#!/usr/bin/env python3
"""Zero-credential native Google (antigravity) protocol matrix for the official CPA binary.

Deliberately narrow scope:
  * Reuse staging/cliproxyapi.py for pinned binary SHA256 verification, private runtime directories,
    allowlisted child environments, Landlock TCP-connect restrictions and bounded logs.
  * Add only two fake antigravity auth files with isolated prefixes and
    a fake model catalog; run a bounded loopback fake CloudCode upstream in this file.
  * Clients use Anthropic `/v1/messages`; upstream uses CPA
    `POST /v1internal:generateContent` and
    `POST /v1internal:streamGenerateContent?alt=sse` without OpenAI compatibility transport.
  * All credentials are synthetic values with the `fake-` prefix; Landlock allows only the mock port, so CPA cannot
    connect to external addresses, including Google OAuth/CloudCode.
  * Persist evidence and exit nonzero on any failure; missing evidence is never skip/pass.

Source anchors, read-only without Go changes:
  · internal/runtime/executor/antigravity_executor.go
      antigravityBaseURLDaily / antigravityGeneratePath / antigravityStreamPath
  · internal/runtime/executor/antigravity_executor_request.go
      resolveCustomAntigravityBaseURL(auth Metadata.base_url)
  · internal/runtime/executor/antigravity_executor_auth.go
      Read access_token / expired / project_id
  · internal/watcher/synthesizer/file.go
      Map top-level type / prefix / metadata base_url
  · internal/signature/gemini_validation.go
      Gemini 3.x field-2 -> Validate field-1 protobuf thoughtSignature shape

Usage:
    .venv/bin/python -B staging/cpa_native_matrix.py \
        --output staging/results/cpa-native-matrix.json
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.client
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

try:  # Direct script execution already places staging in sys.path[0].
    import cliproxyapi as cpa
except ModuleNotFoundError:  # pragma: no cover - Exceptional import path only.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import cliproxyapi as cpa

REPO_ROOT = Path(__file__).resolve().parent.parent
STAGING_DIR = REPO_ROOT / "staging"
DEFAULT_OUTPUT = STAGING_DIR / "results" / "cpa-native-matrix.json"

# Fake model: its name contains "gemini"so source takes the native Gemini signature/replay branch, but it is not
# a current public Google model identity; evidence also uses only this synthetic ID.
FAKE_MODEL = "ag-native-fake-gemini"
PREFIX_A = "ag-a"
PREFIX_B = "ag-b"
PROJECT_A = "fake-project-ag-a"
PROJECT_B = "fake-project-ag-b"
FAKE_ACCESS_A = "fake-ag-access-token-a"
FAKE_ACCESS_B = "fake-ag-access-token-b"
FAKE_REFRESH_A = "fake-ag-refresh-token-a"
FAKE_REFRESH_B = "fake-ag-refresh-token-b"
FAKE_EXPIRED = "2099-01-01T00:00:00Z"

CLIENT_KEY_PREFIX = "sk-mock-native-"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SSE_LINE_BYTES = 256 * 1024
MAX_MOCK_BODY_BYTES = 1024 * 1024
MAX_MOCK_REQUESTS = 96

MATRIX_MARKERS = {
    "text_nonstream": "[matrix:text:nonstream]",
    "text_stream": "[matrix:text:stream]",
    "tools_call": "[matrix:tools:call]",
    "tools_result": "[matrix:tools:result]",
    "thinking_call": "[matrix:thinking:call]",
    "thinking_replay": "[matrix:thinking:replay]",
    "isolation": "[matrix:isolation]",
    "wrong_prefix": "[matrix:prefix:wrong]",
    "status_401": "[matrix:status:401]",
    "status_429": "[matrix:status:429]",
    "status_500": "[matrix:status:500]",
    "stream_cut": "[matrix:stream:cut]",
}

REQUIRED_CASES = (
    "native_google_to_anthropic_nonstream",
    "native_google_to_anthropic_sse",
    "two_tool_use_and_tool_result_roundtrip",
    "thinking_signature_history_replay",
    "two_isolated_prefixes",
    "wrong_prefix_rejected_without_upstream",
    "upstream_401_not_success",
    "upstream_429_not_success",
    "upstream_500_not_success",
    "truncated_sse_not_success",
)


class MatrixError(RuntimeError):
    """Matrix prerequisite/evidence-integrity failure; callers must treat it as nonzero."""


# ---------------------------------------------------------------------------
# Synthetic Gemini thoughtSignature shape accepted by source; not issued by Google.
# ---------------------------------------------------------------------------
def _pb_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _pb_bytes(field_number: int, payload: bytes) -> bytes:
    if not (1 <= field_number <= 15):
        raise MatrixError(f"Protobuf field is out of range: {field_number}")
    return bytes([(field_number << 3) | 2]) + _pb_varint(len(payload)) + payload


def build_fake_gemini_signature() -> str:
    """Construct the Gemini 3.x field-2 / field-1> shape accepted by the source validator.

    Shape only: inner payload byte 0x01 satisfies
    `isLikelyGeminiOpaquePayload`; the outer layer is a source-accepted single-record
    protobuf field-2 envelope. This is not a genuine Google-issued/encrypted signature; documentation and
    evidence must never claim real Google signature verification.
    """
    inner_payload = bytes([0x01, 0x00, 0x11, 0x22, 0x33, 0x44])
    inner = _pb_bytes(1, inner_payload)
    outer = _pb_bytes(2, inner)
    return base64.b64encode(outer).decode("ascii")


FAKE_GEMINI_SIGNATURE = build_fake_gemini_signature()
CARRIER_PREFIX = "cpa-gemini-carrier-v1:"


# ---------------------------------------------------------------------------
# Configuration / auth / model catalog: no real credentials.
# ---------------------------------------------------------------------------
def _require_absolute(path: str | os.PathLike[str], role: str) -> Path:
    target = Path(path)
    if not target.is_absolute():
        raise MatrixError(f"{role} Must be a private absolute path: {target}")
    return target


def build_native_config(*, mock_port: int, cpa_port: int, auth_dir: Path,
                        kv_path: Path, catalog_path: Path,
                        client_key: str) -> str:
    """Generate v8 configuration containing only literal loopback and private absolute paths."""
    cpa.validate_port(mock_port, role="mock")
    cpa.validate_port(cpa_port, role="CPA")
    if mock_port == cpa_port:
        raise MatrixError("Mock and CPA ports must differ")
    if not client_key.startswith(CLIENT_KEY_PREFIX):
        raise MatrixError(
            f"Client key must be a fake key generated by this tool ({CLIENT_KEY_PREFIX} prefix)"
        )
    for role, path in (("auth-dir", auth_dir), ("kv-store", kv_path),
                       ("catalog", catalog_path)):
        _require_absolute(path, role)
    if cpa.LOOPBACK_HOST != "127.0.0.1":  # pragma: no cover - Defensive assertion.
        raise MatrixError("This tool supports only literal 127.0.0.1")

    return f"""# Generated by staging/cpa_native_matrix.py for the zero-credential native Google protocol matrix only.
# Contains no real credentials and does not accept manual replacements.
config-version: 8
models:
  catalog: {json.dumps(str(catalog_path))}
  codex-catalog: ""
  devin-catalog: ""
server:
  host: "{cpa.LOOPBACK_HOST}"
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
upstream:
  claude:
    # Evidence needs the actual model ID; default cloaking would turn ag-a/<model> into a randomized-looking identity.
    disable-cloaking-model-list: true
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


def build_auth_record(*, prefix: str, project_id: str, access_token: str,
                      refresh_token: str, mock_port: int,
                      email: str) -> dict:
    """Generate fake antigravity auth contents; reject credentials without a fake prefix."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", prefix):
        raise MatrixError(f"Invalid prefix: {prefix!r}")
    if not access_token.startswith("fake-"):
        raise MatrixError("access_token must be synthetic with the fake- prefix")
    if not refresh_token.startswith("fake-"):
        raise MatrixError("refresh_token must be synthetic with the fake- prefix")
    if not project_id.startswith("fake-project-"):
        raise MatrixError("project_id must be synthetic with the fake-project- prefix")
    cpa.validate_port(mock_port, role="mock")
    return {
        "type": "antigravity",
        "email": email,
        "prefix": prefix,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expired": FAKE_EXPIRED,
        "timestamp": int(time.time() * 1000),
        "project_id": project_id,
        "base_url": f"http://{cpa.LOOPBACK_HOST}:{mock_port}",
    }


def build_model_catalog(model_id: str = FAKE_MODEL) -> dict:
    """Inject required fake model metadata without impersonating a current public Google model."""
    if "gemini" not in model_id.lower():
        raise MatrixError("Fake model ID must contain gemini to enter the source Gemini branch")
    return {
        "antigravity": [{
            "id": model_id,
            "object": "model",
            "created": 0,
            "owned_by": "antigravity",
            "type": "antigravity",
            "display_name": "Synthetic Native Gemini (isolated)",
            "name": model_id,
            "description": "Synthetic protocol-matrix model; not a public Google model.",
            "context_length": 32768,
            "max_completion_tokens": 4096,
            "thinking": {
                "min": 128,
                "max": 4096,
                "zero_allowed": True,
                "dynamic_allowed": True,
            },
            "supportedInputModalities": ["text"],
            "supportedOutputModalities": ["text"],
        }],
    }


# ---------------------------------------------------------------------------
# Bounded loopback fake CloudCode upstream.
# ---------------------------------------------------------------------------
def _usage(prompt: int = 11, candidates: int = 4, thoughts: int = 0) -> dict:
    return {
        "promptTokenCount": prompt,
        "candidatesTokenCount": candidates,
        "thoughtsTokenCount": thoughts,
        "totalTokenCount": prompt + candidates + thoughts,
    }


def _wrapped_response(parts: list[dict], *, response_id: str,
                      finish_reason: str = "STOP",
                      usage: dict | None = None) -> dict:
    return {
        "response": {
            "responseId": response_id,
            "modelVersion": FAKE_MODEL,
            "candidates": [{
                "content": {"parts": parts},
                "finishReason": finish_reason,
            }],
            **({"usageMetadata": usage or _usage()} if usage is not None else {}),
        }
    }


class CloudCodeMock:
    """In-process ThreadingHTTPServer listening only on literal 127.0.0.1 with bounded request records."""

    def __init__(self, *, model_id: str = FAKE_MODEL) -> None:
        self.model_id = model_id
        self._lock = threading.Lock()
        self._requests: list[dict] = []
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # -- lifecycle ------------------------------------------------------
    def start(self) -> "CloudCodeMock":
        state = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "NativeCloudCodeMock/1.0"

            def log_message(self, fmt: str, *args) -> None:  # noqa: A003
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/healthz":
                    self._send_json(200, {"ok": True, "mock": "cloudcode"})
                else:
                    self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_MOCK_BODY_BYTES:
                    self.close_connection = True
                    self._send_json(413, {"error": "bounded body exceeded"})
                    return
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else {}
                except (json.JSONDecodeError, UnicodeDecodeError):
                    body = {"_raw_sha256": hashlib.sha256(raw).hexdigest()}
                record = state.record(parsed.path, parsed.query,
                                      dict(self.headers), body)
                try:
                    state.dispatch(self, parsed.path, parsed.query, body, record)
                except (BrokenPipeError, ConnectionResetError):
                    # CPA may cancel an expired capability probe; this is an expected
                    # connection closure and should not print a traceback into evidence.
                    self.close_connection = True

            # -- response helpers --------------------------------------
            def _send_json(self, status: int, payload: dict) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
                self.close_connection = True

            def _send_sse(self, chunks: list[dict]) -> None:
                body = "".join(
                    "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
                    for chunk in chunks
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                self.close_connection = True

            def _send_truncated_sse(self, partial: str) -> None:
                data = partial.encode("utf-8")
                # Content-Length exceeds bytes written, causing unexpected EOF on the client
                # so a truncated stream cannot appear to terminate cleanly.
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data) + 4096))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
                self.close_connection = True
                try:
                    self.connection.close()
                except OSError:
                    pass

        server = http.server.ThreadingHTTPServer(
            (cpa.LOOPBACK_HOST, 0), Handler
        )
        server.daemon_threads = True
        server.mock_state = self  # type: ignore[attr-defined]
        self._server = server
        self.port = int(server.server_address[1])
        self._thread = threading.Thread(target=server.serve_forever,
                                        kwargs={"poll_interval": 0.05},
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(5.0)

    @property
    def base_url(self) -> str:
        return f"http://{cpa.LOOPBACK_HOST}:{self.port}"

    # -- recording ------------------------------------------------------
    def record(self, path: str, query: str, headers: dict[str, str],
               body: dict) -> dict:
        blob = json.dumps(body, ensure_ascii=False, sort_keys=True)
        markers = sorted(set(re.findall(r"\[matrix:[a-z0-9:_]+\]", blob)))
        auth = ""
        for key, value in headers.items():
            if key.lower() == "authorization":
                auth = str(value)
                break
        token = auth[7:] if auth.lower().startswith("bearer ") else ""
        record = {
            "path": path,
            "query": query,
            "method": "POST",
            "model": body.get("model") if isinstance(body, dict) else None,
            "project": body.get("project") if isinstance(body, dict) else None,
            "requestType": body.get("requestType") if isinstance(body, dict) else None,
            "userAgent": body.get("userAgent") if isinstance(body, dict) else None,
            "markers": markers,
            "auth_token_sha256_12": hashlib.sha256(
                token.encode("utf-8")
            ).hexdigest()[:12] if token else "",
            "body": body,
        }
        with self._lock:
            self._requests.append(record)
            if len(self._requests) > MAX_MOCK_REQUESTS:
                del self._requests[: len(self._requests) - MAX_MOCK_REQUESTS]
        return record

    def snapshot(self) -> list[dict]:
        with self._lock:
            return json.loads(json.dumps(self._requests, ensure_ascii=False))

    def generate_requests(self) -> list[dict]:
        return [item for item in self.snapshot()
                if item["path"] in ("/v1internal:generateContent",
                                    "/v1internal:streamGenerateContent")]

    def find(self, marker: str, *, path: str | None = None) -> dict | None:
        for item in reversed(self.snapshot()):
            if marker not in item.get("markers", []):
                continue
            if path is not None and item.get("path") != path:
                continue
            return item
        return None

    # -- dispatch -------------------------------------------------------
    def dispatch(self, handler: "_MockHandlerProtocol", path: str,
                 query: str, body: dict, record: dict) -> None:
        if path == "/v1internal:fetchAvailableModels":
            handler._send_json(200, {
                "models": {
                    self.model_id: {
                        "displayName": "Synthetic Native Gemini (isolated)",
                    }
                },
                "webSearchModelIds": [],
            })
            return

        if path == "/v1internal:generateContent":
            handler._send_json(*self._generate(body))
            return

        if path == "/v1internal:streamGenerateContent":
            marker = _primary_marker(body)
            if marker == MATRIX_MARKERS["stream_cut"]:
                partial = "data: " + json.dumps({
                    "response": {
                        "responseId": "resp-native-cut",
                        "modelVersion": FAKE_MODEL,
                        "candidates": [{
                            "content": {"parts": [{"text": "cut partial"}]},
                        }],
                    }
                }, ensure_ascii=False) + "\n\n"
                handler._send_truncated_sse(partial)
                return
            status, payload = _status_payload(marker)
            if status is not None:
                handler._send_json(status, payload)
                return
            handler._send_sse(self._stream_chunks(marker, body))
            return

        handler._send_json(404, {"error": "not found"})

    def _generate(self, body: dict) -> tuple[int, dict]:
        marker = _primary_marker(body)
        status, payload = _status_payload(marker)
        if status is not None:
            return status, payload
        if marker == MATRIX_MARKERS["tools_call"]:
            return 200, _wrapped_response(
                [
                    {
                        "functionCall": {
                            "id": "call_alpha",
                            "name": "lookup_alpha",
                            "args": {"q": "one"},
                        },
                        "thoughtSignature": FAKE_GEMINI_SIGNATURE,
                    },
                    {
                        "functionCall": {
                            "id": "call_beta",
                            "name": "lookup_beta",
                            "args": {"q": "two"},
                        },
                    },
                ],
                response_id="resp-native-tools",
                usage=_usage(thoughts=3),
            )
        if marker == MATRIX_MARKERS["thinking_call"]:
            return 200, _wrapped_response(
                [
                    {
                        "text": "internal plan",
                        "thought": True,
                        "thoughtSignature": FAKE_GEMINI_SIGNATURE,
                    },
                    {"text": "final answer"},
                ],
                response_id="resp-native-thinking",
                usage=_usage(candidates=6, thoughts=9),
            )
        if marker == MATRIX_MARKERS["tools_result"]:
            text = "tools complete"
        elif marker == MATRIX_MARKERS["thinking_replay"]:
            text = "continued"
        elif marker == MATRIX_MARKERS["isolation"]:
            project = body.get("project") if isinstance(body, dict) else ""
            text = f"hello isolation {project}"
        else:
            text = "hello native nonstream"
        # Official non-streaming CloudCode responses always include usageMetadata; omission makes
        # translator/gemini/claude remove usage when both input/output are zero,
        # causing client usage=null accounting gaps, not an official-binary omission.
        return 200, _wrapped_response(
            [{"text": text}], response_id=f"resp-native-{uuid.uuid4().hex[:8]}",
            usage=_usage(),
        )

    def _stream_chunks(self, marker: str, body: dict) -> list[dict]:
        if marker == MATRIX_MARKERS["isolation"]:
            project = body.get("project") if isinstance(body, dict) else ""
            text = f"hello isolation {project}"
        else:
            text = "hello native stream"
        first = _wrapped_response(
            [{"text": text}], response_id="resp-native-stream",
            usage=None,
        )
        # Remove empty usageMetadata; separate content/termination blocks to model real chunk ordering.
        first["response"].pop("usageMetadata", None)
        first["response"]["candidates"][0].pop("finishReason", None)
        final = {
            "response": {
                "candidates": [{"finishReason": "STOP"}],
                "usageMetadata": _usage(prompt=10, candidates=4),
            }
        }
        return [first, final]


# Readable type aliases only; no extra runtime classes are constructed.
class _MockHandlerProtocol:  # pragma: no cover - Documentation only.
    def _send_json(self, status: int, payload: dict) -> None: ...

    def _send_truncated_sse(self, partial: str) -> None: ...

    def _send_sse(self, chunks: list[dict]) -> None: ...


_MARKER_PRIORITY = (
    "status_401", "status_429", "status_500", "stream_cut",
    "tools_result", "thinking_replay", "isolation",
    "tools_call", "thinking_call", "text_stream", "text_nonstream",
)


def _primary_marker(body: dict) -> str:
    """A request may contain historical/current markers; select the current marker by phase priority."""
    blob = json.dumps(body, ensure_ascii=False)
    for key in _MARKER_PRIORITY:
        marker = MATRIX_MARKERS[key]
        if marker in blob:
            return marker
    return ""


def _status_payload(marker: str) -> tuple[int | None, dict]:
    mapping = {
        MATRIX_MARKERS["status_401"]: (401, {
            "error": {
                "code": 401,
                "status": "UNAUTHENTICATED",
                "message": "matrix synthetic unauthorized",
            }
        }),
        MATRIX_MARKERS["status_429"]: (429, {
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "matrix synthetic rate limited",
            }
        }),
        MATRIX_MARKERS["status_500"]: (500, {
            "error": {
                "code": 500,
                "status": "INTERNAL",
                "message": "matrix synthetic server error",
            }
        }),
    }
    return mapping.get(marker, (None, {}))


# ---------------------------------------------------------------------------
# Bounded client HTTP / SSE: Anthropic /v1/messages.
# ---------------------------------------------------------------------------
def _connection(base_url: str, timeout: float) -> http.client.HTTPConnection:
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname != cpa.LOOPBACK_HOST:
        raise MatrixError(f"Allow only literal loopback HTTP; reject {base_url!r}")
    return http.client.HTTPConnection(
        parsed.hostname, parsed.port or 80, timeout=timeout
    )


def _headers(key: str, *, stream: bool) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "Accept": "text/event-stream" if stream else "application/json",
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
            raise MatrixError(f"Response body exceeds the {cap} byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _json_body(raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MatrixError(f"Response is not JSON: {raw[:300]!r}") from exc
    if not isinstance(body, dict):
        raise MatrixError(f"Response JSON is not an object: {type(body).__name__}")
    return body


def parse_anthropic_sse(lines: list[str]) -> dict:
    """Parse Claude SSE lines into block-level readings without guessing missing termination events."""
    events: list[str] = []
    blocks: dict[int, dict] = {}
    text = ""
    stop_reason = None
    saw_message_stop = False
    saw_error = False
    error_payload: dict | None = None
    usage: dict = {}

    for line in lines:
        if line.startswith("event:"):
            events.append(line[6:].strip())
            continue
        if not line.startswith("data:"):
            continue
        payload_text = line[5:].strip()
        if not payload_text or payload_text == "[DONE]":
            continue
        try:
            item = json.loads(payload_text)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "error" or item.get("error") is not None:
            saw_error = True
            error_payload = item
        elif item_type == "message_start":
            usage = (item.get("message") or {}).get("usage") or {}
        elif item_type == "content_block_start":
            index = int(item.get("index", len(blocks)))
            block = dict(item.get("content_block") or {})
            block.setdefault("_index", index)
            blocks[index] = block
        elif item_type == "content_block_delta":
            index = int(item.get("index", 0))
            block = blocks.setdefault(index, {"type": "unknown"})
            delta = item.get("delta") or {}
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                block["text"] = block.get("text", "") + str(delta.get("text", ""))
                text += str(delta.get("text", ""))
            elif delta_type == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + str(
                    delta.get("thinking", "")
                )
            elif delta_type == "signature_delta":
                block["signature"] = str(delta.get("signature", ""))
            elif delta_type == "input_json_delta":
                block["input_json"] = block.get("input_json", "") + str(
                    delta.get("partial_json", "")
                )
        elif item_type == "message_delta":
            stop_reason = (item.get("delta") or {}).get("stop_reason")
            if item.get("usage"):
                # Delta fields are cumulative updates; missing input counts retain message_start values, without addition.
                usage.update(item["usage"])
        elif item_type == "message_stop":
            saw_message_stop = True
    if "error" in events:
        saw_error = True
    return {
        "events": events,
        "blocks": list(blocks.values()),
        "text": text,
        "stop_reason": stop_reason,
        "saw_message_stop": saw_message_stop,
        "saw_error": saw_error,
        "error": error_payload,
        "usage": usage,
    }


def post_messages(base_url: str, key: str, payload: dict, *,
                  timeout: float = 20.0, stream: bool = False) -> dict:
    """Send one bounded Anthropic /v1/messages request; missing SSE termination must be observable."""
    conn = _connection(base_url, timeout)
    try:
        conn.request("POST", "/v1/messages",
                     body=json.dumps(payload).encode("utf-8"),
                     headers=_headers(key, stream=stream))
        response = conn.getresponse()
        content_type = (response.getheader("Content-Type") or "").lower()
        if not stream or "text/event-stream" not in content_type:
            raw = _read_bounded(response)
            body: dict | str
            try:
                body = _json_body(raw)
            except MatrixError:
                body = raw.decode("utf-8", errors="replace")
            return {
                "status": response.status,
                "content_type": content_type,
                "body": body,
                "raw": raw[:4096].decode("utf-8", errors="replace"),
            }

        lines: list[str] = []
        total = 0
        truncated = False
        read_error = ""
        try:
            while True:
                line = response.readline(MAX_SSE_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_SSE_LINE_BYTES:
                    raise MatrixError("SSE line exceeds the limit")
                total += len(line)
                if total > MAX_RESPONSE_BYTES:
                    raise MatrixError(f"Total SSE bytes exceed the {MAX_RESPONSE_BYTES} limit")
                lines.append(line.decode("utf-8", errors="replace").rstrip("\r\n"))
        except (http.client.IncompleteRead, OSError) as exc:
            truncated = True
            read_error = f"{type(exc).__name__}: {exc}"
        parsed = parse_anthropic_sse(lines)
        parsed.update({
            "status": response.status,
            "content_type": content_type,
            "truncated": truncated,
            "read_error": read_error,
            "lines": len(lines),
        })
        return parsed
    finally:
        conn.close()


def get_models(base_url: str, key: str, *, timeout: float = 10.0) -> dict:
    conn = _connection(base_url, timeout)
    try:
        conn.request("GET", "/v1/models", headers={
            "Authorization": f"Bearer {key}",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
        })
        response = conn.getresponse()
        raw = _read_bounded(response)
        return {"status": response.status, "body": _json_body(raw)}
    finally:
        conn.close()


def _model_ids(payload: dict) -> set[str]:
    body = payload.get("body") if isinstance(payload.get("body"), dict) else payload
    out: set[str] = set()
    data = body.get("data")
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                out.add(item["id"])
    models = body.get("models")
    if isinstance(models, list):
        for item in models:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                out.add(item["id"])
    elif isinstance(models, dict):
        out.update(str(key) for key in models)
    return out


def wait_for_models(base_url: str, key: str, expected: set[str], *,
                    timeout: float = 30.0) -> set[str]:
    deadline = time.monotonic() + timeout
    last: set[str] = set()
    last_error = ""
    while time.monotonic() < deadline:
        try:
            payload = get_models(base_url, key, timeout=5.0)
            last = _model_ids(payload)
            if expected <= last:
                return last
        except Exception as exc:  # Early startup connection jitter is expected; retain the last error.
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.2)
    raise MatrixError(
        "Model registration timed out: expected="
        f"{sorted(expected)} got={sorted(last)} last_error={last_error}"
    )


# ---------------------------------------------------------------------------
# Isolated startup: compose existing cliproxyapi.py primitives here.
# ---------------------------------------------------------------------------
def _write_json_private(path: Path, payload: dict) -> None:
    cpa._write_private(  # noqa: SLF001 - Reuse the existing private-write primitive.
        path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    )


@dataclass
class NativeStack:
    binary: Path
    binary_sha256: str
    mock: CloudCodeMock
    mock_port: int
    cpa_port: int
    runtime_dir: Path
    config_path: Path
    auth_dir: Path
    catalog_path: Path
    client_key: str
    model_a: str
    model_b: str
    cpa_proc: subprocess.Popen
    cpa_log: Path
    _readers: tuple = field(default_factory=tuple)

    @property
    def base_url(self) -> str:
        return f"http://{cpa.LOOPBACK_HOST}:{self.cpa_port}"

    def log_tail(self, limit: int = 4096) -> str:
        return cpa._tail_file(self.cpa_log, limit)  # noqa: SLF001


@contextlib.contextmanager
def native_stack(*, binary: str | os.PathLike[str] = cpa.DEFAULT_BINARY,
                 runtime_root: str | os.PathLike[str] | None = None,
                 startup_timeout: float = 25.0,
                 keep_runtime: bool = False):
    """Start the fake CloudCode upstream and real pinned CPA binary under Landlock."""
    binary_path = Path(binary)
    actual_sha = cpa.verify_binary(binary_path)
    abi = cpa.require_landlock()
    if abi < 4:  # pragma: no cover - Already guaranteed by require_landlock.
        raise MatrixError(f"Landlock ABI={abi} does not support TCP connect rules")

    root = Path(runtime_root) if runtime_root else None
    if root is not None:
        cpa._private_dir(root)  # noqa: SLF001

    runtime: Path | None = None
    cpa_proc: subprocess.Popen | None = None
    mock: CloudCodeMock | None = None
    readers: list = []
    try:
        runtime, dirs = cpa._prepare_runtime(root)  # noqa: SLF001
        mock_port = cpa.pick_loopback_port()
        cpa_port = cpa.pick_loopback_port(exclude={mock_port})
        client_key = f"{CLIENT_KEY_PREFIX}{uuid.uuid4().hex}"

        mock = CloudCodeMock().start()
        if mock.port != mock_port:
            # pick_loopback_port only probes; use the port actually bound by the mock.
            mock_port = mock.port
            if mock_port == cpa_port or mock_port in cpa.PROTECTED_PORTS:
                raise MatrixError(f"Actual mock bound port conflicts: {mock_port}")
        if cpa_port == mock_port:
            cpa_port = cpa.pick_loopback_port(exclude={mock_port})

        auth_dir = cpa._private_dir(dirs["auth"])  # noqa: SLF001
        catalog_path = runtime / "models.json"
        config_path = runtime / "config.yaml"
        kv_path = runtime / "kv.db"

        _write_json_private(
            auth_dir / f"antigravity-{PREFIX_A}.json",
            build_auth_record(
                prefix=PREFIX_A, project_id=PROJECT_A,
                access_token=FAKE_ACCESS_A, refresh_token=FAKE_REFRESH_A,
                mock_port=mock_port, email="ag-a@example.invalid",
            ),
        )
        _write_json_private(
            auth_dir / f"antigravity-{PREFIX_B}.json",
            build_auth_record(
                prefix=PREFIX_B, project_id=PROJECT_B,
                access_token=FAKE_ACCESS_B, refresh_token=FAKE_REFRESH_B,
                mock_port=mock_port, email="ag-b@example.invalid",
            ),
        )
        _write_json_private(catalog_path, build_model_catalog())
        cpa._write_private(  # noqa: SLF001
            config_path,
            build_native_config(
                mock_port=mock_port, cpa_port=cpa_port,
                auth_dir=auth_dir, kv_path=kv_path,
                catalog_path=catalog_path, client_key=client_key,
            ),
        )

        env = cpa.build_child_env(runtime, dirs)
        cpa_log = dirs["logs"] / "cpa.log"
        cpa_proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", cpa._BOOTSTRAP,  # noqa: SLF001
             str(binary_path), str(config_path), str(mock_port)],
            cwd=str(dirs["work"]), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        readers.append(cpa._BoundedLog(cpa_proc.stdout, cpa_log))  # noqa: SLF001
        cpa._wait_ready(cpa_proc, cpa_port, startup_timeout,  # noqa: SLF001
                        cpa_log, "CPA")

        yield NativeStack(
            binary=binary_path, binary_sha256=actual_sha,
            mock=mock, mock_port=mock_port, cpa_port=cpa_port,
            runtime_dir=runtime, config_path=config_path,
            auth_dir=auth_dir, catalog_path=catalog_path,
            client_key=client_key,
            model_a=f"{PREFIX_A}/{FAKE_MODEL}",
            model_b=f"{PREFIX_B}/{FAKE_MODEL}",
            cpa_proc=cpa_proc, cpa_log=cpa_log,
            _readers=tuple(readers),
        )
    finally:
        with contextlib.ExitStack() as cleanup:
            for reader in readers:
                cleanup.callback(reader.join)
            if mock is not None:
                cleanup.callback(mock.stop)
            cleanup.callback(cpa._stop, cpa_proc, "CPA")  # noqa: SLF001
        if runtime is not None and not keep_runtime:
            shutil.rmtree(runtime, ignore_errors=True)


# ---------------------------------------------------------------------------
# Matrix cases.
# ---------------------------------------------------------------------------
def _case(name: str, *, ok: bool, request_path: str,
          upstream_path: str, detail: dict | None = None,
          error: str = "") -> dict:
    return {
        "name": name,
        "ok": bool(ok),
        "request_path": request_path,
        "upstream_path": upstream_path,
        "detail": detail or {},
        **({"error": error} if error else {}),
    }


def _tool_definitions() -> list[dict]:
    return [
        {
            "name": "lookup_alpha",
            "description": "Synthetic matrix tool alpha.",
            "input_schema": {
                "type": "object",
                "properties": {"q": {"type": "string"}},
                "required": ["q"],
            },
        },
        {
            "name": "lookup_beta",
            "description": "Synthetic matrix tool beta.",
            "input_schema": {
                "type": "object",
                "properties": {"q": {"type": "string"}},
                "required": ["q"],
            },
        },
    ]


def case_text_nonstream(stack: NativeStack, timeout: float) -> dict:
    name = "native_google_to_anthropic_nonstream"
    upstream = "POST /v1internal:generateContent"
    marker = MATRIX_MARKERS["text_nonstream"]
    try:
        result = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_a,
            "max_tokens": 64,
            "stream": False,
            "system": "synthetic protocol matrix",
            "messages": [{"role": "user", "content": f"{marker} ping"}],
        }, timeout=timeout, stream=False)
        body = result.get("body") if isinstance(result.get("body"), dict) else {}
        text = "".join(
            str(block.get("text", "")) for block in body.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        usage_ok = (
            int(usage.get("input_tokens") or 0) > 0
            and int(usage.get("output_tokens") or 0) > 0
        )
        ok = (
            result.get("status") == 200
            and "hello native nonstream" in text
            and body.get("stop_reason") == "end_turn"
            and usage_ok
        )
        recorded = stack.mock.find(marker, path="/v1internal:generateContent")
        upstream_ok = bool(
            recorded
            and recorded.get("project") == PROJECT_A
            and recorded.get("requestType") == "agent"
            and recorded.get("userAgent") == "antigravity"
        )
        detail = {
            "client_status": result.get("status"),
            "text": text,
            "stop_reason": body.get("stop_reason"),
            "usage": body.get("usage"),
            "usage_accounted": usage_ok,
            "upstream_recorded": bool(recorded),
            "upstream_project": (recorded or {}).get("project"),
            "upstream_request_type": (recorded or {}).get("requestType"),
            "upstream_user_agent": (recorded or {}).get("userAgent"),
        }
        return _case(name, ok=ok and upstream_ok,
                     request_path="POST /v1/messages",
                     upstream_path=upstream, detail=detail,
                     error="" if ok and upstream_ok
                     else "Non-streaming text/usage/routing criteria failed")
    except Exception as exc:
        return _case(name, ok=False, request_path="POST /v1/messages",
                     upstream_path=upstream,
                     error=f"{type(exc).__name__}: {exc}")


def case_text_sse(stack: NativeStack, timeout: float) -> dict:
    name = "native_google_to_anthropic_sse"
    upstream = "POST /v1internal:streamGenerateContent?alt=sse"
    marker = MATRIX_MARKERS["text_stream"]
    try:
        result = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_a,
            "max_tokens": 64,
            "stream": True,
            "system": "synthetic protocol matrix",
            "messages": [{"role": "user", "content": f"{marker} ping"}],
        }, timeout=timeout, stream=True)
        recorded = stack.mock.find(
            marker, path="/v1internal:streamGenerateContent"
        )
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        usage_ok = (
            int(usage.get("input_tokens") or 0) > 0
            and int(usage.get("output_tokens") or 0) > 0
        )
        ok = (
            result.get("status") == 200
            and "hello native stream" in str(result.get("text", ""))
            and result.get("saw_message_stop") is True
            and result.get("stop_reason") == "end_turn"
            and result.get("saw_error") is False
            and result.get("truncated") is False
            and recorded is not None
            and "alt=sse" in str(recorded.get("query", ""))
            and usage_ok
        )
        detail = {
            "client_status": result.get("status"),
            "text": result.get("text"),
            "stop_reason": result.get("stop_reason"),
            "saw_message_stop": result.get("saw_message_stop"),
            "saw_error": result.get("saw_error"),
            "line_count": result.get("lines"),
            "usage": result.get("usage"),
            "usage_accounted": usage_ok,
            "upstream_query": (recorded or {}).get("query"),
        }
        return _case(name, ok=ok, request_path="POST /v1/messages",
                     upstream_path=upstream, detail=detail,
                     error="" if ok else "SSE text/termination/usage criteria failed")
    except Exception as exc:
        return _case(name, ok=False, request_path="POST /v1/messages",
                     upstream_path=upstream,
                     error=f"{type(exc).__name__}: {exc}")


def _extract_contents(body: dict) -> list[dict]:
    request = body.get("request") if isinstance(body, dict) else None
    contents = request.get("contents") if isinstance(request, dict) else None
    return contents if isinstance(contents, list) else []


def _parts_of(contents: list[dict], role: str) -> list[dict]:
    out: list[dict] = []
    for item in contents:
        if not isinstance(item, dict):
            continue
        if str(item.get("role", "")) != role:
            continue
        parts = item.get("parts")
        if isinstance(parts, list):
            out.extend(part for part in parts if isinstance(part, dict))
    return out


def case_tools_roundtrip(stack: NativeStack, timeout: float) -> dict:
    name = "two_tool_use_and_tool_result_roundtrip"
    upstream = "POST /v1internal:generateContent"
    marker_call = MATRIX_MARKERS["tools_call"]
    marker_result = MATRIX_MARKERS["tools_result"]
    try:
        first = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_a,
            "max_tokens": 128,
            "stream": False,
            "tools": _tool_definitions(),
            "tool_choice": {"type": "auto"},
            "messages": [{
                "role": "user",
                "content": f"{marker_call} call both synthetic tools",
            }],
        }, timeout=timeout, stream=False)
        body = first.get("body") if isinstance(first.get("body"), dict) else {}
        tool_uses = [
            block for block in body.get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ]
        if len(tool_uses) != 2:
            return _case(
                name, ok=False, request_path="POST /v1/messages",
                upstream_path=upstream,
                detail={"first_status": first.get("status"),
                        "tool_use_count": len(tool_uses),
                        "first_body": body},
                error="Initial response lacks two tool_use blocks",
            )

        second = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_a,
            "max_tokens": 128,
            "stream": False,
            "tools": _tool_definitions(),
            "messages": [
                {
                    "role": "user",
                    "content": f"{marker_call} call both synthetic tools",
                },
                {
                    "role": "assistant",
                    "content": tool_uses,
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"{marker_result} results"},
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_uses[0]["id"],
                            "content": "alpha=42",
                        },
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_uses[1]["id"],
                            "content": "beta=43",
                        },
                    ],
                },
            ],
        }, timeout=timeout, stream=False)
        second_body = (second.get("body")
                       if isinstance(second.get("body"), dict) else {})
        second_text = "".join(
            str(block.get("text", "")) for block in second_body.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )

        recorded = stack.mock.find(marker_result, path="/v1internal:generateContent")
        contents = _extract_contents((recorded or {}).get("body") or {})
        model_parts = _parts_of(contents, "model")
        user_parts = _parts_of(contents, "user")
        function_calls = [
            part.get("functionCall") for part in model_parts
            if isinstance(part.get("functionCall"), dict)
        ]
        function_responses = [
            part.get("functionResponse") for part in user_parts
            if isinstance(part.get("functionResponse"), dict)
        ]

        call_names = [call.get("name") for call in function_calls]
        call_ids = [call.get("id") for call in function_calls]
        call_args = [call.get("args") for call in function_calls]
        response_names = [item.get("name") for item in function_responses]
        response_ids = [item.get("id") for item in function_responses]
        response_results = [
            ((item.get("response") or {}).get("result"))
            for item in function_responses
        ]
        ok = (
            first.get("status") == 200
            and second.get("status") == 200
            and "tools complete" in second_text
            and call_names == ["lookup_alpha", "lookup_beta"]
            and call_args == [{"q": "one"}, {"q": "two"}]
            and response_names == ["lookup_alpha", "lookup_beta"]
            and response_results == ["alpha=42", "beta=43"]
            and call_ids == response_ids
        )
        detail = {
            "tool_use_blocks": [
                {"id": item.get("id"), "name": item.get("name"),
                 "input": item.get("input")}
                for item in tool_uses
            ],
            "mock_function_calls": [
                {"name": name_, "id": id_, "args": args_}
                for name_, id_, args_ in zip(call_names, call_ids, call_args)
            ],
            "mock_function_responses": [
                {"name": name_, "id": id_, "result": result_}
                for name_, id_, result_ in zip(
                    response_names, response_ids, response_results
                )
            ],
            "second_text": second_text,
            "second_stop_reason": second_body.get("stop_reason"),
        }
        return _case(name, ok=ok, request_path="POST /v1/messages",
                     upstream_path=upstream, detail=detail,
                     error="" if ok else "tool_use/tool_result round-trip criteria failed")
    except Exception as exc:
        return _case(name, ok=False, request_path="POST /v1/messages",
                     upstream_path=upstream,
                     error=f"{type(exc).__name__}: {exc}")


def case_thinking_replay(stack: NativeStack, timeout: float) -> dict:
    name = "thinking_signature_history_replay"
    upstream = "POST /v1internal:generateContent"
    marker_call = MATRIX_MARKERS["thinking_call"]
    marker_replay = MATRIX_MARKERS["thinking_replay"]
    try:
        first = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_a,
            "max_tokens": 128,
            "stream": False,
            "messages": [{
                "role": "user",
                "content": f"{marker_call} think then answer",
            }],
        }, timeout=timeout, stream=False)
        body = first.get("body") if isinstance(first.get("body"), dict) else {}
        thinking_blocks = [
            block for block in body.get("content", [])
            if isinstance(block, dict) and block.get("type") == "thinking"
        ]
        text = "".join(
            str(block.get("text", "")) for block in body.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )
        if not thinking_blocks:
            return _case(
                name, ok=False, request_path="POST /v1/messages",
                upstream_path=upstream,
                detail={"first_status": first.get("status"),
                        "first_body": body},
                error="Initial response lacks a thinking block",
            )
        thinking = thinking_blocks[0]
        signature = str(thinking.get("signature") or "")
        assistant_content = [
            {"type": "thinking",
             "thinking": str(thinking.get("thinking") or ""),
             "signature": signature},
            {"type": "text", "text": text or "final answer"},
        ]

        second = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_a,
            "max_tokens": 128,
            "stream": False,
            "messages": [
                {"role": "user",
                 "content": f"{marker_call} think then answer"},
                {"role": "assistant", "content": assistant_content},
                {"role": "user",
                 "content": f"{marker_replay} continue"},
            ],
        }, timeout=timeout, stream=False)
        second_body = (second.get("body")
                       if isinstance(second.get("body"), dict) else {})
        second_text = "".join(
            str(block.get("text", "")) for block in second_body.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )

        recorded = stack.mock.find(marker_replay, path="/v1internal:generateContent")
        contents = _extract_contents((recorded or {}).get("body") or {})
        model_parts = _parts_of(contents, "model")
        thought_parts = [
            part for part in model_parts
            if part.get("thought") is True or part.get("text") == "internal plan"
        ]
        replay_signatures = [
            str(part.get("thoughtSignature") or "")
            for part in model_parts
            if part.get("thoughtSignature")
        ]
        thought_text_preserved = any(
            str(part.get("text") or "") == "internal plan" for part in thought_parts
        )
        signature_preserved = any(
            sig == FAKE_GEMINI_SIGNATURE for sig in replay_signatures
        )
        carrier_ok = signature.startswith(CARRIER_PREFIX)
        ok = (
            first.get("status") == 200
            and "internal plan" in str(thinking.get("thinking") or "")
            and carrier_ok
            and second.get("status") == 200
            and "continued" in second_text
            and thought_text_preserved
            and signature_preserved
        )
        detail = {
            "first_status": first.get("status"),
            "thinking_text": thinking.get("thinking"),
            "claude_wire_signature_is_carrier": carrier_ok,
            "claude_wire_signature_prefix": signature[:24],
            "signature_is_synthetic_not_google_verified": True,
            "mock_replay_thought_parts": thought_parts,
            "mock_replay_signatures": replay_signatures,
            "second_text": second_text,
        }
        return _case(name, ok=ok, request_path="POST /v1/messages",
                     upstream_path=upstream, detail=detail,
                     error="" if ok else "Thinking/signature history replay criteria failed")
    except Exception as exc:
        return _case(name, ok=False, request_path="POST /v1/messages",
                     upstream_path=upstream,
                     error=f"{type(exc).__name__}: {exc}")


def case_prefixes_isolated(stack: NativeStack, timeout: float) -> dict:
    name = "two_isolated_prefixes"
    upstream = "POST /v1internal:generateContent"
    marker = MATRIX_MARKERS["isolation"]
    try:
        first = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_a,
            "max_tokens": 64,
            "stream": False,
            "messages": [{"role": "user", "content": f"{marker} a"}],
        }, timeout=timeout, stream=False)
        second = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_b,
            "max_tokens": 64,
            "stream": False,
            "messages": [{"role": "user", "content": f"{marker} b"}],
        }, timeout=timeout, stream=False)
        first_text = "".join(
            str(block.get("text", ""))
            for block in (first.get("body") or {}).get("content", [])
            if isinstance(block, dict)
        ) if isinstance(first.get("body"), dict) else ""
        second_text = "".join(
            str(block.get("text", ""))
            for block in (second.get("body") or {}).get("content", [])
            if isinstance(block, dict)
        ) if isinstance(second.get("body"), dict) else ""

        records = [
            item for item in stack.mock.generate_requests()
            if marker in item.get("markers", [])
        ]
        projects = [item.get("project") for item in records]
        token_hashes = [item.get("auth_token_sha256_12") for item in records]
        ok = (
            first.get("status") == 200
            and second.get("status") == 200
            and PROJECT_A in first_text
            and PROJECT_B in second_text
            and PROJECT_A in projects
            and PROJECT_B in projects
            and len(set(token_hashes)) == 2
        )
        detail = {
            "prefix_a_text": first_text,
            "prefix_b_text": second_text,
            "upstream_projects": projects,
            "upstream_token_hashes_12": token_hashes,
            "distinct_credentials_observed": len(set(token_hashes)) == 2,
        }
        return _case(name, ok=ok, request_path="POST /v1/messages",
                     upstream_path=upstream, detail=detail,
                     error="" if ok else "Two-prefix isolation criteria failed")
    except Exception as exc:
        return _case(name, ok=False, request_path="POST /v1/messages",
                     upstream_path=upstream,
                     error=f"{type(exc).__name__}: {exc}")


def case_wrong_prefix(stack: NativeStack, timeout: float) -> dict:
    name = "wrong_prefix_rejected_without_upstream"
    upstream = "none (local routing rejection)"
    marker = MATRIX_MARKERS["wrong_prefix"]
    try:
        before = len(stack.mock.generate_requests())
        result = post_messages(stack.base_url, stack.client_key, {
            "model": f"ag-does-not-exist/{FAKE_MODEL}",
            "max_tokens": 64,
            "stream": False,
            "messages": [{"role": "user", "content": f"{marker} ping"}],
        }, timeout=timeout, stream=False)
        after = len(stack.mock.generate_requests())
        body = result.get("body")
        body_text = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else str(body)
        ok = (
            result.get("status") == 400
            and "unknown provider" in body_text
            and before == after
        )
        detail = {
            "client_status": result.get("status"),
            "error_body": body_text[:800],
            "mock_generate_requests_before": before,
            "mock_generate_requests_after": after,
            "upstream_untouched": before == after,
        }
        return _case(name, ok=ok, request_path="POST /v1/messages",
                     upstream_path=upstream, detail=detail,
                     error="" if ok else "Invalid prefix was not rejected locally or still reached upstream")
    except Exception as exc:
        return _case(name, ok=False, request_path="POST /v1/messages",
                     upstream_path=upstream,
                     error=f"{type(exc).__name__}: {exc}")


def _status_case(stack: NativeStack, timeout: float, *, name: str,
                 marker_key: str, expected_upstream_status: int) -> dict:
    upstream = "POST /v1internal:generateContent"
    marker = MATRIX_MARKERS[marker_key]
    try:
        result = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_b,
            "max_tokens": 64,
            "stream": False,
            "messages": [{"role": "user", "content": f"{marker} ping"}],
        }, timeout=timeout, stream=False)
        recorded = stack.mock.find(marker, path="/v1internal:generateContent")
        body = result.get("body")
        body_text = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else str(body)
        ok = (
            isinstance(result.get("status"), int)
            and result["status"] >= 400
            and "hello native" not in body_text
            and recorded is not None
            and recorded.get("project") == PROJECT_B
        )
        detail = {
            "expected_upstream_status": expected_upstream_status,
            "client_status": result.get("status"),
            "client_error_body": body_text[:800],
            "upstream_request_observed": recorded is not None,
            "upstream_project": (recorded or {}).get("project"),
        }
        return _case(name, ok=ok, request_path="POST /v1/messages",
                     upstream_path=upstream, detail=detail,
                     error="" if ok else "Upstream error appeared successful or was swallowed locally")
    except Exception as exc:
        return _case(name, ok=False, request_path="POST /v1/messages",
                     upstream_path=upstream,
                     error=f"{type(exc).__name__}: {exc}")


def case_401(stack: NativeStack, timeout: float) -> dict:
    return _status_case(stack, timeout,
                        name="upstream_401_not_success",
                        marker_key="status_401",
                        expected_upstream_status=401)


def case_429(stack: NativeStack, timeout: float) -> dict:
    return _status_case(stack, timeout,
                        name="upstream_429_not_success",
                        marker_key="status_429",
                        expected_upstream_status=429)


def case_500(stack: NativeStack, timeout: float) -> dict:
    return _status_case(stack, timeout,
                        name="upstream_500_not_success",
                        marker_key="status_500",
                        expected_upstream_status=500)


def case_truncated_sse(stack: NativeStack, timeout: float) -> dict:
    name = "truncated_sse_not_success"
    upstream = "POST /v1internal:streamGenerateContent?alt=sse (truncated)"
    marker = MATRIX_MARKERS["stream_cut"]
    try:
        result = post_messages(stack.base_url, stack.client_key, {
            "model": stack.model_b,
            "max_tokens": 64,
            "stream": True,
            "messages": [{"role": "user", "content": f"{marker} cut"}],
        }, timeout=timeout, stream=True)
        recorded = stack.mock.find(
            marker, path="/v1internal:streamGenerateContent"
        )
        ok = (
            result.get("saw_message_stop") is False
            and result.get("saw_error") is True
            and recorded is not None
        )
        detail = {
            "client_status": result.get("status"),
            "saw_message_stop": result.get("saw_message_stop"),
            "saw_error": result.get("saw_error"),
            "truncated_read": result.get("truncated"),
            "read_error": result.get("read_error"),
            "error_payload": result.get("error"),
            "upstream_request_observed": recorded is not None,
        }
        return _case(name, ok=ok, request_path="POST /v1/messages",
                     upstream_path=upstream, detail=detail,
                     error="" if ok else "Premature stream termination was not treated as failure")
    except Exception as exc:
        return _case(name, ok=False, request_path="POST /v1/messages",
                     upstream_path=upstream,
                     error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# Evidence persistence and CLI.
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


def _evidence_ok(cases: list[dict]) -> bool:
    by_name = {item.get("name"): item for item in cases}
    for required in REQUIRED_CASES:
        item = by_name.get(required)
        if item is None or not item.get("ok"):
            return False
    return True


def run_matrix(output: Path | None = None, *,
               binary: str = str(cpa.DEFAULT_BINARY),
               timeout: float = 20.0,
               keep_runtime: bool = False) -> int:
    output = output or DEFAULT_OUTPUT
    evidence: dict = {
        "ok": False,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "scope": "official CPA native Google (antigravity) protocol matrix",
        "binary": str(binary),
        "expected_sha256": cpa.EXPECTED_SHA256,
        "zero_real_credentials": True,
        "synthetic_signature_note": (
            "Gemini thoughtSignature is a source-supported synthetic envelope "
            "shape only; it was not issued or verified by Google."
        ),
        "required_cases": list(REQUIRED_CASES),
        "cases": [],
        "mock_requests": [],
    }
    stack_holder: dict = {}
    try:
        with native_stack(binary=binary, keep_runtime=keep_runtime) as stack:
            stack_holder["stack"] = stack
            evidence.update({
                "binary_sha256": stack.binary_sha256,
                "landlock_abi": cpa.landlock_abi(),
                "mock_port": stack.mock_port,
                "cpa_port": stack.cpa_port,
                "model_a": stack.model_a,
                "model_b": stack.model_b,
                "fake_model": FAKE_MODEL,
                "protected_ports": sorted(cpa.PROTECTED_PORTS),
            })
            models = wait_for_models(
                stack.base_url, stack.client_key,
                {stack.model_a, stack.model_b}, timeout=30.0,
            )
            evidence["registered_models"] = sorted(models)

            cases = [
                case_text_nonstream(stack, timeout),
                case_text_sse(stack, timeout),
                case_tools_roundtrip(stack, timeout),
                case_thinking_replay(stack, timeout),
                case_prefixes_isolated(stack, timeout),
                case_wrong_prefix(stack, timeout),
                case_429(stack, timeout),
                case_500(stack, timeout),
                case_truncated_sse(stack, timeout),
                case_401(stack, timeout),
            ]
            evidence["cases"] = cases
            evidence["mock_requests"] = stack.mock.snapshot()
            evidence["ok"] = _evidence_ok(cases)
            if not evidence["ok"]:
                evidence["cpa_log_tail"] = stack.log_tail()
    except Exception as exc:
        # Cleanup can fail after cases pass; retain per-case results without claiming overall success.
        evidence["ok"] = False
        evidence["error"] = f"{type(exc).__name__}: {exc}"
        stack = stack_holder.get("stack")
        if stack is not None:
            try:
                evidence["cpa_log_tail"] = stack.log_tail()
            except Exception:
                pass
    _write_evidence(output, evidence)
    return 0 if evidence.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cpa-native-matrix",
        description="Zero-credential native Google (antigravity) protocol matrix",
    )
    parser.add_argument(
        "--output", type=Path, default=DEFAULT_OUTPUT,
        help="JSON evidence output path, written on failure too",
    )
    parser.add_argument("--binary", default=str(cpa.DEFAULT_BINARY))
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--keep-runtime", action="store_true",
                        help="Retain the private runtime directory for diagnosis; default: clean up")
    args = parser.parse_args(argv)
    return run_matrix(args.output, binary=args.binary,
                      timeout=args.timeout,
                      keep_runtime=args.keep_runtime)


if __name__ == "__main__":
    raise SystemExit(main())
