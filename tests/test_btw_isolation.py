"""只读侧问使用历史快照，不能消费或删除主会话的待处理调用。"""
import asyncio
import copy

import pytest

from orchestra.engine import EngineResult
from test_native_concurrency import continuation
from test_native_messages import request

pytest_plugins = ["test_native_messages"]


@pytest.mark.parametrize("merged_question", [False, True])
@pytest.mark.parametrize("keep_catalog", [False, True])
@pytest.mark.parametrize("main_in_flight", [False, True])
def test_http_side_question_never_consumes_main_tool_continuation(native_app, monkeypatch, keep_catalog, main_in_flight, merged_question):
    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "task_admission", lambda *args: (True, "synthetic"))
    original = gw.handle
    main_started = asyncio.Event()
    release_main = asyncio.Event()
    calls = []

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        calls.append(copy.deepcopy(body))
        content = body["messages"][-1]["content"]
        if content == "side question" or (isinstance(content, list) and {"type": "text", "text": "side question"} in content):
            return EngineResult(status=200, body={"content": [{"type": "text", "text": "side answer"}], "stop_reason": "end_turn"})
        if len(body["messages"]) > 1:
            main_started.set()
            if main_in_flight:
                await release_main.wait()
            return EngineResult(status=200, body={"content": [{"type": "text", "text": "main answer"}], "stop_reason": "end_turn"})
        return EngineResult(status=200, body={"content": [{"type": "tool_use", "id": "main_call", "name": "Read", "input": {}}], "stop_reason": "tool_use"})

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        main_task = None
        try:
            first = await gw.handle("anthropic", request(), {"x-session-id": "same-frontend"})
            main = next(iter(gw.native_messages.sessions.values()))
            follow = continuation(request(), first.body, "completed once")
            side = copy.deepcopy(follow)
            side["tool_choice"] = {"type": "none"}
            if not keep_catalog:
                side["tools"] = []
            if merged_question:
                side["messages"][-1]["content"].append({"type": "text", "text": "side question"})
            else:
                side["messages"].append({"role": "user", "content": "side question"})
            if main_in_flight:
                main_task = asyncio.create_task(gw.handle("anthropic", follow, {"x-session-id": "same-frontend"}))
                await asyncio.wait_for(main_started.wait(), 2)
            answer = await gw.handle("anthropic", side, {"x-session-id": "same-frontend"})
            assert answer.body["content"][0]["text"] == "side answer"
            assert list(gw.native_messages.sessions.values()) == [main]
            if not main_in_flight:
                assert main.pending == {"main_call"}
                result = await gw.handle("anthropic", follow, {"x-session-id": "same-frontend"})
            else:
                assert main.lock.locked()
                release_main.set()
                result = await main_task
            assert result.body["content"][0]["text"] == "main answer"
            assert len(calls) == 3
            assert not gw.native_messages.sessions
        finally:
            release_main.set()
            if main_task is not None:
                await asyncio.gather(main_task, return_exceptions=True)
            await gw.aclose()
    asyncio.run(check())


def test_readonly_mode_without_new_question_cannot_restart_lost_bridge_call(tmp_path, monkeypatch):
    from test_claude_bridge import body, make_app
    from orchestra.engine import GatewayError

    async def check():
        app = make_app(tmp_path, monkeypatch, native_only=True)
        gw = app.state.gateway
        try:
            lost = body()
            lost["tools"] = []
            lost["tool_choice"] = {"type": "none"}
            lost["messages"] += [
                {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_cw_lost", "name": "Read", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_cw_lost", "content": [{"type": "text", "text": "side question"}]}]},
            ]
            with pytest.raises(GatewayError) as error:
                await gw.handle("anthropic", lost)
            assert error.value.code == "invalid_tool_result"
            assert not gw.native_messages.sessions
            assert not (tmp_path / "request.json").exists()
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("merged_question", [False, True])
@pytest.mark.parametrize("keep_catalog", [False, True])
def test_official_side_question_can_read_bridge_history_without_waking_main(tmp_path, monkeypatch, keep_catalog, merged_question):
    from test_claude_bridge import body, make_app

    async def check():
        app = make_app(tmp_path, monkeypatch, native_only=True)
        gw = app.state.gateway
        try:
            initial = body()
            first = await gw.handle("anthropic", initial, {"x-session-id": "same-official-frontend"})
            main = next(iter(gw.native_messages.sessions.values()))
            original_process = main.process
            follow = continuation(initial, first.body, "main tool result")
            side = copy.deepcopy(follow)
            side["tool_choice"] = {"type": "none"}
            if not keep_catalog:
                side["tools"] = []
            if merged_question:
                side["messages"][-1]["content"].append({"type": "text", "text": "side question"})
            else:
                side["messages"].append({"role": "user", "content": "side question"})
            monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
            answer = await gw.handle("anthropic", side, {"x-session-id": "same-official-frontend"})
            assert answer.body["stop_reason"] == "end_turn"
            assert list(gw.native_messages.sessions.values()) == [main]
            assert main.process is original_process and original_process.returncode is None
            assert main.pending == {block["id"] for block in first.body["content"] if block["type"] == "tool_use"}
            final = await gw.handle("anthropic", follow, {"x-session-id": "same-official-frontend"})
            assert final.body["stop_reason"] == "end_turn"
            assert "main tool result" in str(final.body)
            assert original_process.returncode == 0
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())
