"""HTTP 后继真实走网关工具循环；所有上游与互联网搜索均为合成数据。"""
import asyncio
import copy
import json

import httpx
import pytest

from orchestra.core.ir import Event
from orchestra.core.protocols.anthropic import AnthropicCodec
from orchestra.core.stream import SSESplitter
from orchestra.server_search import SearchError
from test_claude_bridge import body, client_for, make_app


BASIC = {"type": "web_search_20250305", "name": "web_search", "max_uses": 2}
ROWS = [{"type": "web_search_result", "title": "公开文档", "url": "https://example.com/docs", "content": "实际资料"}]


def reply(content, stop="end_turn"):
    return {"id": "msg_http", "type": "message", "role": "assistant", "model": "backup",
            "content": content, "stop_reason": stop, "usage": {"input_tokens": 4, "output_tokens": 3}}


def upstream_response(payload, content, stop="end_turn"):
    result = reply(content, stop)
    if not payload.get("stream"):
        return httpx.Response(200, json=result)
    events = [Event("start", id="msg_http", usage=None)]
    for block in content:
        if block["type"] == "text":
            events.append(Event("text", text=block["text"]))
        else:
            events += [Event("tool_start", id=block["id"], name=block["name"]),
                       Event("tool_args", text=json.dumps(block["input"]))]
    from orchestra.core.ir import Usage
    events += [Event("usage", usage=Usage(input=4, output=3)), Event("stop", stop=stop)]
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=b"".join(AnthropicCodec().render_stream(events, "backup")))


