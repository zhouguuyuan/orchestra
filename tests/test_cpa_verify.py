"""`staging/cpa_verify.py` focused tests.

Use only in-process fake HTTP servers: never start a real Gateway or touch CPA/accounts/production configuration,
and never send real inference requests. Coverage:

* Single-leg probe aliases, unchanged candidate bytes, mode 0600 output and path protection.
* Full plan matrix: non-streaming/SSE per model, strict identity checks and rejection of aggregate fallback.
* Negative controls for truncated SSE, thinking-only output, missing model headers, sizes and total deadline.
* Paid legs default to excluded_by_policy without calls; only explicit --with-paid includes them.
* CLI usage errors exit 2, required failures exit 1, and manifest fields follow the identity allowlist.
"""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "staging"))

import cpa_verify as cv  # noqa: E402 - Import after adjusting sys.path.


# --------------------------------------------------------------------------- Fixtures


def make_candidate(tmp_path: Path, *, paid: bool = True) -> Path:
    providers: dict[str, dict] = {
        "plan_a": {
            "adapter": "anthropic",
            "billing": "plan",
            "base_url": "http://127.0.0.1:9999",
            "api_key_env": "FAKE_KEY_A",
            "models": {"claude-x": {"capabilities": ["tool_calling"]}},
        },
        "plan_b": {
            "adapter": "openai_compatible",
            "billing": "plan",
            "models": {"gpt-y": {}},
        },
    }
    if paid:
        providers["paid_c"] = {
            "adapter": "openai_compatible",
            "billing": "payg",
            "models": {"ds-z": {}},
        }
    raw = {
        # Point to a nonexistent environment file: the verifier must never load it.
        "settings": {"env_files": ["/nonexistent/cpa-verify-test.env"]},
        "providers": providers,
        "model_aliases": {
            "smart-cc": ["plan_a/claude-x", "plan_b/gpt-y"],
            "smart": ["plan_b/gpt-y"],
        },
    }
    path = tmp_path / "candidate.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def probe_aliases(candidate: Path, tmp_path: Path, name: str = "probe.yaml") -> dict[str, tuple[str, str]]:
    out = tmp_path / name
    cv.build_probe_config(candidate, out)
    raw = yaml.safe_load(out.read_text(encoding="utf-8"))
    result: dict[str, tuple[str, str]] = {}
    for alias, targets in raw["model_aliases"].items():
        if not alias.startswith(cv.ALIAS_PREFIX):
            continue
        assert isinstance(targets, list) and len(targets) == 1
        provider, model = targets[0].split("/", 1)
        result[alias] = (provider, model)
    return result


class _State:
    def __init__(
        self,
        alias_targets: dict[str, tuple[str, str]],
        *,
        mode: str = "ok",
        mode_by_alias: dict[str, str] | None = None,
        hang_s: float = 3.0,
    ) -> None:
        self.alias_targets = dict(alias_targets)
        self.mode = mode
        self.mode_by_alias = dict(mode_by_alias or {})
        self.hang_s = hang_s
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.providers = sorted({p for p, _ in alias_targets.values()})

    def record(self, item: dict) -> None:
        with self.lock:
            self.requests.append(item)

    def mode_for(self, alias: str) -> str:
        return self.mode_by_alias.get(alias, self.mode)

    def other_provider(self, provider: str) -> str:
        for candidate in self.providers:
            if candidate != provider:
                return candidate
        return "aggregate-fallback"


def _sse_block(event: str | None, payload: dict) -> bytes:
    data = json.dumps(payload, separators=(",", ":"))
    if event:
        return f"event: {event}\ndata: {data}\n\n".encode("utf-8")
    return f"data: {data}\n\n".encode("utf-8")


def _anthropic_chunks(mode: str) -> list[bytes]:
    chunks: list[bytes] = []
    if mode == "big_line":
        chunks.append(b"data: " + b"x" * (cv.MAX_SSE_LINE_BYTES + 1024) + b"\n\n")
    chunks.append(
        _sse_block(
            "message_start",
            {"type": "message_start", "message": {"id": "msg_x", "role": "assistant"}},
        )
    )
    if mode == "thinking_only":
        chunks.append(
            _sse_block(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "internal"},
                },
            )
        )
    else:
        chunks.append(
            _sse_block(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "OK"},
                },
            )
        )
    if mode != "truncate_sse":
        chunks.append(_sse_block("message_stop", {"type": "message_stop"}))
    return chunks


