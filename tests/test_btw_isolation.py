"""Read-only side questions use historical snapshots, never consume/delete the main session’s pending calls."""
import asyncio
import copy
import json

import pytest
from test_native_concurrency import continuation
from test_native_messages import request

from orchestra.engine import EngineResult

pytest_plugins = ["test_native_messages"]

# 官方 CLI 2.1.346 的 side_question 保留工具目录，靠此顶层提醒声明只读。
SIDE_QUESTION_REMINDER = (
    "<system-reminder>This is a side question from the user. "
    "You must answer this question directly in a single response.\n"
    "- You have NO tools available - you cannot read files, run commands, search, or take any actions\n"
    "</system-reminder>\n\n"
)


def side_question(follow, keep_catalog, layout):
    side = copy.deepcopy(follow)
    if layout.startswith("cli"):
        side.pop("tool_choice", None)
    else:
        side["tool_choice"] = {"type": "none"}
    if not keep_catalog:
        side["tools"] = []
    if layout == "separate":
        side["messages"].append({"role": "user", "content": "side question"})
    else:
        if layout.startswith("cli"):
            side["messages"][-1]["content"].append({"type": "text", "text": SIDE_QUESTION_REMINDER})
        side["messages"][-1]["content"].append({"type": "text", "text": "side question"})
    if layout == "cli_with_system":
        side["messages"].append({"role": "system", "content": "synthetic hook context"})
    return side


@pytest.mark.parametrize("layout", ["separate", "merged", "cli", "cli_with_system"])
@pytest.mark.parametrize("keep_catalog", [False, True])
@pytest.mark.parametrize("main_in_flight", [False, True])
def test_http_side_question_never_consumes_main_tool_continuation(native_app, monkeypatch, keep_catalog, main_in_flight, layout):
    gw = native_app.state.gateway
    gw.cfg.external_sub = None
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "synthetic"))
    original = gw.handle
    main_started = asyncio.Event()
    release_main = asyncio.Event()
    calls = []

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        calls.append(copy.deepcopy(body))
        content = next(message for message in reversed(body["messages"]) if message["role"] != "system")["content"]
        if content == "side question" or isinstance(content, list) and {"type": "text", "text": "side question"} in content:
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
            side = side_question(follow, keep_catalog, layout)
            if main_in_flight:
                main_task = asyncio.create_task(gw.handle("anthropic", follow, {"x-session-id": "same-frontend"}))
                await asyncio.wait_for(main_started.wait(), 2)
            before = copy.deepcopy(side)
            answer = await gw.handle("anthropic", side, {"x-session-id": "same-frontend"})
            assert answer.body["content"][0]["text"] == "side answer"
            assert calls[-1]["tools"] == []
            assert calls[-1]["tool_choice"] == {"type": "none"}
            assert calls[-1]["messages"] == side["messages"]
            assert side == before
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


def test_main_retry_while_btw_in_flight_after_native_limit_and_no_http_provider(tmp_path, monkeypatch):
    from test_claude_bridge import body, client_for, install_backup, make_app

    from orchestra.claude_bridge import ClaudeBridgeSession

    async def check():
        app = make_app(tmp_path, monkeypatch, mode="tool_quota")
        gw = app.state.gateway
        calls = install_backup(app)
        owner = {"x-session-id": "same-frontend"}
        side_started, release_side = asyncio.Event(), asyncio.Event()
        start = ClaudeBridgeSession.start

        async def hold_side(session, request):
            if not request["tools"]:
                side_started.set()
                await release_side.wait()
            return await start(session, request)

        monkeypatch.setattr(ClaudeBridgeSession, "start", hold_side)
        side_task = None
        try:
            async with client_for(app) as client:
                initial = body()
                first = await client.post("/v1/messages", json=initial, headers=owner)
                follow = continuation(initial, first.json(), "already executed once")
                main = next(iter(gw.native_messages.sessions.values()))
                side = side_question(follow, True, "cli")
                monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
                side_task = asyncio.create_task(client.post("/v1/messages", json=side, headers=owner))
                await asyncio.wait_for(side_started.wait(), 3)

                # 主桥收到结果才限流；HTTP 池在发往任何上游之前拒绝准入。
                gw.ledger.set_provider_disabled("api", True)
                blocked = await client.post("/v1/messages", json=follow, headers=owner)
                assert blocked.status_code == 503 and blocked.json()["error"]["type"] == "no_provider_available"
                assert main.process.returncode is not None and not calls
                retry = await client.post("/v1/messages", json=follow, headers=owner)
                assert retry.status_code == 503 and retry.json()["error"]["type"] == "no_provider_available"
                assert not calls
                foreign = await client.post("/v1/messages", json=follow, headers={"x-session-id": "other"})
                assert foreign.status_code == 400 and not calls

                gw.ledger.set_provider_disabled("api", False)
                final = await client.post("/v1/messages", json=follow, headers=owner)
                assert final.status_code == 200 and final.json()["stop_reason"] == "end_turn"
                assert len(calls) == 1 and calls[0]["messages"] == follow["messages"]
                assert calls[0]["tools"] == initial["tools"]
                assert not side_task.done()
                release_side.set()
                answer = await side_task
                assert answer.status_code == 200 and answer.json()["stop_reason"] == "end_turn"
                assert not gw.native_messages.sessions
        finally:
            release_side.set()
            if side_task is not None:
                await asyncio.gather(side_task, return_exceptions=True)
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