def blocks_from(response, stream):
    if not stream:
        return response.json()["content"]
    frames = [json.loads(data) for data in SSESplitter().feed(response.content)]
    assert not [frame for frame in frames if frame["type"] == "error"], frames
    assert len([frame for frame in frames if frame["type"] == "message_start"]) == 1
    assert len([frame for frame in frames if frame["type"] == "message_stop"]) == 1
    return [frame["content_block"] for frame in frames if frame["type"] == "content_block_start"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
def test_http_search_round_trip_and_client_tool_continuation(tmp_path, monkeypatch, stream, mixed):
    async def check():
        app = make_app(tmp_path, monkeypatch, mode="quota")
        gw = app.state.gateway
        calls, searches = [], []
        async def search(query, definition):
            searches.append((query, definition))
            return ROWS
        monkeypatch.setattr("orchestra.http_search.search_web", search)

        def respond(request):
            payload = json.loads(request.content)
            calls.append(copy.deepcopy(payload))
            assert not any(tool.get("type", "custom").startswith("web_search") for tool in payload.get("tools", []))
            if len(calls) == 1:
                content = [{"type": "tool_use", "id": "s1", "name": "web_search", "input": {"query": "public docs"}}]
                if mixed:
                    content.append({"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "input.txt"}})
                return upstream_response(payload, content, "tool_use")
            if len(calls) == 2 and not mixed:
                assert "https://example.com/docs" in json.dumps(payload)
                return upstream_response(payload, [{"type": "text", "text": "已搜索 https://example.com/docs"},
                    {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "input.txt"}}], "tool_use")
            assert "实际文件" in json.dumps(payload, ensure_ascii=False)
            assert "https://example.com/docs" in json.dumps(payload)
            return upstream_response(payload, [{"type": "text", "text": "完成 https://example.com/docs"}])
        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        request = body(stream)
        request["tools"].append(BASIC)
        original = copy.deepcopy(request)
        try:
            async with client_for(app) as client:
                # 使用 JSON 开始客户端工具往返，SSE 则独立验证同一协议循环。
                request["stream"] = False
                first = await client.post("/v1/messages", json=request, headers={"x-session-id": "search-client"})
                assert first.status_code == 200, first.text
                content = blocks_from(first, False)
                assert [b["type"] for b in content].count("server_tool_use") == 1
                result = next(b for b in content if b["type"] == "web_search_tool_result")
                assert result["content"] == ROWS
                assert any(b.get("id") == result["tool_use_id"] for b in content)
                assert [b["name"] for b in content if b["type"] == "tool_use"] == ["Read"]
                assert first.json()["stop_reason"] == "tool_use"
                assert len(gw.native_messages.sessions) == 1
                request["messages"] += [{"role": "assistant", "content": content},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "r1", "content": "实际文件"}]}]
                request["stream"] = stream
                last = await client.post("/v1/messages", json=request, headers={"x-session-id": "search-client"})
                assert last.status_code == 200, last.text
                blocks_from(last, stream)
                assert "https://example.com/docs" in last.text
                assert len(searches) == 1
                assert len(calls) == (2 if mixed else 3)
                assert not gw.native_messages.sessions
                assert original["tools"][-1] == BASIC
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", [False, True])
def test_http_search_json_sse_error_and_usage(tmp_path, monkeypatch, stream, failure):
    async def check():
        app = make_app(tmp_path, monkeypatch, mode="quota")
        gw = app.state.gateway
        calls = []
        async def search(query, definition):
            if failure:
                raise SearchError("synthetic failure")
            return ROWS
        monkeypatch.setattr("orchestra.http_search.search_web", search)
        def respond(request):
            payload = json.loads(request.content)
            calls.append(payload)
            if len(calls) == 1:
                return upstream_response(payload, [{"type": "tool_use", "id": "s", "name": "web_search", "input": {"query": "public docs"}}], "tool_use")
            assert payload["messages"][-1]["content"][0]["is_error"] is failure
            assert payload["tool_choice"] == {"type": "auto"}
            return upstream_response(payload, [{"type": "text", "text": "完成"}])
        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        request = body(stream)
        request["tools"] = [BASIC]
        request["tool_choice"] = {"type": "tool", "name": "web_search"}
        try:
            async with client_for(app) as client:
                response = await client.post("/v1/messages", json=request)
                assert response.status_code == 200, response.text
                blocks = blocks_from(response, stream)
                result = next(b for b in blocks if b["type"] == "web_search_tool_result")
                assert result["content"] == ({"type": "web_search_tool_result_error", "error_code": "unavailable"} if failure else ROWS)
                assert not [b for b in blocks if b["type"] == "tool_use"]
                if not stream:
                    assert response.json()["usage"]["input_tokens"] == 8
                    assert response.json()["usage"]["output_tokens"] == 6
                assert len(calls) == 2
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_incomplete_or_refused_search_never_executes(tmp_path, monkeypatch, stop):
    async def check():
        app = make_app(tmp_path, monkeypatch, mode="quota")
        gw = app.state.gateway
        async def search(*args):
            pytest.fail("不得执行截断/拒绝的工具")
        monkeypatch.setattr("orchestra.http_search.search_web", search)
        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200,
            json=reply([{"type": "tool_use", "id": "s", "name": "web_search", "input": {"query": "public"}}], stop))))
        request = body()
        request["tools"] = [BASIC]
        try:
            async with client_for(app) as client:
                response = await client.post("/v1/messages", json=request)
                assert response.status_code == 200, response.text
                assert response.json()["stop_reason"] == stop
                assert not [b for b in response.json()["content"] if b["type"] in {"tool_use", "server_tool_use", "web_search_tool_result"}]
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_no_provider_after_search_does_not_rearm_delivered_tool_result(tmp_path, monkeypatch):
    from test_native_concurrency import continuation

    async def check():
        app = make_app(tmp_path, monkeypatch, mode="tool_quota")
        gw = app.state.gateway
        calls = []

        def respond(request):
            calls.append(json.loads(request.content))
            return upstream_response(calls[-1], [{"type": "tool_use", "id": "s1", "name": "web_search",
                                                  "input": {"query": "public docs"}}], "tool_use")

        async def search(query, definition):
            gw.ledger.set_provider_disabled("api", True)
            return ROWS

        monkeypatch.setattr("orchestra.http_search.search_web", search)
        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            async with client_for(app) as client:
                initial = body()
                initial["tools"].append(BASIC)
                first = await client.post("/v1/messages", json=initial)
                follow = continuation(initial, first.json(), "已执行")
                response = await client.post("/v1/messages", json=follow)
                assert response.status_code == 503 and response.json()["error"]["type"] == "no_provider_available"
                assert len(calls) == 1 and not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_search_history_is_context_and_input_unchanged():
    from orchestra.http_search import search_body
    request = body()
    request["tools"] = [BASIC]
    request["messages"] += [{"role": "assistant", "content": [
        {"type": "server_tool_use", "id": "srvtoolu_old", "name": "web_search", "input": {"query": "old"}},
        {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_old", "content": ROWS}]}]
    original = copy.deepcopy(request)
    adapted = search_body(request)
    assert request == original
    assert all(block["type"] == "text" for block in adapted["messages"][-1]["content"])
    assert "https://example.com/docs" in json.dumps(adapted)


@pytest.mark.parametrize("stream", [False, True])
def test_search_budget_parallel_calls_and_source_constraints(tmp_path, monkeypatch, stream):
    async def check():
        app = make_app(tmp_path, monkeypatch, mode="quota")
        gw = app.state.gateway
        calls, searches = [], []
        async def search(query, definition):
            searches.append(query)
            assert definition["allowed_domains"] == ["example.com"]
            return ROWS
        monkeypatch.setattr("orchestra.http_search.search_web", search)
        def respond(request):
            payload = json.loads(request.content)
            calls.append(payload)
            if len(calls) == 1:
                return upstream_response(payload, [
                    {"type": "tool_use", "id": "s1", "name": "web_search", "input": {"query": "first"}},
                    {"type": "tool_use", "id": "s2", "name": "web_search", "input": {"query": "second"}}], "tool_use")
            assert not payload["tools"]
            results = payload["messages"][-1]["content"]
            assert len(results) == 2 and results[1]["is_error"] is True
            return upstream_response(payload, [{"type": "text", "text": "完成"}])
        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        request = body(stream)
        request["tools"] = [{**BASIC, "max_uses": 1, "allowed_domains": ["example.com"]}]
        try:
            async with client_for(app) as client:
                response = await client.post("/v1/messages", json=request)
                assert response.status_code == 200, response.text
                blocks = blocks_from(response, stream)
                results = [b for b in blocks if b["type"] == "web_search_tool_result"]
                assert results[1]["content"]["error_code"] == "max_uses_exceeded"
                assert searches == ["first"]
                assert len(calls) == 2
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("consume", [False, True])
def test_closing_search_stream_releases_session_without_replay(tmp_path, monkeypatch, consume):
    async def check():
        app = make_app(tmp_path, monkeypatch, mode="quota")
        gw = app.state.gateway
        calls = []
        async def search(*args):
            pytest.fail("在 server_tool_use 发出时取消，不能执行搜索")
        monkeypatch.setattr("orchestra.http_search.search_web", search)
        def respond(request):
            payload = json.loads(request.content)
            calls.append(payload)
            return upstream_response(payload, [{"type": "tool_use", "id": "s", "name": "web_search", "input": {"query": "public"}}], "tool_use")
        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        request = body(True)
        request["tools"] = [BASIC]
        try:
            result = await gw.handle("anthropic", request)
            if consume:
                async for chunk in result.stream:
                    if b"server_tool_use" in chunk:
                        break
            await result.stream.aclose()
            assert len(calls) == 1
            assert not gw.native_messages.sessions
            assert not gw.stats()["active"]
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_search_continuation_failure_is_stream_error_not_success(tmp_path, monkeypatch):
    async def check():
        app = make_app(tmp_path, monkeypatch, mode="quota")
        gw = app.state.gateway
        calls = []
        async def search(*args):
            return ROWS
        monkeypatch.setattr("orchestra.http_search.search_web", search)
        def respond(request):
            payload = json.loads(request.content)
            calls.append(payload)
            if len(calls) == 1:
                return upstream_response(payload, [{"type": "tool_use", "id": "s", "name": "web_search", "input": {"query": "public"}}], "tool_use")
            return httpx.Response(403, json={"error": {"type": "permission_error", "message": "synthetic denial"}})
        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        request = body(True)
        request["tools"] = [BASIC]
        try:
            async with client_for(app) as client:
                response = await client.post("/v1/messages", json=request)
                frames = [json.loads(data) for data in SSESplitter().feed(response.content)]
                assert any(frame["type"] == "error" for frame in frames)
                assert not any(frame["type"] == "message_stop" for frame in frames)
                assert len(calls) == 2
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())
