"""并发历史仅能读取已完成结果，不得唤醒或复制活调用。"""
import asyncio
import copy
import json
import uuid

import pytest
from test_btw_isolation import SIDE_QUESTION_REMINDER
from test_claude_bridge import body, install_backup, make_app
from test_native_concurrency import continuation

from orchestra.engine import GatewayError

OWNER = {"x-session-id": "same-owner"}


def history(*, external=False, split=False):
    request = body()
    ids = ["external_1", "external_2"] if external else ["toolu_cw_" + uuid.uuid4().hex for _ in range(2)]
    calls = [{"type": "tool_use", "id": i, "name": "Read", "input": {"file_path": "a"}} for i in ids]
    results = [{"type": "tool_result", "tool_use_id": i, "content": "已完成"} for i in reversed(ids)]
    question = [{"type": "text", "text": "继续"}] * 3
    if split:
        request["messages"] += [{"role": "assistant", "content": [call]} for call in calls]
        request["messages"].append({"role": "assistant", "content": "工具调用结束"})
        request["messages"] += [{"role": "user", "content": [result]} for result in results]
        request["messages"].append({"role": "user", "content": question})
    else:
        request["messages"] += [{"role": "assistant", "content": calls}, {"role": "user", "content": results + question}]
    request["messages"].append({"role": "system", "content": "hook"})
    return request


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("plan", [False, True])
def test_same_owner_recovers_only_disjoint_completed_history(tmp_path, monkeypatch, external, split, plan):
    async def check():
        app = make_app(tmp_path, monkeypatch)
        gw = app.state.gateway
        calls = install_backup(app)
        try:
            first = await gw.handle("anthropic", body(), OWNER)
            key, live = next(iter(gw.native_messages.sessions.items()))
            pending = set(live.pending)
            request = history(external=external, split=split)
            original = copy.deepcopy(request)
            monkeypatch.setenv("BRIDGE_TEST_MODE", "quota" if plan else "text")
            recovered = await gw.handle("anthropic", request, OWNER)
            assert recovered.body["stop_reason"] == "end_turn"
            if plan:
                assert recovered.decision_reason == "canonical-plan-history:backup"
                assert len(calls) == 1 and not calls[0].get("tools") and "已完成" in str(calls[0])
            else:
                assert recovered.decision_reason == "canonical-native-history:official"
                sent = json.loads((tmp_path / "request.json").read_text())
                assert sent["tool_choice"] == {"type": "none"} and not sent.get("tools")
            assert request == original and gw.native_messages.sessions == {key: live}
            assert live.pending == pending and not live.lock.locked() and live.process.returncode is None
            final = await gw.handle("anthropic", continuation(body(), first.body, "主工具结果"), OWNER)
            assert "主工具结果" in str(final.body) and not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("failure", ["overlap", "missing", "duplicate_call", "mixed", "malformed", "required"])
def test_broken_or_owned_history_cannot_recover(tmp_path, monkeypatch, failure):
    async def check():
        gw = make_app(tmp_path, monkeypatch).state.gateway
        try:
            await gw.handle("anthropic", body(), OWNER)
            live = next(iter(gw.native_messages.sessions.values()))
            pending = set(live.pending)
            request = history()
            calls, results = [m["content"] for m in request["messages"][1:3]]
            if failure == "missing":
                results.pop(0)
            elif failure == "duplicate_call":
                calls.append(calls[0])
            elif failure == "required":
                request["tool_choice"] = {"type": "any"}
            else:
                calls[0]["id"] = results[1]["tool_use_id"] = {
                    "overlap": next(iter(pending)), "mixed": "external", "malformed": "toolu_cw_bad"}[failure]
            with pytest.raises(GatewayError) as error:
                await gw.handle("anthropic", request, OWNER)
            assert error.value.code == "invalid_tool_result"
            assert live.pending == pending and not live.lock.locked()
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("consume", [False, True])
def test_inflight_results_stay_owned_through_stream_close(tmp_path, monkeypatch, active, consume):
    async def check():
        gw = make_app(tmp_path, monkeypatch, native_only=True).state.gateway
        try:
            if active:
                first = await gw.handle("anthropic", body(), OWNER)
                request = continuation(body(), first.body, "已交付")
            else:
                request = history()
            monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
            result = await gw.handle("anthropic", {**request, "stream": True}, OWNER)
            try:
                if consume:
                    await anext(result.stream)
                for headers in (OWNER, {"x-session-id": "other"}):
                    with pytest.raises(GatewayError) as error:
                        await gw.handle("anthropic", request, headers)
                    assert error.value.code == "invalid_tool_result"
                independent = await gw.handle("anthropic", history(), OWNER)
                assert independent.body["stop_reason"] == "end_turn"
            finally:
                await result.stream.aclose()
            assert not gw.native_messages.sessions and not gw.native_messages._inflight_results
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_plan_recovery_reserves_ids_before_http_and_releases_on_cancellation(tmp_path, monkeypatch):
    import time

    import httpx

    async def check():
        gw = make_app(tmp_path, monkeypatch).state.gateway
        gw.native_messages.cooldowns["official"] = time.time() + 60
        sent = asyncio.Event()
        calls = []

        async def upstream(request):
            calls.append(json.loads(request.content))
            sent.set()
            await asyncio.Event().wait()

        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        request = history()
        task = asyncio.create_task(gw.handle("anthropic", request, OWNER))
        try:
            await asyncio.wait_for(sent.wait(), 3)
            assert not gw.native_messages.sessions
            with pytest.raises(GatewayError) as error:
                await asyncio.wait_for(gw.handle("anthropic", request, OWNER), 2)
            assert error.value.code == "invalid_tool_result" and len(calls) == 1
            assert not calls[0].get("tools")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await gw.aclose()
        assert task.cancelled() and not gw.native_messages._inflight_results
    asyncio.run(check())


@pytest.mark.parametrize("broken", [False, True])
def test_inline_btw_cannot_consume_live_result(tmp_path, monkeypatch, broken):
    async def check():
        gw = make_app(tmp_path, monkeypatch, native_only=True).state.gateway
        try:
            first = await gw.handle("anthropic", body(), OWNER)
            live = next(iter(gw.native_messages.sessions.values()))
            follow = continuation(body(), first.body, "主工具结果")
            side = copy.deepcopy(follow)
            side["messages"][-1]["content"].append({"type": "text", "text": SIDE_QUESTION_REMINDER + "问题"})
            monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
            if broken:
                side["messages"][-2]["content"] = []
                with pytest.raises(GatewayError) as error:
                    await gw.handle("anthropic", side, OWNER)
                assert error.value.code == "invalid_tool_result"
            else:
                await gw.handle("anthropic", side, OWNER)
                assert json.loads((tmp_path / "request.json").read_text())["tool_choice"] == {"type": "none"}
            assert live.process.returncode is None and live.pending
            result = await gw.handle("anthropic", follow, OWNER)
            assert "主工具结果" in str(result.body)
        finally:
            await gw.aclose()
    asyncio.run(check())
