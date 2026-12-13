from copy import deepcopy
import asyncio
import json
import sys

from test_claude_bridge import WORKER, body, client_for, make_app


def test_tool_search_expands_catalog_and_offers_discovered_tool(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch)
        worker = WORKER.replace(
            "result=rpc('tools/call',{'name':'t0','arguments':{'file_path':'input.txt'}})",
            """if len(tools) == 1:
  rpc('tools/call',{'name':'t0','arguments':{'query':'synthetic'}})
  Path(os.environ['BRIDGE_TEST_RECORD']+'.replayed').touch()
  sys.exit(1)
 assert tools[1]['description'].startswith('LookupRecord:')
 result=rpc('tools/call',{'name':'t1','arguments':{'record':'synthetic'}})""",
        )
        (tmp_path / "claude").write_text(worker.replace("#!PYTHON", "#!" + sys.executable))
        gateway = app.state.gateway
        try:
            async with client_for(app) as client:
                request = body()
                request["tools"] = [{
                    "name": "ToolSearch", "input_schema": {"type": "object",
                    "properties": {"query": {"type": "string"}}, "required": ["query"]},
                }]
                first = await client.post("/v1/messages", json=request)
                assert first.status_code == 200
                call = next(block for block in first.json()["content"] if block["type"] == "tool_use")
                assert call["name"] == "ToolSearch"
                original = next(iter(gateway.native_messages.sessions.values()))
                request["messages"] += [
                    {"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [{
                        "type": "tool_result", "tool_use_id": call["id"],
                        "content": [{"type": "tool_reference", "tool_name": "LookupRecord"}],
                    }]},
                ]
                request["tools"].append({
                    "name": "LookupRecord", "input_schema": {"type": "object",
                    "properties": {"record": {"type": "string"}}, "required": ["record"]},
                })
                for invalid in ("unreferenced", "changed_schema"):
                    rejected = deepcopy(request)
                    if invalid == "unreferenced":
                        rejected["tools"][1]["name"] = "Unrelated"
                    else:
                        rejected["tools"][0]["input_schema"]["required"] = []
                    response = await client.post("/v1/messages", json=rejected)
                    assert response.status_code == 400
                    assert response.json()["error"]["type"] == "tool_catalog_changed"
                    assert next(iter(gateway.native_messages.sessions.values())) is original

                resumed = await client.post("/v1/messages", json=request)
                assert resumed.status_code == 200, resumed.text
                found = next(block for block in resumed.json()["content"] if block["type"] == "tool_use")
                assert found["name"] == "LookupRecord" and found["input"] == {"record": "synthetic"}
                assert found["id"] != call["id"] and original.process.returncode is not None
                assert not (tmp_path / "request.json.replayed").exists()
                recorded = json.loads((tmp_path / "request.json").read_text())
                assert recorded["messages"] == request["messages"]

                request["messages"] += [
                    {"role": "assistant", "content": resumed.json()["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": found["id"],
                                                "content": "DISCOVERED_TOOL_OK"}]},
                ]
                completed = await client.post("/v1/messages", json=request)
                assert completed.status_code == 200 and completed.json()["stop_reason"] == "end_turn"
                assert "DISCOVERED_TOOL_OK" in completed.text
                assert not gateway.native_messages.sessions
        finally:
            await gateway.aclose()

    asyncio.run(scenario())
