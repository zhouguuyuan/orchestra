"""Native Messages consumption of the complete heterogeneous pool without real accounts."""
import asyncio
import json

import httpx
import pytest
from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.external_sub import ExternalSub
from test_execution_targets import _write


@pytest.fixture
def native_app(tmp_path):
    worker = tmp_path / "seatmux"
    worker.write_text('''#!/usr/bin/env python3
import sys,json
initial=json.loads(sys.stdin.readline())
def emit(v):print(json.dumps(v),flush=True)
emit({"type":"ready","account":"test-account","auth_method":"oauth-personal"})
emit({"type":"text","text":"Perform the read"})
emit({"type":"tool","id":"toolu_test","name":"Read","input":{"file_path":"input.txt"}})
result=json.loads(sys.stdin.readline())
if result.get("id")!="toolu_test":sys.exit(9)
emit({"type":"text","text":"Read result:"+result["content"][0]["text"]})
emit({"type":"done","status":"success","protocol":"acp","auth_method":"oauth-personal","stop_reason":"end_turn","process_cleanup":"exited","native_exit_code":0,"usage":{"inputTokens":10,"outputTokens":5}})
''')
    worker.chmod(0o700)
    cfg = GatewayConfig.load(_write(tmp_path))
    cfg.model_pools["agentos-subordinate"] = ("hydrogen4", "cpa-luna")
    cfg.external_sub = ExternalSub(str(worker), str(tmp_path / "state"), 15)
    app = create_app(cfg, tmp_path / "ledger.db")
    return app


def request(stream=False):
    return {"model": "agentos-subordinate", "max_tokens": 256, "stream": stream,
            "messages": [{"role": "user", "content": "Read input.txt"}],
            "tools": [{"name": "Read", "description": "Read file", "input_schema": {"type": "object"}}]}


def replace_native_worker(native_app, source):
    from pathlib import Path

    worker = Path(native_app.state.gateway.cfg.external_sub.executable)
    worker.write_text(source)
    worker.chmod(0o700)
    return worker


