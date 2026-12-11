"""测试原生搜索能力（web_search_*）准入与路由。

验证契约：
1. 参数化两种 typed web_search 版本（web_search_20250305, web_search_20260209）：
   调用 handle 应 400 unsupported_server_tool，且 MockTransport 调用次数 0、active 空、冻结 0；
2. 普通自定义 function 名为 web_search 不误判为原生搜索能力，正常 MockTransport 成功；
3. 两个候选仅第二个声明 web_search 时，路由只能到第二个；
4. HTTP /v1/messages 验证返回明确的 400 JSON 错误，且不是上游 refusal。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
import yaml

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.engine import Gateway, GatewayError
from tests.test_empty_native_stream import _anthropic_body


ANTHROPIC_SUCCESS_BODY = {
    "id": "msg_ok",
    "type": "message",
    "role": "assistant",
    "content": [{"type": "text", "text": "ok"}],
    "model": "m-test",
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 10, "output_tokens": 5},
}


def _write_single_search_cfg(
    tmp_path: Path,
    adapter: str = "anthropic",
    caps: list[str] | None = None,
) -> GatewayConfig:
    provider = {
        "adapter": adapter,
        "base_url": "http://up.test",
        "api_key_env": "TEST_KEY",
        "cache_domain": "test",
        "billing": "payg",
        "tier": 1,
        "models": {
            "m-test": {
                "capabilities": caps if caps is not None else ["tool_calling"],
            }
        },
    }
    raw = {
        "providers": {"p1": provider},
        "model_aliases": {"model-alias": ["p1/m-test"]},
    }
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return GatewayConfig.load(path)


def _write_dual_search_cfg(tmp_path: Path) -> GatewayConfig:
    raw = {
        "providers": {
            "p1": {
                "adapter": "anthropic",
                "base_url": "http://p1.test",
                "api_key_env": "TEST_KEY",
                "cache_domain": "test1",
                "billing": "payg",
                "tier": 1,
                "models": {
                    "m1": {
                        "capabilities": ["tool_calling"],
                    }
                },
            },
            "p2": {
                "adapter": "anthropic",
                "base_url": "http://p2.test",
                "api_key_env": "TEST_KEY",
                "cache_domain": "test2",
                "billing": "payg",
                "tier": 1,
                "models": {
                    "m2": {
                        "capabilities": ["tool_calling", "web_search"],
                    }
                },
            },
        },
        "model_aliases": {
            "model-alias": ["p1/m1", "p2/m2"],
        },
    }
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return GatewayConfig.load(path)


@pytest.mark.parametrize(
    "web_search_type",
    ["web_search_20250305", "web_search_20260209"],
)
def test_unsupported_server_tool_parameterized(tmp_path, monkeypatch, web_search_type):
    monkeypatch.setenv("TEST_KEY", "sk-test")
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(200, json=ANTHROPIC_SUCCESS_BODY)

    cfg = _write_single_search_cfg(tmp_path, adapter="anthropic")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gw = Gateway(cfg, tmp_path / "ledger.db", client=client)

    body = _anthropic_body(stream=False)
    body["tools"] = [{"type": web_search_type, "name": "web_search"}]

    async def go():
        await gw.handle("anthropic", body, {"x-session-id": "s1"})

    with pytest.raises(GatewayError) as exc_info:
        asyncio.run(go())

    assert exc_info.value.status == 400
    assert exc_info.value.code == "unsupported_server_tool"
    assert "当前模型别名没有声明 web_search 原生搜索能力" in exc_info.value.message
    # 核心契约：MockTransport 调用次数 0
    assert call_count == 0
    # active 状态为空
    assert len(gw._active_calls) == 0
    assert gw.stats()["active"] == []
    # 预占与冻结为 0
    assert gw.ledger.stats()["open_reservations"] == 0
    for st in gw.breaker.health().values():
        assert st["reopen_in_s"] == 0.0


@pytest.mark.parametrize(
    "custom_tool",
    [
        {"name": "web_search", "description": "Custom web search function", "input_schema": {"type": "object"}},
        {"type": "function", "function": {"name": "web_search", "description": "Custom function"}},
    ],
)
def test_custom_function_named_web_search_not_misidentified(tmp_path, monkeypatch, custom_tool):
    monkeypatch.setenv("TEST_KEY", "sk-test")
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(200, json=ANTHROPIC_SUCCESS_BODY)

    body = _anthropic_body(stream=False)
    body["tools"] = [custom_tool]

    # inspect 检验：必须包含 tool_calling，绝不能误判为 web_search
    caps, _ = Gateway.inspect(body, "anthropic")
    assert "tool_calling" in caps
    assert "web_search" not in caps

    cfg = _write_single_search_cfg(tmp_path, adapter="anthropic")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gw = Gateway(cfg, tmp_path / "ledger.db", client=client)

    async def go():
        return await gw.handle("anthropic", body, {"x-session-id": "s2"})

    result = asyncio.run(go())
    assert result.status == 200
    assert call_count == 1
    assert result.body == ANTHROPIC_SUCCESS_BODY


def test_routing_to_candidate_with_web_search_capability(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_KEY", "sk-test")
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, json=ANTHROPIC_SUCCESS_BODY)

    cfg = _write_dual_search_cfg(tmp_path)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gw = Gateway(cfg, tmp_path / "ledger.db", client=client)

    body = _anthropic_body(stream=False)
    body["tools"] = [{"type": "web_search_20250305", "name": "web_search"}]

    async def go():
        return await gw.handle("anthropic", body, {"x-session-id": "s3"})

    result = asyncio.run(go())
    assert result.status == 200
    # 必须路由到声明了 web_search 的 p2 / m2
    assert result.provider_id == "p2"
    assert result.model == "m2"
    assert len(requested_urls) == 1
    assert "http://p2.test" in requested_urls[0]


def test_http_endpoint_returns_400_error_not_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_KEY", "sk-test")
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(200, json=ANTHROPIC_SUCCESS_BODY)

    cfg = _write_single_search_cfg(tmp_path, adapter="anthropic")
    app = create_app(cfg, tmp_path / "ledger.db")
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app.state.gateway._clients[None] = mock_client

    body = _anthropic_body(stream=False)
    body["tools"] = [{"type": "web_search_20250305", "name": "web_search"}]

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            return await client.post("/v1/messages", json=body)

    resp = asyncio.run(go())
    assert resp.status_code == 400
    assert call_count == 0

    payload = resp.json()
    # 明确验证是 400 诊断错误，不是来自上游的 refusal 回复
    assert payload.get("type") == "error"
    error = payload.get("error", {})
    assert error.get("type") == "unsupported_server_tool"
    assert "当前模型别名没有声明 web_search 原生搜索能力" in error.get("message", "")
    assert "refusal" not in payload
    assert "content" not in payload
