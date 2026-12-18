"""真实客户端的缓存/目录变化及 HTTP 工具轮恢复；全部使用合成后端。"""
import asyncio
import copy
import json

import httpx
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
            return EngineResult(status=200, body={"content": [{"type": "text", "text": "已续接"}], "stop_reason": "end_turn"})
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
            body["system"] = [{"type": "text", "text": "规则"}]
            first = await gw.handle("anthropic", body)
            session = next(iter(gw.native_messages.sessions.values()))
            if stream:
                async for _ in first.stream:
                    pass
            follow = continuation(body, {"content": [{"type": "tool_use", "id": "http-prefix-call", "name": "Read", "input": {}}]}, "已执行一次")
            if mutation == "system-cache":
                follow["system"][0]["cache_control"] = {"type": "ephemeral"}
            elif mutation == "system-update":
                follow["system"][0]["text"] += "，新的运行说明"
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
                                           ("permission_denied", False), ("account_unavailable", False),
                                           ("account_unavailable", True), ("account_unavailable", None)])
def test_http_continuation_only_parks_on_confirmed_unsent_route_failure(native_app, monkeypatch, code, attempted):
    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
    original = gw.handle

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        if len(body["messages"]) > 1:
            status = {"permission_denied": 403, "account_unavailable": 429}.get(code, 503)
            raise GatewayError(status, code, "拒绝", upstream_attempted=attempted)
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
            if code == "account_unavailable" and attempted is False:
                session, = gw.native_messages.sessions.values()
                assert session.pending == {"pending"} and not session.lock.locked()
            else:
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("has_error_frame", [False, True])
@pytest.mark.parametrize('failure', [RuntimeError, TimeoutError, httpx.RemoteProtocolError])
def test_http_successor_stream_failure_emits_one_error_and_cleans_up(native_app, monkeypatch, has_error_frame, failure, caplog):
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
                if has_error_frame:
                    yield b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'
                raise failure("upstream failed with sensitive internal detail")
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
            assert "sensitive internal detail" not in text + caplog.text
            assert f"exception={failure.__name__}" in caplog.text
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
            follow = continuation(request(), first.body, "执行结果")
            follow["tools"].append({"name": "Extra", "input_schema": {"type": "object"}})
            with pytest.raises(GatewayError) as error:
                await gw.handle("anthropic", follow)
            assert error.value.code == "tool_catalog_changed"
            assert len(gw.native_messages.sessions) == 1
            last = await gw.handle("anthropic", continuation(request(), first.body, "原会话仍可续接"))
            assert last.body["stop_reason"] == "end_turn"
        finally:
            await gw.aclose()
    asyncio.run(check())