@pytest.mark.parametrize("trailing_role", ["user", "system"])
def test_complete_pool_native_tool_loop(native_app, trailing_role):
    async def check():
        app = native_app
        gw = app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                body = request()
                first = await client.post("/v1/messages", json=body)
                assert first.status_code == 200, first.text
                assert first.headers["x-gateway-provider"] == "seatmux"
                assert first.headers["x-gateway-account"] == "test-account"
                payload = first.json()
                assert payload["stop_reason"] == "tool_use"
                call = next(p for p in payload["content"] if p["type"] == "tool_use")
                assert call["name"] == "Read" and call["input"] == {"file_path": "input.txt"}
                body["messages"] += [{"role": "assistant", "content": payload["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "Actual content"}]}]
                body["messages"].append({"role": trailing_role, "content": "Continue the original task without losing tool results."})
                body["tools"][-1]["cache_control"] = {"type": "ephemeral"}
                last = await client.post("/v1/messages", json=body)
                assert last.status_code == 200, last.text
                assert last.json()["stop_reason"] == "end_turn"
                assert "Actual content" in json.dumps(last.json(), ensure_ascii=False)
                assert not gw.native_messages.sessions
                models = (await client.get("/v1/models")).json()["data"]
                assert "agentos-subordinate" in {m["id"] for m in models}
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("before,after", [(None, True), (True, False), (True, None)])
@pytest.mark.parametrize("explicit_session", [False, True])
def test_deferred_loading_hint_changes_keep_native_session(native_app, before, after, explicit_session):
    async def check():
        gw = native_app.state.gateway
        headers = {"x-session-id": "deferred-hints"} if explicit_session else {}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                if before is not None:
                    body["tools"][0]["defer_loading"] = before
                first = await client.post("/v1/messages", json=body, headers=headers)
                assert first.status_code == 200, first.text
                session = next(iter(gw.native_messages.sessions.values()))
                process = session.process
                body["messages"] += [{"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_test", "content": "Actual content"}]}]
                if after is None:
                    body["tools"][0].pop("defer_loading", None)
                else:
                    body["tools"][0]["defer_loading"] = after
                last = await client.post("/v1/messages", json=body, headers=headers)
                assert last.status_code == 200, last.text
                assert last.json()["stop_reason"] == "end_turn"
                assert "Actual content" in json.dumps(last.json(), ensure_ascii=False)
                assert session.process is process
                assert process.returncode is not None
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("explicit_session", [False, True])
@pytest.mark.parametrize("reverse_initial", [False, True])
def test_tool_order_changes_keep_native_session(native_app, explicit_session, reverse_initial):
    async def check():
        gw = native_app.state.gateway
        headers = {"x-session-id": "tool-order"} if explicit_session else {}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                body["tools"].append({"name": "Other", "input_schema": {"type": "object"}})
                if reverse_initial:
                    body["tools"].reverse()
                first = await client.post("/v1/messages", json=body, headers=headers)
                assert first.status_code == 200, first.text
                session = next(iter(gw.native_messages.sessions.values()))
                process = session.process
                body["messages"] += [{"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_test", "content": "Actual content"}]}]
                body["tools"].reverse()
                last = await client.post("/v1/messages", json=body, headers=headers)
                assert last.status_code == 200, last.text
                assert last.json()["stop_reason"] == "end_turn"
                assert "Actual content" in json.dumps(last.json(), ensure_ascii=False)
                assert session.process is process
                assert process.returncode is not None
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("is_error", [False, True])
def test_custom_tool_search_definitions_and_references_pass_through(native_app, monkeypatch, is_error):
    from orchestra.native_messages import NativeSession

    replace_native_worker(native_app, '''#!/usr/bin/env python3
import sys,json
def emit(v):print(json.dumps(v),flush=True)
initial=json.loads(sys.stdin.readline())
emit({"type":"ready","account":"test-account","auth_method":"oauth-personal"})
emit({"type":"tool","id":"search_result","name":"ToolSearch","input":{"query":"Read"}})
result=json.loads(sys.stdin.readline())
emit({"type":"text","text":json.dumps(result)})
emit({"type":"done","status":"success","protocol":"acp","auth_method":"oauth-personal","stop_reason":"end_turn","process_cleanup":"exited","native_exit_code":0})
''')
    sent = []
    original_send = NativeSession.send

    async def send(session, command):
        sent.append(json.loads(json.dumps(command)))
        await original_send(session, command)

    monkeypatch.setattr(NativeSession, "send", send)

    async def check():
        gw = native_app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                body["tools"][0]["defer_loading"] = True
                body["tools"].insert(0, {"type": "custom", "name": "ToolSearch", "description": "Search client tools",
                    "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}})
                first = await client.post("/v1/messages", json=body)
                assert first.status_code == 200, first.text
                assert first.json()["stop_reason"] == "tool_use"
                assert sent[0]["tools"] == body["tools"]
                content = [{"type": "text", "text": "Matching tools"}, {"type": "tool_reference", "tool_name": "Read"}]
                body["messages"] += [{"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "search_result",
                        "content": content, "is_error": is_error}]}]
                last = await client.post("/v1/messages", json=body)
                assert last.status_code == 200, last.text
                expected = {"type": "tool_result", "id": "search_result", "content": content, "is_error": is_error}
                assert sent[1] == expected
                text = next(block["text"] for block in last.json()["content"] if block["type"] == "text")
                assert json.loads(text) == expected
                assert sum(command["type"] == "start" for command in sent) == 1
                assert last.json()["stop_reason"] == "end_turn"
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("mutation", ["name", "schema", "type", "add", "remove"])
def test_actual_tool_catalog_changes_remain_rejected(native_app, monkeypatch, mutation):
    from orchestra.native_messages import NativeSession

    sent = []
    original_send = NativeSession.send

    async def send(session, command):
        sent.append(command["type"])
        await original_send(session, command)

    monkeypatch.setattr(NativeSession, "send", send)

    async def check():
        gw = native_app.state.gateway
        headers = {"x-session-id": "catalog-identity"}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                first = await client.post("/v1/messages", json=body, headers=headers)
                assert first.status_code == 200, first.text
                session = next(iter(gw.native_messages.sessions.values()))
                body["messages"] += [{"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_test", "content": "data"}]}]
                if mutation == "name":
                    body["tools"][0]["name"] = "OtherRead"
                elif mutation == "schema":
                    body["tools"][0]["input_schema"]["required"] = ["file_path"]
                elif mutation == "type":
                    body["tools"][0]["type"] = "tool_search_tool_regex_20251119"
                elif mutation == "add":
                    body["tools"].append({"name": "Extra", "input_schema": {"type": "object"}})
                else:
                    body["tools"] = []
                result = await client.post("/v1/messages", json=body, headers=headers)
                assert result.status_code == 400, result.text
                expected = "unsupported_server_tool" if mutation == "type" else "tool_catalog_changed"
                assert result.json()["error"]["type"] == expected
                assert sent == ["start"]
                assert next(iter(gw.native_messages.sessions.values())) is session
                assert session.pending == {"toolu_test"}
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("tool_type", ["tool_search_tool_regex_20251119", "tool_search_tool_bm25_20251119"])
def test_server_tool_search_rejected_before_native_start(native_app, monkeypatch, tool_type):
    async def forbidden(*args, **kwargs):
        pytest.fail("Unsupported server tools must neither start native processes nor fall back")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(native_app.state.gateway.router, "message_admission", forbidden)

    async def check():
        gw = native_app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                body["tools"].insert(0, {"type": tool_type, "name": "tool_search_tool"})
                result = await client.post("/v1/messages", json=body)
                assert result.status_code == 400, result.text
                assert result.json()["error"]["type"] == "unsupported_server_tool"
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_native_stream_contains_real_tool_events(native_app):
    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                response = await client.post("/v1/messages", json=request(True))
                assert response.status_code == 200, response.text
                assert "event: content_block_start" in response.text
                assert '"tool_use"' in response.text
                assert '"stop_reason": "tool_use"' in response.text
                assert "message_stop" in response.text
        finally:
            await native_app.state.gateway.aclose()
    asyncio.run(check())


