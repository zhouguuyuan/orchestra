import asyncio
import json

from test_claude_bridge import body, client_for, install_backup, make_app


def test_expired_claude_tool_round_recovers_from_results_without_tools(tmp_path, monkeypatch):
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
                assert gateway.native_messages.sessions.get(key) is session

                await gateway.native_messages.remove(key, session)
                request["messages"][-1]["content"].append({"type": "text", "text": "Use the completed result."})
                result["tool_use_id"] = call["id"][:-1] + ("0" if call["id"][-1] != "0" else "1")
                mismatched = await client.post("/v1/messages", json=request, headers=owner)
                assert mismatched.status_code == 400
                result["tool_use_id"] = call["id"]

                # Explicit quota rejection allows only a text completion on a Plan target.
                monkeypatch.setenv("BRIDGE_TEST_MODE", "quota")
                limited = await client.post("/v1/messages", json={**request, "stream": True}, headers=owner)
                assert limited.status_code == 200, limited.text
                assert limited.headers["x-gateway-reason"] == "canonical-plan-history:backup"
                assert "Successor retains context" in limited.text and "event: message_stop" in limited.text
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
