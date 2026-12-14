"""Native verifier SSE evidence consumption; CLI/upstream substitutes and owned loopback HTTP only."""
from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.request import ProxyHandler, Request, build_opener

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from staging import verify_native_messages as native  # noqa: E402

SECRET = "synthetic-upstream-error-must-not-be-saved"
URL = "https://example.com/docs"


def event(name, data):
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


def wire(fault):
    body = event("message_start", {"type": "message_start"})
    for block in [
        {"type": "text", "text": "synthetic reply"},
        {"type": "server_tool_use", "id": "search-1", "name": "web_search"},
        {"type": "web_search_tool_result", "tool_use_id": "search-1",
         "content": [{"url": URL, "title": "synthetic source"}]},
    ]:
        body += event("content_block_start", {"type": "content_block_start", "content_block": block})
    if fault == "named":
        body += event("error", {"message": SECRET})
    elif fault == "typed":
        body += event("message", {"type": "error", "error": {"message": SECRET}})
    elif fault == "field":
        body += event("message", {"error": {"message": SECRET}})
    elif fault == "malformed":
        body += 'event: message\ndata: {bad json\n\n'
    elif fault == "over_limit":
        body += ": " + "." * (2 * 1024 * 1024) + "\n\n"
        body += event("error", {"message": SECRET})
    return (body if fault == "no_stop" else body + event("message_stop", {"type": "message_stop"})).encode()


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("fault", ["named", "typed", "field", "malformed", "over_limit", "no_stop", None])
def test_real_proxy_persists_sse_failure_without_error_body(monkeypatch, tmp_path, capsys, search, fault):
    payload = wire(fault)
    forwarded = []
    received = []

    @contextlib.contextmanager
    def upstream(method, url, **kwargs):
        assert method == "POST" and url == "http://127.0.0.1:1/v1/messages"
        forwarded.append(kwargs["json"])
        response = SimpleNamespace(
            status_code=200,
            headers={"content-type": "text/event-stream", "x-gateway-provider": "seatmux",
                     "x-gateway-account": "synthetic-account",
                     "x-gateway-reason": "canonical-native:hydrogen4"},
            iter_bytes=lambda: iter([payload[:19], payload[19:]]),
        )
        yield response

    def client(*args, **kwargs):
        kwargs["receipt"]["descendants_at_exit"] = False
        # Replace official CLI startup; call only the local proxy created by this run, never fake Gateway/external network.
        endpoint = kwargs["env"]["ANTHROPIC_BASE_URL"]
        assert endpoint.startswith("http://127.0.0.1:")
        opener = build_opener(ProxyHandler({}))
        for _ in range(3):
            body = {"model": "agentos-subordinate", "stream": True,
                    "messages": [{"role": "user", "content": "synthetic tool step"}],
                    "tools": [{"type": "web_search_20250305"}] if search else []}
            request = Request(endpoint + "/v1/messages", json.dumps(body).encode(),
                              {"Content-Type": "application/json"})
            with opener.open(request, timeout=5) as response:
                received.append(response.read())
        if search:
            parent = {"model": "agentos-superior", "messages": [{"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "synthetic", "content": URL},
            ]}]}
            with opener.open(Request(endpoint + "/v1/messages", json.dumps(parent).encode(),
                                      {"Content-Type": "application/json"}), timeout=5) as response:
                response.read()
        workspace = kwargs["cwd"]
        (workspace / "output.txt").write_bytes((workspace / "input.txt").read_bytes())
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "subtype": "success", "is_error": False, "permission_denials": [],
            "result": "synthetic CLI substitute",
        }), stderr="")

    def forbidden(*args, **kwargs):
        pytest.fail("Synthetic verification of an existing gateway must not start real CLIs or services")

    monkeypatch.setattr(native.shutil, "which", lambda _: "/synthetic/claude")
    monkeypatch.setattr(native.subprocess, "Popen", forbidden)
    monkeypatch.setattr(native, "_run_client", client)
    monkeypatch.setattr(native.httpx, "stream", upstream)
    monkeypatch.setattr(native.httpx, "get", lambda *a, **k: SimpleNamespace(status_code=200))
    output = tmp_path / "receipt.json"
    if fault:
        with pytest.raises(ValueError, match="acceptance did not pass"):
            native.run(tmp_path / "unused.yaml", output, "http://127.0.0.1:1", search=search)
    else:
        assert native.run(tmp_path / "unused.yaml", output, "http://127.0.0.1:1", search=search)["status"] == "success"
    receipt = json.loads(output.read_text())
    assert receipt["status"] == ("error" if fault else "success")
    assert receipt["exit_code"] == 0 and receipt["file_exact_match"] is True
    assert len(forwarded) == len(receipt["requests"]) == len(received) == 3
    assert received == [payload] * 3, "Observation failure must not rewrite or truncate raw forwarded bytes"
    if fault == "over_limit":
        assert all(row.get("error") == "sse_observation_limit" for row in receipt["requests"])
    elif fault:
        assert all(row.get("stream_errors") for row in receipt["requests"])
    assert SECRET not in output.read_text()
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
