"""Explicit SSE errors cannot be canceled by visible text/termination frames; MockTransport only."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest
import yaml

PATH = Path(__file__).resolve().parents[1] / "staging" / "cpa_verify.py"
SPEC = importlib.util.spec_from_file_location("cpa_verify_sse_error_test", PATH)
CV = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = CV
SPEC.loader.exec_module(CV)
SECRET = "SYNTHETIC_UPSTREAM_PRIVATE_MESSAGE"


def wire(protocol, error=None):
    text = ({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "partial text"}}
            if protocol == "anthropic" else {"choices": [{"delta": {"content": "partial text"}}]})
    frames = ["data: " + json.dumps(text)]
    if error == "typed":
        frames.append("data: " + json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": SECRET}}))
    elif error == "named":
        frames.append("event: error\ndata: " + json.dumps({"message": SECRET}))
    elif error == "object":
        frames.append("data: " + json.dumps({"error": {"message": SECRET}}))
    frames.append("data: " + (json.dumps({"type": "message_stop"}) if protocol == "anthropic" else "[DONE]"))
    return ("\n\n".join(frames) + "\n\n").encode()


@pytest.mark.parametrize("protocol", ["anthropic", "openai"])
@pytest.mark.parametrize("error", ["typed", "named", "object"])
def test_explicit_sse_error_rejects_even_with_text_and_stop(protocol, error):
    with pytest.raises(CV._ProbeError) as observed:
        CV._sse_result(wire(protocol, error).split(b"\n"), protocol)
    assert observed.value.code == "upstream_sse_error"
    assert SECRET not in str(observed.value)


@pytest.mark.parametrize("protocol", ["anthropic", "openai"])
def test_healthy_sse_keeps_visible_text_and_termination(protocol):
    assert CV._sse_result(wire(protocol).split(b"\n"), protocol) == ("partial text", True)


@pytest.mark.parametrize("protocol", ["anthropic", "openai"])
def test_run_probes_persists_stream_error_instead_of_pass(tmp_path, monkeypatch, protocol):
    candidate = tmp_path / "candidate.yaml"
    candidate.write_text(yaml.safe_dump({
        "providers": {"synthetic": {"adapter": protocol, "billing": "plan", "models": {"synthetic-model": {}}}},
        "model_aliases": {},
    }))
    before = candidate.read_bytes()
    requests, responses, clients = [], [], []

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        assert request.url.host == "127.0.0.1"
        assert body["model"] == CV.probe_alias("synthetic", "synthetic-model")
        headers = {"x-gateway-provider": "synthetic", "x-gateway-model": "synthetic-model"}
        if body["stream"]:
            headers["content-type"] = "text/event-stream"
            response = httpx.Response(200, headers=headers, content=wire(protocol, "typed"))
        else:
            payload = ({"content": [{"type": "text", "text": "complete text"}]}
                       if protocol == "anthropic" else {"choices": [{"message": {"content": "complete text"}}]})
            response = httpx.Response(200, headers=headers, json=payload)
        responses.append(response)
        return response

    client_type = httpx.Client
    def client(**kwargs):
        instance = client_type(transport=httpx.MockTransport(handle), **kwargs)
        clients.append(instance)
        return instance
    monkeypatch.setattr(CV.httpx, "Client", client)
    output = tmp_path / "result.json"
    result = CV.run_probes(candidate, "http://127.0.0.1:18011", output)
    assert result["result"] == "FAIL"
    assert result["degraded"] == []
    stream = next(case for case in result["cases"] if case["stream"])
    assert stream["status"] == "fail"
    assert stream["ok"] is False
    assert stream["error"] == "upstream_sse_error"
    assert next(case for case in result["cases"] if not case["stream"])["ok"] is True
    assert len(requests) == 2
    assert all(response.is_closed for response in responses)
    assert all(instance.is_closed for instance in clients)
    assert SECRET not in output.read_text()
    assert json.loads(output.read_text()) == result
    assert candidate.read_bytes() == before
