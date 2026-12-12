"""同一粘滞身份的独立执行、工具续接及流式交接回归；不调用厂商。"""
import asyncio
import copy
import json

import pytest
from orchestra.engine import GatewayError
from test_native_messages import replace_native_worker, request

pytest_plugins = ["test_native_messages"]


def install_worker(app):
    replace_native_worker(app, '''#!/usr/bin/env python3
import json,os,sys
def emit(value):print(json.dumps(value),flush=True)
initial=json.loads(sys.stdin.readline())
call_id="toolu_"+str(os.getpid())
emit({"type":"ready","account":"test-account","auth_method":"oauth-personal"})
emit({"type":"tool","id":call_id,"name":"Read","input":{}})
result=json.loads(sys.stdin.readline())
assert result["id"]==call_id
emit({"type":"text","text":result["content"][0]["text"]})
emit({"type":"done","status":"success","protocol":"acp","auth_method":"oauth-personal","stop_reason":"end_turn","process_cleanup":"exited","native_exit_code":0})
''')


def continuation(body, payload, text):
    body = copy.deepcopy(body)
    body["stream"] = False
    call = next(block for block in payload["content"] if block["type"] == "tool_use")
    body["messages"] += [
        {"role": "assistant", "content": payload["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": text}]},
    ]
    return body


async def payload(result):
    if result.stream is None:
        return result.body
    content = []
    async for chunk in result.stream:
        for line in chunk.decode().splitlines() if isinstance(chunk, bytes) else chunk.splitlines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                if event.get("type") == "content_block_start":
                    content.append(event["content_block"])
    return {"content": content}


@pytest.mark.parametrize("identity", ["metadata", "header", "prefix"])
@pytest.mark.parametrize("stream", [False, True])
def test_three_independent_requests_share_identity_without_sharing_execution(native_app, identity, stream):
    install_worker(native_app)

    async def check():
        gw = native_app.state.gateway
        headers = {"x-session-id": "shared-session"} if identity == "header" else {}
        bodies = [request(stream) for _ in range(3)]
        if identity == "metadata":
            for body in bodies:
                body["metadata"] = {"user_id": "shared-user"}
        try:
            first = await asyncio.gather(*(gw.handle("anthropic", body, headers) for body in bodies))
            sessions = list(gw.native_messages.sessions.values())
            assert len(sessions) == 3
            assert len({s.process.pid for s in sessions}) == 3
            assert all(s.process.returncode is None for s in sessions)
            replies = await asyncio.gather(*(payload(result) for result in first))
            assert len({next(b["id"] for b in p["content"] if b["type"] == "tool_use") for p in replies}) == 3
            # 乱序续接，结果只能送回产生对应调用的进程。
            for index in (2, 0, 1):
                result = await gw.handle("anthropic", continuation(bodies[index], replies[index], f"result-{index}"), headers)
                assert result.body["stop_reason"] == "end_turn"
                assert result.body["content"] == [{"type": "text", "text": f"result-{index}"}]
            assert not gw.native_messages.sessions
            assert all(s.process.returncode == 0 for s in sessions)
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("stream", [False, True])
def test_http_successor_keeps_independent_tool_branches(native_app, monkeypatch, stream):
    from orchestra.engine import EngineResult

    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "task_admission", lambda *args: (True, "test"))
    original = gw.handle
    starts = []

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        assert body["model"] == "agentos-target-cpa-luna"
        content = body["messages"][-1]["content"]
        if isinstance(content, list) and content[0].get("type") == "tool_result":
            reply = {"content": [{"type": "text", "text": content[0]["content"]}], "stop_reason": "end_turn"}
        else:
            call_id = f"http_tool_{len(starts)}"
            starts.append(call_id)
            reply = {"content": [{"type": "tool_use", "id": call_id, "name": "Read", "input": {}}], "stop_reason": "tool_use"}
        if body.get("stream"):
            async def frames():
                events = [{"type": "content_block_start", "index": 0, "content_block": reply["content"][0]},
                          {"type": "message_delta", "delta": {"stop_reason": reply["stop_reason"]}},
                          {"type": "message_stop"}]
                for event in events:
                    yield ("data: " + json.dumps(event) + "\n\n").encode()
            return EngineResult(status=200, stream=frames(), provider_id="synthetic-http", model="test", decision_reason="test")
        return EngineResult(status=200, body=reply, provider_id="synthetic-http", model="test", decision_reason="test")

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        try:
            headers = {"x-session-id": "shared-http-client"}
            first = await asyncio.gather(*(gw.handle("anthropic", request(stream), headers) for _ in range(3)))
            replies = await asyncio.gather(*(payload(result) for result in first))
            assert len(gw.native_messages.sessions) == 3
            for index in (2, 0, 1):
                result = await gw.handle("anthropic", continuation(request(), replies[index], f"http-{index}"), headers)
                assert result.body["content"] == [{"type": "text", "text": f"http-{index}"}]
            assert len(starts) == 3
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_new_request_does_not_consume_parked_tool_session(native_app):
    install_worker(native_app)

    async def check():
        gw = native_app.state.gateway
        try:
            first = await gw.handle("anthropic", request())
            original = next(iter(gw.native_messages.sessions.values()))
            second = await gw.handle("anthropic", request())
            assert len(gw.native_messages.sessions) == 2
            assert original.pending
            foreign = continuation(request(), second.body, "wrong-session")
            foreign["metadata"] = {"user_id": "foreign-user"}
            with pytest.raises(GatewayError) as error:
                await gw.handle("anthropic", foreign)
            assert error.value.code == "invalid_tool_result"
            assert len(gw.native_messages.sessions) == 2
            for reply in (second, first):
                last = await gw.handle("anthropic", continuation(request(), reply.body, "correct"))
                assert last.body["stop_reason"] == "end_turn"
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_tool_stop_hands_off_before_stream_is_exhausted(native_app):
    install_worker(native_app)

    async def check():
        gw = native_app.state.gateway
        try:
            first = await gw.handle("anthropic", request(True))
            session = next(iter(gw.native_messages.sessions.values()))
            content = []
            async for chunk in first.stream:
                text = chunk.decode() if isinstance(chunk, bytes) else chunk
                for line in text.splitlines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])
                    if event.get("type") == "content_block_start":
                        content.append(event["content_block"])
                    if event.get("type") == "message_delta" and event.get("delta", {}).get("stop_reason") == "tool_use":
                        assert not session.lock.locked()
                        body = continuation(request(), {"content": content}, "immediate")
                        body["stream"] = True
                        result = await gw.handle("anthropic", body)
                        assert session.lock.locked()
                        # 旧流尚未耗尽，关闭不能释放/删除下一轮的会话所有权。
                        await first.stream.aclose()
                        assert session.lock.locked()
                        assert next(iter(gw.native_messages.sessions.values())) is session
                        await payload(result)
                        assert not gw.native_messages.sessions
                        return
            pytest.fail("没有收到工具终态")
        finally:
            await gw.aclose()
    asyncio.run(check())
