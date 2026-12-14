"""Server-side search protocol, provenance, constraints and failures; no public network access."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from orchestra import server_search as search


BASIC = {"type": "web_search_20250305", "name": "web_search"}
TEXT = "Title: Public docs\nURL: https://docs.example.com/guide\nPublished: N/A\nHighlights:\nUseful content\n\n---\n\nTitle: Other\nURL: https://other.example.net/page\nHighlights:\nOther content"


@pytest.mark.parametrize("extra", [
    {"type": "web_search_20260209"}, {"user_location": {"country": "US"}},
    {"allowed_callers": ["code_execution_20260120"]}, {"max_uses": True}, {"max_uses": 0},
    {"allowed_domains": ["https://example.com"]}, {"allowed_domains": []},
    {"allowed_domains": ["example.com"], "blocked_domains": ["other.com"]},
])
def test_unsupported_constraints_are_rejected(extra):
    with pytest.raises(search.SearchError):
        search.validate_search({**BASIC, **extra})


@pytest.mark.parametrize("extra,urls", [
    ({}, ["https://docs.example.com/guide", "https://other.example.net/page"]),
    ({"allowed_domains": ["example.com/guide"]}, ["https://docs.example.com/guide"]),
    ({"blocked_domains": ["example.com"]}, ["https://other.example.net/page"]),
    ({"allowed_domains": ["absent.example"]}, []),
])
def test_source_parsing_and_domain_constraints(extra, urls):
    rows = search.parse_results({"content": [{"type": "text", "text": TEXT}]}, {**BASIC, **extra})
    assert [r["url"] for r in rows] == urls
    assert all(r["title"] and "content" in r for r in rows)


@pytest.mark.parametrize("result", [{"isError": True}, {"content": "wrong"},
    {"content": [{"type": "text", "text": "No results or changed format"}]}])
def test_missing_or_error_results_are_not_success(result):
    with pytest.raises(search.SearchError):
        search.parse_results(result, BASIC)


@pytest.mark.parametrize("sse", [False, True])
def test_mcp_initialize_discovery_call_cleanup(tmp_path, monkeypatch, sse):
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"web-search": {
        "type": "http", "url": "https://search.example/mcp"}}}))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    requests = []

    def handle(request):
        requests.append(request)
        assert "authorization" not in request.headers and "x-api-key" not in request.headers
        if request.method == "DELETE":
            return httpx.Response(204)
        data = json.loads(request.content)
        method = data["method"]
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05"}
        elif method == "tools/list":
            assert request.headers["mcp-session-id"] == "test-session"
            result = {"tools": [{"name": "web_search_exa", "inputSchema": {
                "properties": {"query": {}, "objective": {}, "numResults": {}}, "required": ["query", "objective"]}}]}
        else:
            assert method == "tools/call"
            assert data["params"]["arguments"]["query"] == "public docs"
            assert "objective" in data["params"]["arguments"]
            result = {"content": [{"type": "text", "text": TEXT}]}
        payload = {"jsonrpc": "2.0", "id": data["id"], "result": result}
        headers = {"Mcp-Session-Id": "test-session"}
        if sse:
            return httpx.Response(200, headers={**headers, "Content-Type": "text/event-stream"},
                text="event: message\ndata: " + json.dumps(payload) + "\n\n")
        return httpx.Response(200, headers=headers, json=payload)

    original = httpx.AsyncClient
    monkeypatch.setattr(search.httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handle)))
    rows = asyncio.run(search.search_web("public docs", BASIC))
    assert len(rows) == 2
    assert len(requests) == 5
    assert requests[-1].method == "DELETE"


@pytest.mark.parametrize("response", [httpx.Response(429), httpx.Response(200, json={"id": 9, "result": {}}),
    httpx.Response(200, text="bad JSON"), httpx.Response(200, json={"id": 1, "error": {"code": -1}})])
def test_rpc_failures_are_actionable(response):
    with pytest.raises(search.SearchError):
        search._rpc_payload(response, 1)


def test_opaque_search_blocks_match_json_and_sse():
    from orchestra.core.ir import Collector, Event
    from orchestra.core.protocols.anthropic import AnthropicCodec
    from orchestra.core.stream import SSESplitter

    blocks = [{"type": "server_tool_use", "id": "srvtoolu_test", "name": "web_search", "input": {"query": "public"}},
              {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_test", "content": []}]
    events = [Event("start", id="msg_test"), Event("text", text="before"),
              *(Event("provider_block", raw=b) for b in blocks), Event("text", text="after"), Event("stop", stop="end_turn")]
    collector = Collector()
    for event in events:
        collector.add(event)
    codec = AnthropicCodec()
    rendered = codec.render(collector.finish(), "public-model")
    assert rendered["content"][1:3] == blocks
    stream = b"".join(codec.render_stream(events, "public-model"))
    payloads = [json.loads(s) for s in SSESplitter().feed(stream)]
    starts = [p for p in payloads if p["type"] == "content_block_start"]
    stops = [p for p in payloads if p["type"] == "content_block_stop"]
    assert [p["content_block"] for p in starts[1:3]] == blocks
    assert len(starts) == len(stops) == 4
    assert payloads[-1]["type"] == "message_stop"