def test_unstarted_stream_close_releases_process_and_session(native_app):
    async def check():
        gw = native_app.state.gateway
        try:
            result = await gw.handle("anthropic", request(True))
            session = next(iter(gw.native_messages.sessions.values()))
            assert session.lock.locked()
            await result.stream.aclose()
            assert not gw.native_messages.sessions
            assert session.process.returncode is not None
            assert not session.lock.locked()
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_interrupted_stream_releases_process_and_session(native_app):
    async def check():
        gw = native_app.state.gateway
        try:
            result = await gw.handle("anthropic", request(True))
            session = next(iter(gw.native_messages.sessions.values()))
            await result.stream.__anext__()
            await result.stream.aclose()
            assert not gw.native_messages.sessions
            assert session.process.returncode is not None
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("stream", [False, True])
def test_prestart_unavailable_pins_http_target_through_tool_results(native_app, monkeypatch, stream):
    from orchestra.engine import EngineResult

    gw = native_app.state.gateway
    replace_native_worker(native_app, '''#!/usr/bin/env python3
import json,sys
sys.stdin.readline()
print(json.dumps({"type":"error","native_started":False,"error":{"code":"no_eligible_account","message":"zero"}}),flush=True)
sys.exit(1)
''')
    # Shared production classification consumes only SeatMux not-started receipts, not quota snapshots.
    monkeypatch.setattr("orchestra.external_sub.external_status", lambda *_: pytest.fail("Quota must not be read"))
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
    original = gw.handle
    calls = []

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        calls.append(body["model"])
        return EngineResult(status=200, body={"content": [{"type": "tool_use", "id": "http_tool", "name": "Read", "input": {}}],
            "stop_reason": "tool_use" if len(calls) == 1 else "end_turn"}, provider_id="synthetic-http", model="test", decision_reason="test")

    monkeypatch.setattr(gw, "handle", handle)

    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request(stream)
                first = await client.post("/v1/messages", json=body)
                assert first.status_code == 200, first.text
                body["messages"] += [{"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "http_tool", "content": "data"}]}]
                last = await client.post("/v1/messages", json=body)
                assert last.status_code == 200, last.text
                assert calls == ["agentos-target-cpa-luna", "agentos-target-cpa-luna"]
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def install_http_successor(native_app, monkeypatch):
    from orchestra.engine import EngineResult

    gw = native_app.state.gateway
    calls = []
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (True, "test"))
    original = gw.handle

    async def handle(protocol, body, *args, **kwargs):
        if body["model"] == "agentos-subordinate":
            return await original(protocol, body, *args, **kwargs)
        calls.append(body["model"])
        return EngineResult(status=200, body={"content": [{"type": "text", "text": "HTTP continuation"}],
            "stop_reason": "end_turn"}, provider_id="synthetic-http", model="test", decision_reason="test")

    monkeypatch.setattr(gw, "handle", handle)
    return calls


@pytest.mark.parametrize("mode", ["missing", "unconfigured"])
def test_native_executor_unavailable_falls_back_to_http(native_app, monkeypatch, tmp_path, mode):
    from dataclasses import replace

    gw = native_app.state.gateway
    if mode == "missing":
        gw.cfg.external_sub = replace(
            gw.cfg.external_sub, executable=str(tmp_path / "missing-seatmux"))
    else:
        gw.cfg.external_sub = None
    calls = install_http_successor(native_app, monkeypatch)

    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                response = await client.post("/v1/messages", json=request())
                assert response.status_code == 200, response.text
                assert calls == ["agentos-target-cpa-luna"]
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_native_spawn_permission_denial_does_not_fall_back(native_app, monkeypatch):
    gw = native_app.state.gateway

    async def denied(*args, **kwargs):
        raise PermissionError("Execution not authorized")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", denied)
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: pytest.fail("Permission denial must not switch targets"))

    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                response = await client.post("/v1/messages", json=request())
                assert response.status_code == 502, response.text
                assert response.json()["error"]["type"] == "native_start_failed"
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize(
    ("receipt", "error_code"),
    [
        ({"native_started": True, "error": {"code": "execution_failed", "message": "started"}},
         "execution_failed"),
        ({"error": {"code": "startup_unknown", "message": "unknown"}}, "startup_unknown"),
        ({"native_started": False, "error": {"code": "permission_denied", "message": "denied"}},
         "permission_denied"),
    ],
    ids=["native-started", "startup-unknown", "permission-denied"],
)
def test_prestart_non_replayable_failure_does_not_call_http(
    native_app, monkeypatch, receipt, error_code
):
    replace_native_worker(native_app, f'''#!/usr/bin/env python3
import json,sys
sys.stdin.readline()
print({json.dumps({"type": "error", **receipt}, ensure_ascii=False)!r}, flush=True)
sys.exit(1)
''')
    gw = native_app.state.gateway
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: pytest.fail("HTTP continuation admission must not be called"))

    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                response = await client.post("/v1/messages", json=request())
                assert response.status_code == 503, response.text
                assert response.json()["error"]["type"] == error_code
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_all_targets_unavailable_returns_no_target_available_and_cleans_session(native_app, monkeypatch):

    replace_native_worker(native_app, '''#!/usr/bin/env python3
import json,sys
sys.stdin.readline()
print(json.dumps({"type":"error","native_started":False,"error":{"code":"no_eligible_account","message":"zero"}}),flush=True)
sys.exit(1)
''')
    gw = native_app.state.gateway
    # Native target unavailable before start and HTTP continuation not admitted; neither implies quota exhaustion.
    monkeypatch.setattr("orchestra.external_sub.external_status", lambda *_: pytest.fail("Quota must not be read"))
    monkeypatch.setattr(gw.router, "message_admission", lambda *args: (False, "test unavailable"))

    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                response = await client.post("/v1/messages", json=request())
                assert response.status_code == 503, response.text
                assert response.json()["error"]["type"] == "no_target_available"
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_started_native_failure_is_not_replayed_on_http(native_app, monkeypatch):
    from orchestra.native_messages import NativeSession
    original = NativeSession.event

    async def event(session, deadline=None):
        if session.ready:
            return {"type": "error", "error": {"code": "execution_failed", "message": "Actual execution failed"}}
        return await original(session, deadline)

    monkeypatch.setattr(NativeSession, "event", event)
    monkeypatch.setattr(native_app.state.gateway.router, "select", lambda *a: pytest.fail("Cross-target replay forbidden"))

    async def check():
        gw = native_app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                response = await client.post("/v1/messages", json=request())
                assert response.status_code == 502
                assert response.json()["error"]["type"] == "execution_failed"
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_foreign_tool_result_never_starts_another_task(native_app):
    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                body["messages"].append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "foreign", "content": "secret"}]})
                result = await client.post("/v1/messages", json=body)
                assert result.status_code == 400, result.text
                assert not native_app.state.gateway.native_messages.sessions
        finally:
            await native_app.state.gateway.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("stream", [False, True])
