import asyncio
import json

from test_claude_bridge import body, client_for, install_backup, make_app


def test_expired_claude_tool_round_recovers_from_results_without_tools(tmp_path, monkeypatch, caplog):
    async def scenario():
        app = make_app(tmp_path, monkeypatch)
        gateway = app.state.gateway
        backup_calls = install_backup(app)
        owner = {"x-session-id": "owner"}
        try:
            async with client_for(app) as client:
                request = body()
                first = await client.post("/v1/messages", json=request, headers=owner)
                assert first.status_code == 200
                assert first.json()["stop_reason"] == "tool_use"
                call = next(block for block in first.json()["content"] if block["type"] == "tool_use")
                result = {"type": "tool_result", "tool_use_id": call["id"], "content": "Completed result"}
                request["messages"] += [
                    {"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [result]},
                ]
                key, session = next(iter(gateway.native_messages.sessions.items()))
                other = await client.post("/v1/messages", json=request, headers={"x-session-id": "other"})
                assert other.status_code == 400
                assert "reason=active_tool_id_conflict" in caplog.text
                assert call["id"] not in caplog.text
                assert gateway.native_messages.sessions.get(key) is session

                await gateway.native_messages.remove(key, session)
                request["messages"][-1]["content"].append({"type": "text", "text": "Use the completed result."})
                result["tool_use_id"] = call["id"][:-1] + ("0" if call["id"][-1] != "0" else "1")
                mismatched = await client.post("/v1/messages", json=request, headers=owner)
                assert mismatched.status_code == 400
                assert "reason=incomplete_tool_history" in caplog.text
                result["tool_use_id"] = call["id"]
                required = await client.post("/v1/messages", json={**request, "tool_choice": {"type": "any"}}, headers=owner)
                assert required.status_code == 400
                assert "reason=required_tool_choice" in caplog.text
                assert "Completed result" not in caplog.text and call["id"] not in caplog.text

                # Explicit quota rejection allows only a text completion on a Plan target.
                monkeypatch.setenv("BRIDGE_TEST_MODE", "quota")
                limited = await client.post("/v1/messages", json={**request, "stream": True}, headers=owner)
                assert limited.status_code == 200, limited.text
                assert limited.headers["x-gateway-reason"] == "canonical-plan-history:backup"
                assert "后继保留上下文" in limited.text and "event: message_stop" in limited.text
                assert len(backup_calls) == 1
                sent = backup_calls[0]
                assert not sent.get("tools") and not sent.get("tool_choice")
                assert len(sent["messages"]) == 1 and sent["messages"][0]["role"] == "user"
                assert "Completed result" in sent["messages"][0]["content"]
                gateway.native_messages.cooldowns.clear()

                monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
                recovered = await client.post("/v1/messages", json=request, headers=owner)
                assert recovered.status_code == 200, recovered.text
                assert recovered.headers["x-gateway-reason"] == "canonical-native-history:official"
                assert recovered.json()["stop_reason"] == "end_turn"
                assert all(block["type"] == "text" for block in recovered.json()["content"])
                recorded = json.loads((tmp_path / "request.json").read_text())
                assert recorded["tool_choice"] == {"type": "none"}
                assert recorded["messages"][-1] == request["messages"][-1]
                assert len(backup_calls) == 1 and not gateway.native_messages.sessions

                request["messages"] += [
                    {"role": "assistant", "content": recovered.json()["content"]},
                    {"role": "user", "content": "Start a separate read."},
                ]
                monkeypatch.setenv("BRIDGE_TEST_MODE", "tool")
                following = await client.post("/v1/messages", json=request, headers=owner)
                assert following.status_code == 200
                assert following.json()["stop_reason"] == "tool_use"
        finally:
            await gateway.aclose()

    asyncio.run(scenario())


def test_expired_result_recovery_does_not_block_or_consume_unrelated_live_round(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch)
        gateway = app.state.gateway
        owner = {"x-session-id": "shared-owner"}
        try:
            async with client_for(app) as client:
                expired_request = body()
                first = await client.post("/v1/messages", json=expired_request, headers=owner)
                assert first.status_code == 200
                old_content = first.json()["content"]
                old_call = next(block for block in old_content if block["type"] == "tool_use")
                old_key, old_session = next(iter(gateway.native_messages.sessions.items()))
                await gateway.native_messages.remove(old_key, old_session)

                live_request = body()
                live_request["messages"][0]["content"] = "Separate independent task."
                live = await client.post("/v1/messages", json=live_request, headers=owner)
                assert live.status_code == 200
                live_content = live.json()["content"]
                live_call = next(block for block in live_content if block["type"] == "tool_use")
                live_key, live_session = next(iter(gateway.native_messages.sessions.items()))
                live_pid = live_session.process.pid
                assert old_call["id"] != live_call["id"]

                expired_request["messages"] += [
                    {"role": "assistant", "content": old_content},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": old_call["id"], "content": "completed before expiry"}]},
                ]
                monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
                recovered = await client.post("/v1/messages", json=expired_request, headers=owner)
                assert recovered.status_code == 200, recovered.text
                assert recovered.headers["x-gateway-reason"] == "canonical-native-history:official"
                assert all(block["type"] == "text" for block in recovered.json()["content"])
                assert gateway.native_messages.sessions == {live_key: live_session}
                assert live_session.process.pid == live_pid
                assert live_session.pending == {live_call["id"]} and not live_session.lock.locked()

                live_request["messages"] += [
                    {"role": "assistant", "content": live_content},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": live_call["id"], "content": "live result"}]},
                ]
                last = await client.post("/v1/messages", json=live_request, headers=owner)
                assert last.status_code == 200, last.text
                assert last.json()["stop_reason"] == "end_turn"
                assert not gateway.native_messages.sessions
        finally:
            await gateway.aclose()
    asyncio.run(scenario())