def _openai_chunks(mode: str) -> list[bytes]:
    chunks: list[bytes] = []
    if mode == "big_line":
        chunks.append(b"data: " + b"x" * (cv.MAX_SSE_LINE_BYTES + 1024) + b"\n\n")
    if mode == "thinking_only":
        delta = {"reasoning_content": "internal"}
    else:
        delta = {"content": "OK"}
    chunks.append(
        _sse_block(
            None,
            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        )
    )
    chunks.append(
        _sse_block(
            None,
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        )
    )
    if mode != "truncate_sse":
        chunks.append(b"data: [DONE]\n\n")
    return chunks


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - Silence test logs.
        pass

    def do_GET(self) -> None:  # noqa: N802
        self.server.state.record({"method": "GET", "path": self.path})
        self._send(405, {}, b'{"error":{"message":"GET not allowed"}}')

    def do_POST(self) -> None:  # noqa: N802
        state: _State = self.server.state
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        alias = body.get("model") if isinstance(body, dict) else None
        stream = bool(body.get("stream")) if isinstance(body, dict) else False
        state.record(
            {
                "method": "POST",
                "path": self.path,
                "alias": alias,
                "stream": stream,
                "session": self.headers.get("x-session-id"),
            }
        )
        target = state.alias_targets.get(alias or "")
        if target is None:
            self._send(404, {}, b'{"error":{"message":"unknown alias"}}')
            return
        provider, model = target
        mode = state.mode_for(alias or "")
        if mode == "hang":
            time.sleep(state.hang_s)
        if mode in ("status_500", "status_429", "status_503"):
            code = int(mode.split("_")[1])
            self._send(
                code,
                {"x-gateway-provider": provider, "x-gateway-model": model},
                b'{"error":{"message":"upstream secret sk-should-not-leak"}}',
            )
            return

        observed_provider = provider
        observed_model = model
        if mode == "wrong_provider":
            observed_provider = state.other_provider(provider)
        elif mode == "wrong_model":
            observed_model = model + "-other"

        headers = {"x-gateway-provider": observed_provider}
        if mode != "missing_model":
            headers["x-gateway-model"] = observed_model

        protocol = "anthropic" if self.path.startswith("/v1/messages") else "openai"
        if not stream:
            if mode == "oversize":
                payload = {
                    "content": [{"type": "text", "text": "x" * (cv.MAX_RESPONSE_BYTES + 1024)}]
                    if protocol == "anthropic"
                    else None
                }
                if protocol == "anthropic":
                    body_out = json.dumps(payload).encode("utf-8")
                else:
                    body_out = json.dumps(
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "content": "x" * (cv.MAX_RESPONSE_BYTES + 1024),
                                    },
                                    "finish_reason": "stop",
                                }
                            ]
                        }
                    ).encode("utf-8")
            elif mode == "thinking_only":
                if protocol == "anthropic":
                    payload = {"content": [{"type": "thinking", "thinking": "internal"}]}
                else:
                    payload = {
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "reasoning_content": "internal",
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    }
                body_out = json.dumps(payload).encode("utf-8")
            elif protocol == "anthropic":
                body_out = json.dumps(
                    {"content": [{"type": "text", "text": "OK"}], "stop_reason": "end_turn"}
                ).encode("utf-8")
            else:
                body_out = json.dumps(
                    {
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "OK"},
                                "finish_reason": "stop",
                            }
                        ]
                    }
                ).encode("utf-8")
            self._send(200, headers, body_out)
            return

        chunks = _anthropic_chunks(mode) if protocol == "anthropic" else _openai_chunks(mode)
        self._send(200, headers, None, chunks=chunks)

    def _send(
        self,
        status: int,
        headers: dict[str, str],
        body: bytes | None,
        *,
        chunks: list[bytes] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, str(value))
            self.send_header("connection", "close")
            if body is not None:
                self.send_header("content-length", str(len(body)))
            self.end_headers()
            if body is not None:
                self.wfile.write(body)
            elif chunks is not None:
                for chunk in chunks:
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # The verifier disconnects deliberately after identity/size errors; no extra error report is needed.
            pass


class _FakeGateway:
    def __init__(self, state: _State) -> None:
        self.state = state
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.state = state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def start(self) -> "_FakeGateway":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@contextmanager
def fake_gateway(
    aliases: dict[str, tuple[str, str]],
    *,
    mode: str = "ok",
    mode_by_alias: dict[str, str] | None = None,
):
    state = _State(aliases, mode=mode, mode_by_alias=mode_by_alias)
    gateway = _FakeGateway(state).start()
    try:
        yield state, gateway.base_url
    finally:
        gateway.stop()


