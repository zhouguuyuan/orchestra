"""Independent executions/tool continuation/stream handoff sharing one affinity identity; no vendor calls."""
import asyncio
import copy
import json
from dataclasses import replace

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
            # Resume out of order; send results only to the process that created the corresponding call.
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
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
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
                        # Closing an unconsumed old stream must not release/delete the next turn’s session ownership.
                        await first.stream.aclose()
                        assert session.lock.locked()
                        assert next(iter(gw.native_messages.sessions.values())) is session
                        await payload(result)
                        assert not gw.native_messages.sessions
                        return
            pytest.fail("No terminal tool state received")
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_cancelled_request_completes_session_cleanup(native_app):
    replace_native_worker(native_app, '''#!/usr/bin/env python3
import json,sys,time
def emit(value):print(json.dumps(value),flush=True)
json.loads(sys.stdin.readline())
emit({"type":"ready","account":"test-account","auth_method":"oauth-personal"})
time.sleep(30)
''')

    async def check():
        gw = native_app.state.gateway
        try:
            task = asyncio.create_task(gw.handle("anthropic", request()))
            for _ in range(100):
                if gw.native_messages.sessions and next(iter(gw.native_messages.sessions.values())).ready:
                    break
                await asyncio.sleep(0.01)
            session = next(iter(gw.native_messages.sessions.values()))
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not gw.native_messages.sessions
            assert session.process.returncode is not None
            assert session.read_task is None
            assert session.stderr_task is None
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_idle_timer_firing_during_continuation_does_not_kill_active_session(native_app):
    install_worker(native_app)

    async def check():
        gw = native_app.state.gateway
        try:
            first = await gw.handle("anthropic", request())
            session = next(iter(gw.native_messages.sessions.values()))
            timer = session.timer
            assert timer is not None
            await session.lock.acquire()
            try:
                # Fire the timer in the same event-loop turn after continuation acquired its lock.
                timer._callback(*timer._args)
                await asyncio.sleep(0)
                assert gw.native_messages.sessions
                assert session.process.returncode is None
            finally:
                session.lock.release()
            last = await gw.handle("anthropic", continuation(request(), first.body, "after-timer-race"))
            assert last.body["stop_reason"] == "end_turn"
            assert last.body["content"] == [{"type": "text", "text": "after-timer-race"}]
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_startup_alive_timeout_returns_503_without_waiting_on_live_process(native_app):
    import time

    replace_native_worker(native_app, '''#!/usr/bin/env python3
import json,sys,time
def emit(value):print(json.dumps(value),flush=True)
json.loads(sys.stdin.readline())
emit({"type":"alive"})
time.sleep(30)
''')

    async def check():
        gw = native_app.state.gateway
        gw.cfg.external_sub = replace(gw.cfg.external_sub, timeout=0.05)
        try:
            started = time.monotonic()
            with pytest.raises(GatewayError) as error:
                await gw.handle("anthropic", request())
            elapsed = time.monotonic() - started
            assert error.value.status == 503
            assert error.value.code == "timeout"
            assert elapsed < 1.5
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_idle_expiry_claims_session_before_scheduling_cleanup(native_app):
    install_worker(native_app)

    async def check():
        gw = native_app.state.gateway
        try:
            first = await gw.handle("anthropic", request())
            session = next(iter(gw.native_messages.sessions.values()))
            timer = session.timer
            # An expired continuation must be rejected after the callback but before cleanup is scheduled.
            timer._callback(*timer._args)
            assert not gw.native_messages.sessions
            with pytest.raises(GatewayError) as error:
                await gw.handle("anthropic", continuation(request(), first.body, "expired"))
            assert error.value.code == "invalid_tool_result"
            await gw.native_messages.aclose()
            assert session.process.returncode is not None
            assert not gw.native_messages._bg_tasks
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_cancelled_cleanup_task_does_not_spin_forever(monkeypatch):
    from orchestra.native_messages import NativeSession

    async def check():
        session = NativeSession(None, None)
        session._close_task = asyncio.create_task(asyncio.sleep(0))
        session._close_task.cancel()
        await asyncio.gather(session._close_task, return_exceptions=True)
        original = asyncio.shield
        calls = 0

        def shield(task):
            nonlocal calls
            calls += 1
            assert calls == 1, "Canceled underlying cleanup must not be shielded indefinitely"
            return original(task)

        monkeypatch.setattr(asyncio, "shield", shield)
        with pytest.raises(asyncio.CancelledError):
            await session.close()
        assert calls == 1
    asyncio.run(check())