@pytest.mark.parametrize("marker_location", ["tool_output", "old_history", "absent"])
def test_normal_continuation_text_does_not_fork_main(native_app, marker_location):
    async def check():
        gw = native_app.state.gateway
        headers = {"x-session-id": "ordinary-continuation"}
        try:
            initial = request()
            first = await gw.handle("anthropic", initial, headers)
            main = next(iter(gw.native_messages.sessions.values()))
            follow = continuation(initial, first.body, "main tool result")
            if marker_location == "tool_output":
                follow["messages"][-1]["content"][0]["content"] += SIDE_QUESTION_REMINDER
            elif marker_location == "old_history":
                follow["messages"][0]["content"] = SIDE_QUESTION_REMINDER + "old question"
            follow["messages"][-1]["content"].append({"type": "text", "text": "continue main"})
            final = await gw.handle("anthropic", follow, headers)
            assert final.body["stop_reason"] == "end_turn"
            assert "main tool result" in str(final.body)
            assert main.process.returncode == 0
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_official_side_question_without_tool_results_is_readonly(tmp_path, monkeypatch):
    from test_claude_bridge import body, make_app

    async def check():
        gw = make_app(tmp_path, monkeypatch, native_only=True).state.gateway
        headers = {"x-session-id": "side-without-tool-results"}
        try:
            initial = body()
            first = await gw.handle("anthropic", initial, headers)
            main = next(iter(gw.native_messages.sessions.values()))
            side = copy.deepcopy(initial)
            side["messages"].append({"role": "user", "content": [
                {"type": "text", "text": SIDE_QUESTION_REMINDER},
                {"type": "text", "text": "side question"},
            ]})
            side["messages"].append({"role": "system", "content": "synthetic hook context"})
            monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
            answer = await gw.handle("anthropic", side, headers)
            assert answer.body["stop_reason"] == "end_turn"
            captured = json.loads((tmp_path / "request.json").read_text())
            assert captured["tool_choice"] == {"type": "none"}
            assert captured["messages"] == side["messages"]
            assert list(gw.native_messages.sessions.values()) == [main]
            assert main.pending
            final = await gw.handle("anthropic", continuation(initial, first.body, "main result"), headers)
            assert final.body["stop_reason"] == "end_turn"
            assert main.process.returncode == 0
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("layout", ["separate", "merged", "cli", "cli_with_system"])
@pytest.mark.parametrize("keep_catalog", [False, True])
def test_official_side_question_can_read_bridge_history_without_waking_main(tmp_path, monkeypatch, keep_catalog, layout):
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
            side = side_question(follow, keep_catalog, layout)
            monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
            before = copy.deepcopy(side)
            answer = await gw.handle("anthropic", side, {"x-session-id": "same-official-frontend"})
            assert answer.body["stop_reason"] == "end_turn"
            captured = json.loads((tmp_path / "request.json").read_text())
            assert captured["tool_choice"] == {"type": "none"}
            assert captured["messages"] == side["messages"]
            assert side == before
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
