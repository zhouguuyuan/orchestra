"""自动压缩读取已完成工具的历史快照，不得续接或重放主任务。"""
import asyncio
import copy
import json

import pytest

from orchestra.engine import EngineResult, GatewayError
from test_native_concurrency import continuation
from test_native_messages import request

pytest_plugins = ["test_native_messages"]

SUMMARY = (
    "Your task is to create a detailed summary of the conversation so far, "
    "paying close attention to the user's explicit requests and your previous actions.\n"
    "Respond with a <summary> block."
)
HOOK_PREFIX = "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\n"


def compact_request(follow, prefix=""):
    compact = copy.deepcopy(follow)
    compact["messages"][-1]["content"].append({"type": "text", "text": prefix + SUMMARY})
    return compact


@pytest.mark.parametrize("state", ["parked", "in_flight", "completed"])
@pytest.mark.parametrize("prefix", ["", HOOK_PREFIX])
@pytest.mark.parametrize("stream", [False, True])
def test_compaction_never_consumes_main_tool_continuation(native_app, monkeypatch, state, prefix, stream):
    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "synthetic"))
    original = gw.handle
    main_started, release_main = asyncio.Event(), asyncio.Event()
    calls = []

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        calls.append(copy.deepcopy(body))
        if any(block.get("type") == "text" and SUMMARY in block.get("text", "")
               for block in body["messages"][-1].get("content", [])
               if isinstance(block, dict)):
            assert body["tools"] == [] and body["tool_choice"] == {"type": "none"}
            return EngineResult(status=200, body={"content": [{"type": "text", "text": "summary"}], "stop_reason": "end_turn"})
        if len(body["messages"]) > 1:
            main_started.set()
            if state == "in_flight":
                await release_main.wait()
            return EngineResult(status=200, body={"content": [{"type": "text", "text": "main answer"}], "stop_reason": "end_turn"})
        return EngineResult(status=200, body={"content": [{"type": "tool_use", "id": "main_call", "name": "Read", "input": {}}], "stop_reason": "tool_use"})

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        main_task = None
        try:
            headers = {"x-session-id": "compaction-frontend"}
            first = await gw.handle("anthropic", request(), headers)
            main = next(iter(gw.native_messages.sessions.values()))
            follow = continuation(request(), first.body, "completed once")
            if state == "in_flight":
                main_task = asyncio.create_task(gw.handle("anthropic", follow, headers))
                await asyncio.wait_for(main_started.wait(), 2)
            elif state == "completed":
                await gw.handle("anthropic", follow, headers)
            compact = compact_request(follow, prefix)
            compact["stream"] = stream
            before = copy.deepcopy(compact)
            answer = await gw.handle("anthropic", compact, headers)
            assert answer.body["content"][0]["text"] == "summary"
            assert compact == before
            assert calls[-1]["messages"] == compact["messages"]
            if state != "completed":
                assert list(gw.native_messages.sessions.values()) == [main]
                if state == "parked":
                    assert main.pending == {"main_call"}
                    await gw.handle("anthropic", follow, headers)
                else:
                    assert main.lock.locked()
                    release_main.set()
                    await main_task
            assert not gw.native_messages.sessions
            assert len(calls) == 3
        finally:
            release_main.set()
            if main_task is not None:
                await asyncio.gather(main_task, return_exceptions=True)
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("stream", [False, True])
def test_native_compaction_snapshot_leaves_pending_process_intact(tmp_path, monkeypatch, stream):
    from test_claude_bridge import body, make_app

    async def check():
        gw = make_app(tmp_path, monkeypatch, native_only=True).state.gateway
        try:
            initial = body()
            first = await gw.handle("anthropic", initial)
            main = next(iter(gw.native_messages.sessions.values()))
            follow = continuation(initial, first.body, "completed once")
            compact = compact_request(follow, HOOK_PREFIX)
            compact["stream"] = stream
            monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
            answer = await gw.handle("anthropic", compact)
            if stream:
                assert b"message_stop" in b"".join([chunk async for chunk in answer.stream])
            else:
                assert answer.body["stop_reason"] == "end_turn"
            captured = json.loads((tmp_path / "request.json").read_text())
            assert captured["tool_choice"] == {"type": "none"}
            assert captured["messages"] == compact["messages"]
            assert list(gw.native_messages.sessions.values()) == [main]
            assert main.pending and main.process.returncode is None
            await gw.handle("anthropic", follow)
            assert main.process.returncode == 0 and not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("prefix", ["", HOOK_PREFIX])
@pytest.mark.parametrize("summary", [SUMMARY, "Your task is to create a detailed summary of this conversation. Continue from it."])
def test_compaction_without_tool_results_is_also_readonly(prefix, summary):
    from orchestra.native_messages import _readonly_snapshot

    initial = request()
    initial["messages"].append({"role": "user", "content": prefix + summary})
    initial["messages"].append({"role": "system", "content": "synthetic hook context"})
    assert _readonly_snapshot(initial, set(), initial["tools"], {"type": "auto"})


@pytest.mark.parametrize("location", ["tool_output", "old_history", "unpaired"])
def test_compaction_marker_cannot_import_unpaired_or_nested_tool_history(tmp_path, monkeypatch, location):
    from test_claude_bridge import body, make_app

    async def check():
        gw = make_app(tmp_path, monkeypatch, native_only=True).state.gateway
        try:
            follow = continuation(body(), {"content": [{"type": "tool_use", "id": "toolu_cw_lost", "name": "Read", "input": {}}]}, "result")
            if location == "tool_output":
                follow["messages"][-1]["content"][0]["content"] = SUMMARY
            elif location == "old_history":
                follow["messages"][0]["content"] = SUMMARY
            else:
                follow = compact_request(follow)
                follow["messages"][-2]["content"][0]["id"] = "different_call"
            with pytest.raises(GatewayError) as error:
                await gw.handle("anthropic", follow)
            assert error.value.code == "invalid_tool_result"
            assert not gw.native_messages.sessions
            assert not (tmp_path / "request.json").exists()
        finally:
            await gw.aclose()
    asyncio.run(check())
