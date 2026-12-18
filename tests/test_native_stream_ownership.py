"""流取消和不完整工具轮不能长期占用后继、留下伪活动会话。"""
import asyncio
import time

import httpx
import pytest
from test_claude_bridge import body, make_app


@pytest.mark.parametrize("stage", ["before_headers", "before_consume", "mid_stream", "expired"])
def test_cancelled_probe_releases_only_its_own_ticket(tmp_path, monkeypatch, stage):
    async def check():
        gw = make_app(tmp_path, monkeypatch).state.gateway
        gw.native_messages.cooldowns["official"] = time.time() + 3600
        gw.breaker.open_for("api", 1, now=time.time() - 5)
        started = asyncio.Event()

        async def upstream(request):
            started.set()
            if stage == "before_headers":
                await asyncio.Event().wait()
            return httpx.Response(200, content=b'data: {"type":"message_start","message":{}}\n\ndata: {"type":"message_stop"}\n\n')

        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        try:
            task = asyncio.create_task(gw.handle("anthropic", body(True)))
            await asyncio.wait_for(started.wait(), 2)
            assert gw.breaker.probe_held("api")
            if stage == "before_headers":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                if stage == "mid_stream":
                    await anext(result.stream)
                if stage == "expired":
                    later = time.time() + gw.breaker.probe_ttl_s + 1
                    monkeypatch.setattr(time, "time", lambda: later)
                    assert gw.breaker.allow("api")
                await result.stream.aclose()
            assert gw.breaker.probe_held("api") == (stage == "expired")
            assert gw.breaker.state("api") == "half_open"
            assert not gw.native_messages.sessions and not gw._active_calls
            assert not gw.ledger.stats()["open_reservations"]
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("case", ["missing", "duplicate", "empty", "readonly"])
@pytest.mark.parametrize("stream", [False, True])
def test_invalid_tool_turn_never_parks_or_leaks_a_session(tmp_path, monkeypatch, case, stream):
    import json

    from test_claude_bridge import client_for

    async def check():
        app = make_app(tmp_path, monkeypatch)
        gw = app.state.gateway
        gw.native_messages.cooldowns["official"] = time.time() + 3600
        call = {"type": "tool_use", "name": "Read", "input": {}, "id": "one"}
        if case == "missing":
            call.pop("id")
        calls = [] if case == "empty" else [call, call] if case == "duplicate" else [call]

        def upstream(request):
            if not stream:
                return httpx.Response(200, json={"type": "message", "role": "assistant", "content": calls,
                                                 "stop_reason": "tool_use", "model": "backup"})
            frames = [{"type": "message_start", "message": {}},
                      *({"type": "content_block_start", "content_block": block} for block in calls),
                      {"type": "message_delta", "delta": {"stop_reason": "tool_use"}}, {"type": "message_stop"}]
            return httpx.Response(200, content="".join("data: " + json.dumps(event) + "\n\n" for event in frames))

        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        try:
            async with client_for(app) as client:
                request = body(stream)
                if case == "readonly":
                    request.update(tools=[], tool_choice={"type": "none"})
                response = await client.post("/v1/messages", json=request)
                if stream:
                    assert "event: error" in response.text and "message_stop" not in response.text
                else:
                    assert response.status_code == 502 and response.json()["error"]["type"] == "invalid_http_tool_turn"
                assert not gw.native_messages.sessions and not gw._active_calls
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("terminal", [b'', b'data: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'])
def test_truncated_http_tool_stream_cannot_leave_pending_calls(tmp_path, monkeypatch, terminal, caplog):
    async def check():
        gw = make_app(tmp_path, monkeypatch).state.gateway
        gw.native_messages.cooldowns["official"] = time.time() + 3600
        frames = (b'data: {"type":"message_start","message":{}}\n\n'
                  b'data: {"type":"content_block_start","content_block":{"type":"tool_use","name":"Read","id":"call","input":{}}}\n\n'
                  b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}\n\n')
        class SplitStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield frames
                if terminal:
                    yield terminal

        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=SplitStream())))
        try:
            result = await gw.handle("anthropic", body(True))
            output = b"".join([chunk async for chunk in result.stream])
            assert b'"error"' in output and b'message_stop' not in output
            expected = 'upstream_error' if terminal else 'missing_terminal'
            assert f'stage={expected}' in caplog.text
            assert not gw.native_messages.sessions
            assert gw.ledger.stats()['open_reservations'] == 0
        finally:
            await gw.aclose()
    asyncio.run(check())