def test_native_server_search_without_client_schema(native_app, monkeypatch, stream):
    from pathlib import Path

    from orchestra import native_messages

    Path(native_app.state.gateway.cfg.external_sub.executable).write_text('''#!/usr/bin/env python3
import sys,json
def emit(v): print(json.dumps(v),flush=True)
initial=json.loads(sys.stdin.readline())
assert initial["tools"][0]["input_schema"]["properties"]["query"]["type"]=="string"
emit({"type":"ready","account":"test-account"})
emit({"type":"tool","id":"search_call","name":"web_search","input":{"query":"public documentation"}})
result=json.loads(sys.stdin.readline())
assert result["id"]=="search_call"
assert "https://example.com/docs" in json.dumps(result)
emit({"type":"text","text":"Source: https://example.com/docs"})
emit({"type":"done","status":"success","protocol":"acp","auth_method":"oauth-personal","stop_reason":"end_turn","process_cleanup":"exited","native_exit_code":0})
''')
    calls = []

    async def search(query, definition):
        calls.append(query)
        return [{"type": "web_search_result", "url": "https://example.com/docs", "title": "Documentation"}]

    monkeypatch.setattr(native_messages, "search_web", search, raising=False)

    async def check():
        gw = native_app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request(stream)
                body["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 1}]
                response = await client.post("/v1/messages", json=body)
                assert response.status_code == 200, response.text
                assert calls == ["public documentation"]
                assert '"server_tool_use"' in response.text
                assert '"web_search_tool_result"' in response.text
                assert '"type": "tool_use"' not in response.text
                assert "https://example.com/docs" in response.text
                assert not gw.native_messages.sessions
                if not stream:
                    assert response.json()["stop_reason"] == "end_turn"
                    blocks = response.json()["content"]
                    assert blocks[1]["tool_use_id"] == blocks[0]["id"]
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_extra_foreign_result_is_not_silently_dropped(native_app):
    async def check():
        gw = native_app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                first = await client.post("/v1/messages", json=body)
                body["messages"] += [{"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_test", "content": "data"},
                        {"type": "tool_result", "tool_use_id": "foreign", "content": "wrong"}]}]
                result = await client.post("/v1/messages", json=body)
                assert result.status_code == 400, result.text
                assert result.json()["error"]["type"] == "invalid_tool_result"
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("bad_id", [[], {}, ["toolu_test"], {"id": "toolu_test"}, None, "", 1, True])
def test_invalid_result_id_can_be_corrected_without_replaying(native_app, bad_id):
    async def check():
        gw = native_app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                first = await client.post("/v1/messages", json=body)
                assert first.status_code == 200, first.text
                session = next(iter(gw.native_messages.sessions.values()))
                process = session.process
                result = {"type": "tool_result", "tool_use_id": bad_id, "content": "Actual content"}
                body["messages"] += [{"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [result]}]
                rejected = await client.post("/v1/messages", json=body)
                assert rejected.status_code == 400, rejected.text
                assert rejected.json()["error"]["type"] == "invalid_tool_result"
                assert next(iter(gw.native_messages.sessions.values())) is session
                assert session.pending == {"toolu_test"}
                assert session.process is process and process.returncode is None
                assert not session.lock.locked()
                result["tool_use_id"] = "toolu_test"
                corrected = await client.post("/v1/messages", json=body)
                assert corrected.status_code == 200, corrected.text
                assert corrected.json()["stop_reason"] == "end_turn"
                assert "Actual content" in json.dumps(corrected.json(), ensure_ascii=False)
                assert session.process is process and process.returncode is not None
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_changed_tool_choice_is_not_silently_ignored(native_app):
    async def check():
        gw = native_app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                first = await client.post("/v1/messages", json=body)
                body["messages"] += [{"role": "assistant", "content": first.json()["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_test", "content": "data"}]}]
                body["tool_choice"] = {"type": "none"}
                result = await client.post("/v1/messages", json=body)
                assert result.status_code == 400, result.text
                assert result.json()["error"]["type"] == "tool_choice_changed"
        finally:
            await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("search_fails", [False, True])
def test_search_limits_errors_and_cleanup(native_app, monkeypatch, search_fails):
    from pathlib import Path

    from orchestra import native_messages
    from orchestra.server_search import SearchError

    Path(native_app.state.gateway.cfg.external_sub.executable).write_text('''#!/usr/bin/env python3
import sys,json
def emit(v): print(json.dumps(v),flush=True)
json.loads(sys.stdin.readline())
emit({"type":"ready","account":"test-account"})
for i in range(2):
 emit({"type":"tool","id":"s"+str(i),"name":"web_search","input":{"query":"public docs"}})
 result=json.loads(sys.stdin.readline())
 assert result["id"]=="s"+str(i)
 if i==1: assert result["is_error"] and "max_uses_exceeded" in result["content"][0]["text"]
emit({"type":"text","text":"finished"})
emit({"type":"done","status":"success","protocol":"acp","auth_method":"oauth-personal","stop_reason":"end_turn","process_cleanup":"exited","native_exit_code":0})
''')
    calls = []

    async def search(query, definition):
        calls.append(query)
        if search_fails:
            raise SearchError("HTTP 429 test failure")
        return []

    monkeypatch.setattr(native_messages, "search_web", search)

    async def check():
        gw = native_app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                body = request()
                body["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 1}]
                response = await client.post("/v1/messages", json=body)
                assert response.status_code == 200, response.text
                assert calls == ["public docs"]
                results = [b for b in response.json()["content"] if b["type"] == "web_search_tool_result"]
                assert results[-1]["content"]["error_code"] == "max_uses_exceeded"
                if search_fails:
                    assert results[0]["content"]["error_code"] == "unavailable"
                else:
                    assert results[0]["content"] == []
                assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_close_search_stream_releases_waiting_process(native_app):
    from pathlib import Path

    Path(native_app.state.gateway.cfg.external_sub.executable).write_text('''#!/usr/bin/env python3
import sys,json
def emit(v): print(json.dumps(v),flush=True)
json.loads(sys.stdin.readline())
emit({"type":"ready","account":"test-account"})
emit({"type":"tool","id":"s","name":"web_search","input":{"query":"public docs"}})
sys.stdin.readline()
''')

    async def check():
        gw = native_app.state.gateway
        try:
            body = request(True)
            body["tools"] = [{"type": "web_search_20250305", "name": "web_search"}]
            result = await gw.handle("anthropic", body)
            session = next(iter(gw.native_messages.sessions.values()))
            async for chunk in result.stream:
                if b"server_tool_use" in chunk:
                    break
            await result.stream.aclose()
            assert not gw.native_messages.sessions
            assert session.process.returncode is not None
            assert not session.lock.locked()
        finally:
            await gw.aclose()
    asyncio.run(check())
