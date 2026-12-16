"""Actual-client cache/catalog changes and HTTP tool-turn recovery; synthetic backends only."""
import asyncio
import copy
import json

import pytest

from orchestra.engine import EngineResult, GatewayError
from test_native_concurrency import continuation
from test_native_messages import request

pytest_plugins = ["test_native_messages"]


@pytest.mark.parametrize("mutation", ["system-cache", "system-update", "tools-add", "tools-schema"])
@pytest.mark.parametrize("stream", [False, True])
def test_http_tool_continuation_survives_mutable_request_prefix(native_app, monkeypatch, mutation, stream):
    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
    original = gw.handle
    calls = []

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        calls.append(copy.deepcopy(body))
        if len(calls) > 1:
            return EngineResult(status=200, body={"content": [{"type": "text", "text": "Resumed"}], "stop_reason": "end_turn"})
        reply = {"content": [{"type": "tool_use", "id": "http-prefix-call", "name": "Read", "input": {}}], "stop_reason": "tool_use"}
        if not stream:
            return EngineResult(status=200, body=reply)

        async def frames():
            for event in [
                {"type": "content_block_start", "index": 0, "content_block": reply["content"][0]},
                {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                {"type": "message_stop"},
            ]:
                yield ("data: " + json.dumps(event) + "\n\n").encode()
        return EngineResult(status=200, stream=frames())

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        try:
            body = request(stream)
            body["system"] = [{"type": "text", "text": "Rules"}]
            first = await gw.handle("anthropic", body)
            session = next(iter(gw.native_messages.sessions.values()))
            if stream:
                async for _ in first.stream:
                    pass
            follow = continuation(body, {"content": [{"type": "tool_use", "id": "http-prefix-call", "name": "Read", "input": {}}]}, "Executed once")
            if mutation == "system-cache":
                follow["system"][0]["cache_control"] = {"type": "ephemeral"}
            elif mutation == "system-update":
                follow["system"][0]["text"] += ", updated runtime instructions"
            elif mutation == "tools-add":
                follow["tools"].append({"name": "Extra", "input_schema": {"type": "object"}})
            else:
                follow["tools"][0]["input_schema"]["required"] = ["file_path"]
            last = await gw.handle("anthropic", follow)
            assert last.body["stop_reason"] == "end_turn"
            assert len(calls) == 2
            assert calls[1]["messages"] == follow["messages"]
            assert not gw.native_messages.sessions
            assert session.process is None
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("code,attempted", [("no_provider_available", True), ("no_provider_available", None),
                                           ("permission_denied", False)])
def test_failed_http_continuation_does_not_park_on_uncertain_send_or_denial(native_app, monkeypatch, code, attempted):
    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
    original = gw.handle

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        if len(body["messages"]) > 1:
            raise GatewayError(403 if code == "permission_denied" else 503, code, "拒绝", upstream_attempted=attempted)
        return EngineResult(status=200, body={"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "pending", "name": "Read", "input": {}}]})

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        try:
            first = await gw.handle("anthropic", request())
            follow = continuation(request(), first.body, "已经执行")
            with pytest.raises(GatewayError) as error:
                await gw.handle("anthropic", follow)
            assert error.value.code == code
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("after_tool_stop", [False, True])
@pytest.mark.parametrize("has_error_frame", [False, True])
def test_http_successor_stream_failure_emits_one_error_and_cleans_up(native_app, monkeypatch, has_error_frame, after_tool_stop):
    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
    original = gw.handle
    calls = []
    closed = []

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        calls.append(body)

        async def frames():
            try:
                yield b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"partial"}}\n\n'
                if after_tool_stop:
                    yield b'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"late_failure_call","name":"Read","input":{}}}\n\n'
                    yield b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}\n\n'
                if has_error_frame:
                    yield b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'
                raise RuntimeError("upstream failed with sensitive internal detail")
            finally:
                closed.append(True)
        return EngineResult(status=200, stream=frames())

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        try:
            result = await gw.handle("anthropic", request(True))
            frames = [chunk async for chunk in result.stream]
            text = b"".join(frames).decode()
            assert "partial" in text
            assert text.count("event: error") == 1
            assert "message_stop" not in text
            assert "sensitive internal detail" not in text
            assert len(calls) == 1 and closed == [True]
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_native_catalog_change_is_actionable_without_explicit_session_header(native_app):
    async def check():
        gw = native_app.state.gateway
        try:
            first = await gw.handle("anthropic", request())
            follow = continuation(request(), first.body, "Execution result")
            follow["tools"].append({"name": "Extra", "input_schema": {"type": "object"}})
            with pytest.raises(GatewayError) as error:
                await gw.handle("anthropic", follow)
            assert error.value.code == "tool_catalog_changed"
            assert len(gw.native_messages.sessions) == 1
            last = await gw.handle("anthropic", continuation(request(), first.body, "Original session can still resume"))
            assert last.body["stop_reason"] == "end_turn"
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("next_parked", [False, True])
def test_late_http_failure_cannot_remove_the_next_tool_round(native_app, monkeypatch, next_parked):
    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
    original = gw.handle
    old_failure = asyncio.Event()
    calls = []
    first_call = {"type": "tool_use", "id": "first_http_call", "name": "Read", "input": {}}
    second_call = {**first_call, "id": "second_http_call"}

    def frame(event):
        return b"data: " + json.dumps(event).encode() + b"\n\n"

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        calls.append(body)
        number = len(calls)
        if number == 3:
            return EngineResult(status=200, body={"content": [{"type": "text", "text": "finished"}], "stop_reason": "end_turn"})

        async def frames():
            yield frame({"type": "content_block_start", "index": 0, "content_block": first_call if number == 1 else second_call})
            yield frame({"type": "message_delta", "delta": {"stop_reason": "tool_use"}})
            if number == 1:
                yield frame({"type": "message_stop"})
                await old_failure.wait()
                raise RuntimeError("old upstream failed after handoff")
            yield frame({"type": "message_stop"})
        return EngineResult(status=200, stream=frames())

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        streams = []
        headers = {"x-session-id": "owned-http-round"}
        try:
            first = await gw.handle("anthropic", request(True), headers)
            streams.append(first.stream)
            await first.stream.__anext__()
            await first.stream.__anext__()
            assert b"message_stop" in await first.stream.__anext__()
            session = next(iter(gw.native_messages.sessions.values()))
            assert session.pending == {first_call["id"]} and not session.lock.locked()
            follow = continuation(request(True), {"content": [first_call]}, "first result")
            second = await gw.handle("anthropic", follow, headers)
            streams.append(second.stream)
            assert session.lock.locked()
            if next_parked:
                _ = [chunk async for chunk in second.stream]
                assert session.pending == {second_call["id"]} and not session.lock.locked()
            old_failure.set()
            old_tail = b"".join([chunk async for chunk in first.stream])
            assert old_tail.count(b"event: error") == 1
            assert list(gw.native_messages.sessions.values()) == [session]
            assert session.lock.locked() is (not next_parked)
            if not next_parked:
                _ = [chunk async for chunk in second.stream]
            assert session.pending == {second_call["id"]}
            final = continuation(follow, {"content": [second_call]}, "second result")
            final["stream"] = False
            answer = await gw.handle("anthropic", final, headers)
            assert answer.body["stop_reason"] == "end_turn"
            assert len(calls) == 3 and not gw.native_messages.sessions
        finally:
            old_failure.set()
            for stream in streams:
                await stream.aclose()
            await gw.aclose()
    asyncio.run(check())
