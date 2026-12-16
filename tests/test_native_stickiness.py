"""完整原生池跨回合保留健康后继；不访问真实模型或凭据。"""
import asyncio
import copy
import json
import time

import httpx
import pytest
import yaml

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.router.affinity import scope_key
from test_claude_bridge import body, client_for, install_backup, make_app


async def extended_pool(tmp_path, monkeypatch, *, native=False):
    app = make_app(tmp_path, monkeypatch, mode="quota")
    await app.state.gateway.aclose()
    path = tmp_path / "providers.yaml"
    data = yaml.safe_load(path.read_text())
    if native:
        target = copy.deepcopy(data["execution_targets"]["official"])
        data["execution_targets"]["official-two"] = target
        data["model_pools"]["agentos-superior"] = ["official", "official-two", "backup"]
    else:
        data["providers"]["api-two"] = copy.deepcopy(data["providers"]["api"])
        data["providers"]["api-two"]["cache_domain"] = "synthetic-two"
        target = copy.deepcopy(data["execution_targets"]["backup"])
        target.update(provider="api-two", gateway="api-two", account={"mode": "configured", "ref": "api-two"})
        data["execution_targets"]["backup-two"] = target
        data["model_pools"]["agentos-superior"].append("backup-two")
    path.write_text(yaml.safe_dump(data))
    return create_app(GatewayConfig.load(path), tmp_path / "ledger.sqlite3")


