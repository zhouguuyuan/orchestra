"""Offline regression for native matrix SSE criteria; never start CPA binary, CLI or network."""
from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "staging"))
import cpa_native_matrix as matrix  # noqa: E402


def event(name, payload):
    return f"event: {name}\ndata: {json.dumps(payload)}\n\n"


def stream(*, error=None, split_usage=False, stop_reason="end_turn"):
    wire = event("message_start", {
        "type": "message_start", "message": {"usage": {"input_tokens": 10}},
    }) + event("content_block_delta", {
        "type": "content_block_delta", "index": 0,
        "delta": {"type": "text_delta", "text": "hello native stream"},
    })
    if error == "named":
        wire += event("error", {"message": "synthetic failure"})
    elif error == "typed":
        wire += event("message", {"type": "error", "error": {"type": "api_error"}})
    elif error == "field":
        wire += event("message", {"error": {"type": "api_error"}})
    wire += event("message_delta", {
        "type": "message_delta", "delta": {"stop_reason": stop_reason},
        "usage": {"output_tokens": 4} if split_usage else {
            "input_tokens": 10, "output_tokens": 4,
        },
    }) + event("message_stop", {"type": "message_stop"})
    return wire


@pytest.fixture(autouse=True)
def forbid_binary(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail("Offline tests must not start or read the CPA binary")
    monkeypatch.setattr(matrix, "native_stack", denied)
    monkeypatch.setattr(matrix.cpa, "verify_binary", denied)


def transport(monkeypatch, wire):
    response = io.BytesIO(wire.encode())
    response.status = 200
    response.getheader = lambda name: "text/event-stream"
    requests = []

    def request(*args, **kwargs):
        requests.append((args, kwargs))

    conn = SimpleNamespace(
        request=request, getresponse=lambda: response, close=response.close,
    )
    monkeypatch.setattr(matrix, "_connection", lambda *args: conn)

    def find(marker, *, path):
        assert marker == matrix.MATRIX_MARKERS["text_stream"]
        assert path == "/v1internal:streamGenerateContent"
        return {"query": "alt=sse"}

    stack = SimpleNamespace(
        base_url="http://127.0.0.1:1", client_key="fake-client",
        model_a="fake-a", model_b="fake-b",
        binary_sha256="synthetic-not-a-binary-check", mock_port=2, cpa_port=1,
        mock=SimpleNamespace(find=find, snapshot=lambda: []), log_tail=lambda: "",
    )
    return stack, response, requests


@pytest.mark.parametrize("error", ["named", "typed", "field"])
def test_error_cannot_be_cancelled_by_text_usage_and_stop(monkeypatch, error):
    stack, response, requests = transport(monkeypatch, stream(error=error))
    result = matrix.case_text_sse(stack, 1)
    assert result["ok"] is False
    assert result["detail"]["saw_error"] is True
    assert response.closed
    assert len(requests) == 1


def test_missing_completion_reason_is_not_success(monkeypatch):
    stack, response, requests = transport(monkeypatch, stream(stop_reason=None))
    assert matrix.case_text_sse(stack, 1)["ok"] is False
    assert response.closed
    assert len(requests) == 1


@pytest.mark.parametrize("split_usage", [False, True])
def test_healthy_stream_preserves_usage_across_events(monkeypatch, split_usage):
    wire = stream(split_usage=split_usage)
    parsed = matrix.parse_anthropic_sse(wire.splitlines())
    assert parsed["usage"] == {"input_tokens": 10, "output_tokens": 4}
    stack, response, requests = transport(monkeypatch, wire)
    result = matrix.case_text_sse(stack, 1)
    assert result["ok"] is True
    assert result["detail"]["usage"] == parsed["usage"]
    assert response.closed
    assert len(requests) == 1


def test_usage_updates_are_cumulative_not_additive():
    wire = stream(split_usage=True)
    wire += event("message_delta", {
        "type": "message_delta", "usage": {"output_tokens": 6},
        "delta": {"stop_reason": "end_turn"},
    })
    assert matrix.parse_anthropic_sse(wire.splitlines())["usage"] == {
        "input_tokens": 10, "output_tokens": 6,
    }


@pytest.mark.parametrize("error, cleanup_failure", [
    ("named", False), ("typed", False), ("field", False), (None, False), (None, True),
])
def test_matrix_persists_real_sse_case_verdict(monkeypatch, tmp_path, error, cleanup_failure):
    # Explicit substitutes for the other nine cases verify aggregation/persistence only, not full-matrix acceptance.
    stack, response, requests = transport(monkeypatch, stream(error=error))

    @contextlib.contextmanager
    def isolated_stack(**kwargs):
        yield stack
        if cleanup_failure:
            raise matrix.MatrixError("synthetic cleanup failed")

    monkeypatch.setattr(matrix, "native_stack", isolated_stack)
    monkeypatch.setattr(matrix.cpa, "landlock_abi", lambda: 4)
    monkeypatch.setattr(matrix, "wait_for_models", lambda *a, **k: {"fake-a", "fake-b"})
    others = {
        "case_text_nonstream": "native_google_to_anthropic_nonstream",
        "case_tools_roundtrip": "two_tool_use_and_tool_result_roundtrip",
        "case_thinking_replay": "thinking_signature_history_replay",
        "case_prefixes_isolated": "two_isolated_prefixes",
        "case_wrong_prefix": "wrong_prefix_rejected_without_upstream",
        "case_401": "upstream_401_not_success",
        "case_429": "upstream_429_not_success",
        "case_500": "upstream_500_not_success",
        "case_truncated_sse": "truncated_sse_not_success",
    }
    for function, name in others.items():
        monkeypatch.setattr(matrix, function, lambda *a, name=name: {
            "name": name, "ok": True, "synthetic_test_stub": True,
        })
    output = tmp_path / "evidence.json"
    rc = matrix.run_matrix(output, binary="synthetic-unused", timeout=1)
    evidence = json.loads(output.read_text())
    expected = error is None and not cleanup_failure
    assert evidence["ok"] is expected
    assert rc == (0 if expected else 1)
    sse = next(c for c in evidence["cases"] if c["name"] == "native_google_to_anthropic_sse")
    assert sse["ok"] is (error is None)
    assert sse["detail"]["saw_error"] is (error is not None)
    if cleanup_failure:
        assert evidence["error"] == "MatrixError: synthetic cleanup failed"
    assert response.closed
    assert len(requests) == 1
