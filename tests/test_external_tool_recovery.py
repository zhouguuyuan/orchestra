"""完整外部工具历史不能被无关活动会话阻断；恢复不得重跑工具。"""
import asyncio
import json

import pytest

from test_claude_bridge import body, client_for, make_app


@pytest.mark.parametrize("fragmented", [False, True])
@pytest.mark.parametrize("question", ["none", "merged", "separate"])
@pytest.mark.parametrize("readonly_catalog", [False, True])
def test_completed_http_results_recover_readonly_beside_an_unrelated_live_round(tmp_path, monkeypatch, question, readonly_catalog, fragmented):
    async def scenario():
        app = make_app(tmp_path, monkeypatch)
        gateway = app.state.gateway
        owner = {"x-session-id": "shared-owner"}
        try:
            async with client_for(app) as client:
                live_request = body()
                live = await client.post("/v1/messages", json=live_request, headers=owner)
                assert live.status_code == 200
                live_call = next(block for block in live.json()["content"] if block["type"] == "tool_use")
                key, session = next(iter(gateway.native_messages.sessions.items()))
                pid = session.process.pid
                history = body()
                external_call = {"type": "tool_use", "id": "external_http_completed", "name": "Read", "input": {"file_path": "old.txt"}}
                history["messages"] += [
                    {"role": "assistant", "content": [external_call]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": external_call["id"], "content": "completed external result"}]},
                ]
                if fragmented:
                    # 同一逻辑回合被前端拆成文本、工具、文本三个 assistant 条目。
                    history["messages"].insert(-2, {"role": "assistant", "content": "before tool"})
                    history["messages"].insert(-1, {"role": "assistant", "content": "after tool"})
                if question == "merged":
                    history["messages"][-1]["content"].append({"type": "text", "text": "Read the completed result only."})
                elif question == "separate":
                    history["messages"].append({"role": "user", "content": "Read the completed result only."})
                if readonly_catalog:
                    history.update(tools=[], tool_choice={"type": "none"})
                monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
                recovered = await client.post("/v1/messages", json=history, headers=owner)
                assert recovered.status_code == 200, recovered.text
                assert recovered.json()["stop_reason"] == "end_turn"
                assert all(block["type"] == "text" for block in recovered.json()["content"])
                recorded = json.loads((tmp_path / "request.json").read_text())
                assert not recorded.get("tools")
                assert recorded["tool_choice"] == {"type": "none"}
                assert gateway.native_messages.sessions == {key: session}
                assert session.process.pid == pid and session.process.returncode is None
                assert session.pending == {live_call["id"]} and not session.lock.locked()

                live_request["messages"] += [
                    {"role": "assistant", "content": live.json()["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": live_call["id"], "content": "live result"}]},
                ]
                final = await client.post("/v1/messages", json=live_request, headers=owner)
                assert final.status_code == 200 and final.json()["stop_reason"] == "end_turn"
                assert not gateway.native_messages.sessions
        finally:
            await gateway.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("rejection", ["incomplete", "required-tool", "invalid-cw-id"])
def test_external_readonly_recovery_does_not_relax_invalid_history(tmp_path, monkeypatch, rejection, caplog):
    async def scenario():
        app = make_app(tmp_path, monkeypatch)
        gateway = app.state.gateway
        owner = {"x-session-id": "shared-owner"}
        try:
            async with client_for(app) as client:
                live = await client.post("/v1/messages", json=body(), headers=owner)
                assert live.status_code == 200
                key, session = next(iter(gateway.native_messages.sessions.items()))
                pending = set(session.pending)
                history = body()
                call_id = "toolu_cw_invalid" if rejection == "invalid-cw-id" else "external_http_completed"
                history["messages"] += [
                    {"role": "assistant", "content": [{"type": "tool_use", "id": call_id, "name": "Read", "input": {}}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "not_matching" if rejection == "incomplete" else call_id, "content": "private completed value"}]},
                ]
                if rejection == "required-tool":
                    history["tool_choice"] = {"type": "any"}
                reply = await client.post("/v1/messages", json=history, headers=owner)
                assert reply.status_code == 400
                assert gateway.native_messages.sessions == {key: session}
                assert session.pending == pending and session.process.returncode is None
                assert "private completed value" not in caplog.text and call_id not in caplog.text
        finally:
            await gateway.aclose()
    asyncio.run(scenario())