@pytest.mark.parametrize("identity", ["header", "metadata", "prefix"])
@pytest.mark.parametrize("stream", [False, True])
def test_http_successor_stays_after_native_recovers(tmp_path, monkeypatch, identity, stream):
    async def check():
        app = make_app(tmp_path, monkeypatch, mode="quota")
        gw = app.state.gateway
        calls = []

        def response(request):
            payload = json.loads(request.content)
            calls.append(payload)
            reply = {"id": "msg_backup", "type": "message", "role": "assistant",
                     "model": "backup", "content": [{"type": "text", "text": "后继回复"}],
                     "stop_reason": "end_turn", "usage": {"input_tokens": 4, "output_tokens": 3}}
            if not payload.get("stream"):
                return httpx.Response(200, json=reply)
            events = [{"type": "message_start", "message": {**reply, "content": [], "stop_reason": None}},
                      {"type": "content_block_start", "index": 0,
                       "content_block": {"type": "text", "text": ""}},
                      {"type": "content_block_delta", "index": 0,
                       "delta": {"type": "text_delta", "text": "后继回复"}},
                      {"type": "content_block_stop", "index": 0},
                      {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": reply["usage"]},
                      {"type": "message_stop"}]
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content="".join("data: " + json.dumps(event) + "\n\n" for event in events).encode())

        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(response))
        request = body(stream)
        headers = {}
        if identity == "header":
            headers["x-session-id"] = "sticky-conversation"
        elif identity == "metadata":
            request["metadata"] = {"user_id": "sticky-conversation"}
        try:
            async with client_for(app) as client:
                first = await client.post("/v1/messages", json=request, headers=headers)
                assert first.status_code == 200, first.text
                assert first.headers["x-gateway-provider"] == "api"
                assert not gw.native_messages.sessions
                gw.native_messages.cooldowns["official"] = time.time() - 1
                monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
                (tmp_path / "request.json").unlink()
                # 下一用户回合及工具目录/system 变化不能重置路由身份。
                request["messages"] += [{"role": "assistant", "content": "后继回复"},
                                        {"role": "user", "content": "继续"}]
                request["system"] = "更新后的系统提醒"
                request["tools"] = []
                for _ in range(2):
                    response = await client.post("/v1/messages", json=request, headers=headers)
                    assert response.status_code == 200, response.text
                    assert response.headers["x-gateway-provider"] == "api"
                assert len(calls) == 3
                assert not (tmp_path / "request.json").exists(), "一档恢复不能抢回健康会话"
                # 新会话仍按池首位选择，不能将二档升级成全局首选。
                fresh = body()
                fresh["metadata"] = {"user_id": "different-conversation"}
                response = await client.post("/v1/messages", json=fresh)
                assert response.headers["x-gateway-provider"] == "claude-official"
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_interrupted_successor_recovers_with_one_new_message(tmp_path, monkeypatch, caplog):
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"message_start","message":{}}\n\n'
            yield b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"partial"}}\n\n'
            raise httpx.RemoteProtocolError("incomplete chunked read")

    async def check():
        app = make_app(tmp_path, monkeypatch)
        gw = app.state.gateway
        gw.native_messages.cooldowns["official"] = time.time() + 3600
        gw.breaker.failure_threshold = 1
        calls = []

        async def upstream(request):
            calls.append(json.loads(request.content))
            if len(calls) == 1:
                return httpx.Response(200, stream=BrokenStream())
            assert len(calls) == 2 and gw.breaker.probe_held("api")
            busy = await client.post("/v1/messages", json=body(), headers={"x-session-id": "other"})
            assert busy.status_code == 503
            return httpx.Response(200, content=b'data: {"type":"message_stop"}\n\n')

        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        try:
            async with client_for(app) as client:
                interrupted = await client.post("/v1/messages", json=body(True))
                assert "partial" in interrupted.text and "not replayed" in interrupted.text
                assert "message_stop" not in interrupted.text and len(calls) == 1
                blocked = await client.post("/v1/messages", json=body())
                assert blocked.status_code == 503 and len(calls) == 1
                after = time.time() + gw.breaker.cooldown_s + 1
                monkeypatch.setattr(time, "time", lambda: after)
                spec = gw.cfg.providers["api"]
                assert not gw.router.task_admission(spec, spec.models["backup"])[0]
                assert gw.breaker.can_probe("api")
                fresh = body(True)
                fresh["messages"] = [{"role": "user", "content": "新的回合"}]
                recovered = await client.post("/v1/messages", json=fresh)
                assert recovered.status_code == 200, recovered.text
                assert "message_stop" in recovered.text and calls[1]["messages"] == fresh["messages"]
                assert len(calls) == 2 and gw.breaker.state("api") == "closed"
                assert not gw.native_messages.sessions
                assert "native_pool_unavailable" in caplog.text and "native_cooldown" in caplog.text
                assert "status=cooldown" in caplog.text and "Breaker half_open" in caplog.text
                assert "新的回合" not in caplog.text
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_http_degraded_binding_does_not_recover_earlier_member(tmp_path, monkeypatch):
    async def check():
        app = await extended_pool(tmp_path, monkeypatch)
        gw = app.state.gateway
        calls = install_backup(app)
        headers = {"x-session-id": "degraded-conversation"}
        gw.native_messages.cooldowns["official"] = time.time() + 3600
        spec = gw.cfg.providers["api-two"]
        binding = gw.affinity.bind(scope_key(headers["x-session-id"], "agentos-superior"),
                                   spec.id, spec.cache_domain, "backup", time.time() - 7200,
                                   degraded=True)
        try:
            async with client_for(app) as client:
                response = await client.post("/v1/messages", json=body(), headers=headers)
                assert response.status_code == 200, response.text
                assert response.headers["x-gateway-provider"] == "api-two"
                assert len(calls) == 1
                assert binding.last_recovery_check_at is None
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_native_successor_stays_across_completed_turns(tmp_path, monkeypatch):
    async def check():
        app = await extended_pool(tmp_path, monkeypatch, native=True)
        gw = app.state.gateway
        gw.native_messages.cooldowns["official"] = time.time() + 3600
        monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
        try:
            async with client_for(app) as client:
                headers = {"x-session-id": "native-conversation"}
                first = await client.post("/v1/messages", json=body(), headers=headers)
                assert first.status_code == 200, first.text
                assert first.headers["x-gateway-reason"].endswith("official-two")
                assert not gw.native_messages.sessions
                gw.native_messages.cooldowns.clear()
                second = await client.post("/v1/messages", json=body(), headers=headers)
                assert second.status_code == 200, second.text
                assert second.headers["x-gateway-reason"].endswith("official-two")
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_sticky_http_still_fails_over_when_disabled(tmp_path, monkeypatch):
    async def check():
        app = await extended_pool(tmp_path, monkeypatch)
        gw = app.state.gateway
        install_backup(app)
        headers = {"x-session-id": "disabled-conversation"}
        try:
            async with client_for(app) as client:
                first = await client.post("/v1/messages", json=body(), headers=headers)
                assert first.headers["x-gateway-provider"] == "api"
                gw.ledger.set_provider_disabled("api", True)
                second = await client.post("/v1/messages", json=body(), headers=headers)
                assert second.status_code == 200, second.text
                assert second.headers["x-gateway-provider"] == "api-two"
                gw.ledger.set_provider_disabled("api", False)
                gw.native_messages.cooldowns.clear()
                monkeypatch.setenv("BRIDGE_TEST_MODE", "text")
                third = await client.post("/v1/messages", json=body(), headers=headers)
                assert third.status_code == 200, third.text
                assert third.headers["x-gateway-provider"] == "api-two"
        finally:
            await gw.aclose()
    asyncio.run(check())