def run_on(
    candidate: Path,
    tmp_path: Path,
    aliases: dict[str, tuple[str, str]],
    *,
    include_paid: bool = False,
    total_deadline_s: float = cv.DEFAULT_TOTAL_DEADLINE_S,
    cpa_manifest: Path | None = None,
    mode: str = "ok",
    mode_by_alias: dict[str, str] | None = None,
    output_name: str = "result.json",
):
    with fake_gateway(aliases, mode=mode, mode_by_alias=mode_by_alias) as (state, base):
        result = cv.run_probes(
            candidate,
            base,
            tmp_path / output_name,
            include_paid=include_paid,
            cpa_manifest=cpa_manifest,
            total_deadline_s=total_deadline_s,
        )
    return result, state


# --------------------------------------------------------------------------- Probe configuration


def test_build_probe_config_single_leg_and_source_unchanged(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    before = candidate.read_bytes()
    out = tmp_path / "probe.yaml"

    cv.build_probe_config(candidate, out)

    assert candidate.read_bytes() == before, "Candidate bytes must remain unchanged"
    assert out.stat().st_mode & 0o777 == 0o600, "Temporary probe configuration must have mode 0600"

    original = yaml.safe_load(candidate.read_text(encoding="utf-8"))
    probe = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert probe["providers"] == original["providers"]
    assert probe["settings"] == original["settings"]
    for name, targets in original["model_aliases"].items():
        assert probe["model_aliases"][name] == targets, "Original aggregate aliases must remain present"

    pairs = {
        ("plan_a", "claude-x"),
        ("plan_b", "gpt-y"),
        ("paid_c", "ds-z"),
    }
    generated = {
        alias: targets
        for alias, targets in probe["model_aliases"].items()
        if alias.startswith(cv.ALIAS_PREFIX)
    }
    assert len(generated) == len(pairs)
    for provider, model in pairs:
        alias = cv.probe_alias(provider, model)
        assert generated[alias] == [f"{provider}/{model}"]
    assert probe["model_aliases"] == {
        **original["model_aliases"],
        **{cv.probe_alias(p, m): [f"{p}/{m}"] for p, m in pairs},
    }


def test_build_probe_config_is_deterministic(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    first = cv.build_probe_config(candidate, tmp_path / "one.yaml")
    second = cv.build_probe_config(candidate, tmp_path / "two.yaml")
    assert first.read_bytes() == second.read_bytes()


def test_build_probe_config_refuses_source_and_production(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    with pytest.raises(cv.VerifyUsageError):
        cv.build_probe_config(candidate, candidate)
    with pytest.raises(cv.VerifyUsageError):
        cv.build_probe_config(candidate, ROOT / "config" / "providers.live.yaml")
    with pytest.raises(cv.VerifyUsageError):
        cv.build_probe_config(candidate, tmp_path / "providers.live.yaml")
    assert not (tmp_path / "providers.live.yaml").exists()


# --------------------------------------------------------------------------- Full matrix


def test_all_plan_cases_cover_every_model_and_both_protocols(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    result, state = run_on(candidate, tmp_path, aliases)

    assert result["result"] == "PASS"
    assert len(result["required"]) == 4, "2 plan models multiplied by (non-streaming, SSE)"
    assert len(result["excluded_by_policy"]) == 2, "Both cases for the payg model are excluded by policy"
    assert len(result["cases"]) == 6

    expected = {
        ("plan_a", "claude-x", "anthropic", False),
        ("plan_a", "claude-x", "anthropic", True),
        ("plan_b", "gpt-y", "openai", False),
        ("plan_b", "gpt-y", "openai", True),
    }
    assert {
        (c["provider"], c["model"], c["protocol"], c["stream"])
        for c in result["required"]
    } == expected
    assert all(c["ok"] and c["status"] == "pass" for c in result["cases"] if c["status"] != "excluded_by_policy")
    assert all(c["visible_text"] == "OK" for c in result["cases"] if c["status"] == "pass")
    assert all(c["terminated"] for c in result["cases"] if c["status"] == "pass")

    # Never call paid legs by default.
    paid_alias = cv.probe_alias("paid_c", "ds-z")
    assert paid_alias not in {req["alias"] for req in state.requests}

    # Use only the specified POST protocol surfaces, not /v1/models or health checks.
    assert state.requests
    assert {req["method"] for req in state.requests} == {"POST"}
    assert {req["path"] for req in state.requests} == {
        "/v1/messages",
        "/v1/chat/completions",
    }
    plan_requests = [req for req in state.requests if req["method"] == "POST"]
    assert len(plan_requests) == 4
    assert len({req["session"] for req in plan_requests}) == 4, "Every case requires a fresh session"

    # Persisted JSON allowlist and candidate hash.
    output = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert set(output) <= cv.OUTPUT_KEYS
    assert output["candidate_sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    assert (tmp_path / "result.json").stat().st_mode & 0o777 == 0o600


def test_paid_cases_only_run_with_explicit_flag(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    paid_alias = cv.probe_alias("paid_c", "ds-z")

    default_result, state = run_on(candidate, tmp_path, aliases, output_name="default.json")
    assert default_result["result"] == "PASS"
    assert all(
        case["status"] == "excluded_by_policy"
        for case in default_result["cases"]
        if case["provider"] == "paid_c"
    )
    assert paid_alias not in {req["alias"] for req in state.requests}

    paid_result, paid_state = run_on(
        candidate, tmp_path, aliases, include_paid=True, output_name="paid.json"
    )
    assert paid_result["result"] == "PASS"
    assert len(paid_result["required"]) == 6
    assert paid_result["excluded_by_policy"] == []
    assert paid_alias in {req["alias"] for req in paid_state.requests}


# --------------------------------------------------------------------------- Identity negative controls


def test_aggregate_fallback_identity_is_rejected(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    target_alias = cv.probe_alias("plan_a", "claude-x")

    result, state = run_on(
        candidate,
        tmp_path,
        aliases,
        mode_by_alias={target_alias: "wrong_provider"},
    )

    assert result["result"] == "FAIL"
    bad = [case for case in result["cases"] if case["model"] == "claude-x"]
    assert len(bad) == 2
    for case in bad:
        assert case["status"] == "fail"
        assert case["ok"] is False
        assert case["error"] == "provider_identity_mismatch"
        assert case["observed_provider"] != "plan_a"
    assert all(
        case["ok"]
        for case in result["cases"]
        if case["model"] == "gpt-y" and case["status"] != "excluded_by_policy"
    )
    # Only POST is allowed; GET /v1/models and health checks do not count as success.
    assert all(req["method"] == "POST" for req in state.requests)


def test_missing_model_header_is_rejected(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    target_alias = cv.probe_alias("plan_b", "gpt-y")

    result, _state = run_on(
        candidate,
        tmp_path,
        aliases,
        mode_by_alias={target_alias: "missing_model"},
    )

    assert result["result"] == "FAIL"
    bad = [case for case in result["cases"] if case["model"] == "gpt-y"]
    assert len(bad) == 2
    assert all(case["error"] == "model_identity_mismatch" for case in bad)


# --------------------------------------------------------------------------- SSE negative controls


def test_truncated_sse_is_not_patched_into_success(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    target_alias = cv.probe_alias("plan_a", "claude-x")

    result, _state = run_on(
        candidate,
        tmp_path,
        aliases,
        mode_by_alias={target_alias: "truncate_sse"},
    )

    assert result["result"] == "FAIL"
    stream_case = next(
        case
        for case in result["cases"]
        if case["model"] == "claude-x" and case["stream"] is True
    )
    assert stream_case["status"] == "fail"
    assert stream_case["terminated"] is False
    assert stream_case["error"] == "sse_not_terminated"
    # The same model must still pass non-streaming, isolating the missing termination marker failure.
    nonstream_case = next(
        case
        for case in result["cases"]
        if case["model"] == "claude-x" and case["stream"] is False
    )
    assert nonstream_case["ok"] is True


def test_thinking_only_is_rejected(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    mode_by_alias = {
        cv.probe_alias("plan_a", "claude-x"): "thinking_only",
        cv.probe_alias("plan_b", "gpt-y"): "thinking_only",
    }

    result, _state = run_on(candidate, tmp_path, aliases, mode_by_alias=mode_by_alias)

    assert result["result"] == "FAIL"
    bad = [
        case
        for case in result["cases"]
        if case["status"] != "excluded_by_policy"
    ]
    assert len(bad) == 4
    assert all(case["error"] == "no_visible_text" for case in bad)
    # Both protocol streams terminate normally with message_stop / [DONE];
    # failure is due to thinking-only content without visible text.
    stream_cases = [case for case in bad if case["stream"] is True]
    assert len(stream_cases) == 2
    assert all(case["terminated"] is True for case in stream_cases)


def test_response_size_limit_is_enforced(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    target_alias = cv.probe_alias("plan_a", "claude-x")

    result, _state = run_on(
        candidate,
        tmp_path,
        aliases,
        mode_by_alias={target_alias: "oversize"},
    )

    assert result["result"] == "FAIL"
    nonstream_case = next(
        case
        for case in result["cases"]
        if case["model"] == "claude-x" and case["stream"] is False
    )
    assert nonstream_case["error"] == "response_too_large"


def test_sse_line_limit_is_enforced(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    target_alias = cv.probe_alias("plan_a", "claude-x")

    result, _state = run_on(
        candidate,
        tmp_path,
        aliases,
        mode_by_alias={target_alias: "big_line"},
    )

    assert result["result"] == "FAIL"
    stream_case = next(
        case
        for case in result["cases"]
        if case["model"] == "claude-x" and case["stream"] is True
    )
    assert stream_case["error"] == "sse_line_too_large"


# --------------------------------------------------------------------------- deadline


def test_total_deadline_keeps_unrun_cases_as_failures(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)

    started = time.monotonic()
    result, _state = run_on(
        candidate,
        tmp_path,
        aliases,
        total_deadline_s=0.25,
        mode="hang",
    )
    elapsed = time.monotonic() - started

    assert elapsed < 2.5, "Total deadline must actually be enforced"
    assert result["result"] == "FAIL"
    # Preserve every case in output; never silently omit one.
    assert len(result["cases"]) == 6
    plan_cases = [case for case in result["cases"] if case["status"] != "excluded_by_policy"]
    assert len(plan_cases) == 4
    assert plan_cases[0]["status"] == "fail"
    assert plan_cases[0]["error"] == "timeout"
    for case in plan_cases[1:]:
        assert case["status"] == "not_run"
        assert case["ok"] is False
        assert case["error"] == "deadline_exceeded"


# --------------------------------------------------------------------------- Arguments and CLI


def test_base_url_policy_rejects_non_loopback_and_production_ports(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    output = tmp_path / "out.json"
    for base in (
        "https://127.0.0.1:8010",
        "http://10.0.0.5:8010",
        "http://localhost:8010",
        "http://127.0.0.1:8000",
        "http://127.0.0.1:8080",
        "http://127.0.0.1:8317",
        "http://127.0.0.1:8010/api",
    ):
        with pytest.raises(cv.VerifyUsageError):
            cv.run_probes(candidate, base, output)


def test_run_refuses_to_overwrite_source(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    with pytest.raises(cv.VerifyUsageError):
        cv.run_probes(candidate, "http://127.0.0.1:8010", candidate)


def test_unknown_adapter_is_usage_error(tmp_path: Path) -> None:
    raw = {
        "providers": {"bad": {"adapter": "litellm", "billing": "plan", "models": {"m": {}}}},
        "model_aliases": {"x": ["bad/m"]},
    }
    candidate = tmp_path / "bad.yaml"
    candidate.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(cv.VerifyUsageError):
        cv.run_probes(candidate, "http://127.0.0.1:8010", tmp_path / "o.json")


def test_no_plan_cases_requires_explicit_paid(tmp_path: Path) -> None:
    raw = {
        "providers": {
            "only_paid": {"adapter": "openai_compatible", "billing": "payg", "models": {"m": {}}}
        },
        "model_aliases": {"x": ["only_paid/m"]},
    }
    candidate = tmp_path / "paid.yaml"
    candidate.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(cv.VerifyUsageError):
        cv.run_probes(candidate, "http://127.0.0.1:8010", tmp_path / "o.json")


def test_cli_exit_codes(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    probe = tmp_path / "cli-probe.yaml"

    assert cv.main(["config", "--candidate", str(candidate), "--output", str(probe)]) == 0
    assert probe.is_file()

    # Usage error = 2.
    assert (
        cv.main(
            [
                "run",
                "--candidate",
                str(candidate),
                "--base-url",
                "http://127.0.0.1:8000",
                "--output",
                str(tmp_path / "o.json"),
            ]
        )
        == 2
    )
    assert cv.main([]) == 2

    aliases = probe_aliases(candidate, tmp_path)
    with fake_gateway(aliases) as (_state, base):
        assert (
            cv.main(
                [
                    "run",
                    "--candidate",
                    str(candidate),
                    "--base-url",
                    base,
                    "--output",
                    str(tmp_path / "pass.json"),
                ]
            )
            == 0
        )
        assert (
            cv.main(
                [
                    "run",
                    "--candidate",
                    str(candidate),
                    "--base-url",
                    base,
                    "--output",
                    str(tmp_path / "fail.json"),
                ]
            )
            == 0
        )

    target_alias = cv.probe_alias("plan_a", "claude-x")
    with fake_gateway(aliases, mode_by_alias={target_alias: "wrong_provider"}) as (_state, base):
        assert (
            cv.main(
                [
                    "run",
                    "--candidate",
                    str(candidate),
                    "--base-url",
                    base,
                    "--output",
                    str(tmp_path / "bad.json"),
                ]
            )
            == 1
        )


# --------------------------------------------------------------------------- Upstream quota exhaustion

def test_upstream_quota_exhaustion_is_degraded_not_hard_fail(tmp_path: Path) -> None:
    """Real upstream quota exhaustion (429/503) must not block same-version promotion; retain failure readings.

    The 2026-11-09 measurement found exhausted Codex/Opus subscriptions returning 503/429 per leg.
    These failures do not establish candidate code/protocol defects; record degraded, while other errors remain FAIL.
    """
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    alias = cv.probe_alias("plan_a", "claude-x")
    out = tmp_path / "degraded.json"
    with fake_gateway(aliases, mode_by_alias={alias: "status_503"}) as (_state, base):
        assert cv.main([
            "run", "--candidate", str(candidate), "--base-url", base,
            "--output", str(out),
        ]) == 0

    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["result"] == "PASS_WITH_DEGRADED"
    assert {item["provider"] for item in data["degraded"]} == {"plan_a"}
    statuses = {
        (case["provider"], case["stream"]): case["status"]
        for case in data["cases"]
        if case["provider"] == "plan_a"
    }
    assert set(statuses.values()) == {"degraded"}
    # Preserve failures: error retains its upstream status code and must not become ok.
    assert {case["error"] for case in data["cases"] if case["provider"] == "plan_a"} == {"http_503"}


def test_non_quota_failure_is_still_hard_fail(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    alias = cv.probe_alias("plan_a", "claude-x")
    out = tmp_path / "hard.json"
    with fake_gateway(aliases, mode_by_alias={alias: "status_500"}) as (_state, base):
        # HTTP 500 is not DEGRADABLE_ERRORS (only 429/502/503 qualify) and must remain FAIL.
        assert cv.main([
            "run", "--candidate", str(candidate), "--base-url", base,
            "--output", str(out),
        ]) == 1
    assert json.loads(out.read_text(encoding="utf-8"))["result"] == "FAIL"


# --------------------------------------------------------------------------- manifest


def test_cpa_manifest_binds_sha_and_only_whitelisted_identity(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)
    manifest = {
        "binary_sha256": "a" * 64,
        "runtime_config_sha256": "b" * 64,
        "binary_path": "/isolated/cpa",
        "created_at": "2026-11-07T00:00:00Z",
        "secret_token": "sk-do-not-leak",
        "config": {"config_sha256": "c" * 64, "api_key": "sk-nested-secret"},
    }
    manifest_path = tmp_path / "cpa-manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result, _state = run_on(
        candidate, tmp_path, aliases, cpa_manifest=manifest_path, output_name="manifest.json"
    )

    assert result["cpa_manifest"]["sha256"] == hashlib.sha256(
        manifest_path.read_bytes()
    ).hexdigest()
    assert result["cpa_manifest"]["binary_sha256"] == "a" * 64
    assert result["cpa_manifest"]["runtime_config_sha256"] == "b" * 64
    assert result["cpa_manifest"]["config.config_sha256"] == "c" * 64
    dumped = json.dumps(result)
    assert "sk-do-not-leak" not in dumped
    assert "sk-nested-secret" not in dumped
    assert "secret_token" not in dumped


def test_output_does_not_leak_error_body_or_headers(tmp_path: Path) -> None:
    candidate = make_candidate(tmp_path)
    aliases = probe_aliases(candidate, tmp_path)

    result, _state = run_on(candidate, tmp_path, aliases, mode="status_500")
    dumped = json.dumps(result)

    assert result["result"] == "FAIL"
    assert all(
        case["error"] == "http_500"
        for case in result["cases"]
        if case["status"] != "excluded_by_policy"
    )
    assert "sk-should-not-leak" not in dumped
    assert "upstream secret" not in dumped
    assert "x-gateway" not in dumped