def test_http_successor_flushes_trailing_sse_frame_without_double_newline(native_app, monkeypatch):
    from orchestra.engine import EngineResult

    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
    original = gw.handle

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        content = body["messages"][-1]["content"]
        if isinstance(content, list) and content[0].get("type") == "tool_result":
            return EngineResult(
                status=200,
                body={"content": [{"type": "text", "text": content[0]["content"]}], "stop_reason": "end_turn"},
                provider_id="cpa", model=body["model"],
            )

        async def upstream():
            yield b'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"http_flush_1","name":"Read","input":{}}}\n\n'
            yield b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}\n\n'
            yield b'data: {"type":"message_stop"}'

        return EngineResult(status=200, stream=upstream(), provider_id="cpa", model=body["model"])

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        try:
            first = await gw.handle("anthropic", request(True))
            async for _ in first.stream:
                pass
            assert len(gw.native_messages.sessions) == 1
            last = await gw.handle(
                "anthropic",
                continuation(request(), {"content": [{"type": "tool_use", "id": "http_flush_1", "name": "Read", "input": {}}]}, "flushed"),
            )
            assert last.body["stop_reason"] == "end_turn"
            assert last.body["content"] == [{"type": "text", "text": "flushed"}]
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()

    asyncio.run(check())


def test_http_successor_unconsumed_stream_aclose_closes_upstream(native_app, monkeypatch):
    from orchestra.engine import EngineResult

    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
    original = gw.handle
    upstream_closed = False

    class UpstreamStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            nonlocal upstream_closed
            upstream_closed = True

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        return EngineResult(status=200, stream=UpstreamStream(), provider_id="cpa", model=body["model"])

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        try:
            first = await gw.handle("anthropic", request(True))
            await first.stream.aclose()
            assert upstream_closed
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()

    asyncio.run(check())


def test_native_session_event_bounds_deadline_and_hung_stderr(native_app):
    import time

    from orchestra.native_messages import NativeSession

    async def check():
        gw = native_app.state.gateway
        target = gw.cfg.execution_targets[gw.cfg.model_pools["agentos-subordinate"][0]]
        session = NativeSession(replace(gw.cfg.external_sub, timeout=30.0), target)

        class DummyStdout:
            async def readline(self):
                await asyncio.sleep(5)
                return b""

        class DummyProcess:
            def __init__(self):
                self.stdout = DummyStdout()
                self.returncode = 1

            async def wait(self):
                return 1

        session.process = DummyProcess()
        started = time.monotonic()
        ev = await session.event(deadline=started + 0.05)
        assert ev == {"type": "alive"}
        assert time.monotonic() - started < 0.5
        if session.read_task:
            session.read_task.cancel()
            await asyncio.gather(session.read_task, return_exceptions=True)
            session.read_task = None

        class EofStdout:
            async def readline(self):
                return b""

        session.process.stdout = EofStdout()
        session.stderr_task = asyncio.create_task(asyncio.sleep(30))
        started_eof = time.monotonic()
        ev = await session.event()
        assert ev["type"] == "error"
        assert ev["error"]["code"] == "native_process_exited"
        assert time.monotonic() - started_eof < 2.0
        assert session.stderr_task is None

        class LiveProcess(DummyProcess):
            def __init__(self):
                self.stdout = EofStdout()
                self.returncode = None

            async def wait(self):
                await asyncio.sleep(30)

        session.process = LiveProcess()
        eof_started = time.monotonic()
        ev = await asyncio.wait_for(session.event(deadline=eof_started + .05), .4)
        assert ev["error"]["code"] == "native_output_closed"
        assert session.process.returncode is None

    asyncio.run(check())
