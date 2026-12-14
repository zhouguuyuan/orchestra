"""Empty native-protocol SSE response tests.

Verify with or without translation:
1. Empty native Anthropic/OpenAI streams must not count as HTTP 200 success;
   release reservations, record 502 server_error and raise empty_stream for retry/error handling.
2. Without an alternate leg, return 502 GatewayError with no open reservations.
3. An empty first leg can retry onto a healthy second leg before output, attributing only the healthy leg.
4. Translated empty streams retain existing HTTP 502 behavior.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import yaml

from orchestra.config import GatewayConfig
from orchestra.engine import Gateway, GatewayError


class EmptyAsyncByteStream(httpx.AsyncByteStream):
    """Empty asynchronous byte stream: upstream establishes HTTP 200 then ends without events."""

    async def __aiter__(self):
        if False:
            yield b""


ANTHROPIC_SSE_STREAM = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","content":[],"model":"m-test","usage":{"input_tokens":5,"output_tokens":0}}}\n\n'
    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n'
    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)

OPENAI_SSE_STREAM = (
    b'data: {"id":"c1","object":"chat.completion.chunk","model":"m-test",'
    b'"choices":[{"index":0,"delta":{"role":"assistant","content":"hello"},"finish_reason":null}]}\n\n'
    b'data: {"id":"c1","object":"chat.completion.chunk","model":"m-test",'
    b'"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
    b'"usage":{"prompt_tokens":5,"completion_tokens":1,"total_tokens":6}}\n\n'
    b"data: [DONE]\n\n"
)


def _anthropic_body(stream: bool = True) -> dict:
    return {
        "model": "model-alias",
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream,
    }


def _openai_body(stream: bool = True) -> dict:
    return {
        "model": "model-alias",
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream,
    }


def _write_single_cfg(
    tmp_path: Path,
    adapter: str,
    *,
    translate: bool = False,
) -> GatewayConfig:
    provider = {
        "adapter": adapter,
        "base_url": "http://up.test",
        "api_key_env": "TEST_KEY",
        "cache_domain": "test",
        "billing": "payg",
        "tier": 1,
        "models": {"m-test": {}},
    }
    if translate:
        provider["translate"] = True
    raw = {
        "providers": {"p1": provider},
        "model_aliases": {"model-alias": ["p1/m-test"]},
    }
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return GatewayConfig.load(path)


def _write_dual_cfg(
    tmp_path: Path,
    adapter: str,
) -> GatewayConfig:
    raw = {
        "providers": {
            "p_empty": {
                "adapter": adapter,
                "base_url": "http://empty.test",
                "api_key_env": "TEST_KEY",
                "cache_domain": "test",
                "billing": "payg",
                "tier": 1,
                "models": {"m-test": {}},
            },
            "p_healthy": {
                "adapter": adapter,
                "base_url": "http://healthy.test",
                "api_key_env": "TEST_KEY",
                "cache_domain": "test",
                "billing": "payg",
                "tier": 1,
                "models": {"m-test": {}},
            },
        },
        "model_aliases": {
            "model-alias": ["p_empty/m-test", "p_healthy/m-test"],
        },
    }
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return GatewayConfig.load(path)


@pytest.mark.parametrize("stream_payload", [b"", EmptyAsyncByteStream()])
def test_native_anthropic_empty_stream_fails_and_releases_reservation(
    tmp_path, monkeypatch, stream_payload
):
    monkeypatch.setenv("TEST_KEY", "sk-test")

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(stream_payload, bytes):
            return httpx.Response(
                200,
                content=stream_payload,
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            stream=stream_payload,
            headers={"content-type": "text/event-stream"},
        )

    cfg = _write_single_cfg(tmp_path, adapter="anthropic")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gw = Gateway(cfg, tmp_path / "ledger.db", client=client)
    gw.max_attempts = 1

    async def go():
        await gw.handle("anthropic", _anthropic_body(stream=True), {"x-session-id": "s1"})

    with pytest.raises(GatewayError) as exc_info:
        asyncio.run(go())

    assert exc_info.value.status == 502
    assert exc_info.value.code == "server_error"
    assert "empty_stream" in exc_info.value.message
    # Core contract: release every reservation.
    assert gw.ledger.stats()["open_reservations"] == 0
    # Request records must show 502 server_error, never 200 ok.
    assert len(gw.records) == 1
    assert gw.records[0].status == 502
    assert gw.records[0].error_class == "server_error"


@pytest.mark.parametrize("stream_payload", [b"", EmptyAsyncByteStream()])
def test_native_openai_empty_stream_fails_and_releases_reservation(
    tmp_path, monkeypatch, stream_payload
):
    monkeypatch.setenv("TEST_KEY", "sk-test")

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(stream_payload, bytes):
            return httpx.Response(
                200,
                content=stream_payload,
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            stream=stream_payload,
            headers={"content-type": "text/event-stream"},
        )

    cfg = _write_single_cfg(tmp_path, adapter="openai_compatible")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gw = Gateway(cfg, tmp_path / "ledger.db", client=client)
    gw.max_attempts = 1

    async def go():
        await gw.handle("openai", _openai_body(stream=True), {"x-session-id": "s2"})

    with pytest.raises(GatewayError) as exc_info:
        asyncio.run(go())

    assert exc_info.value.status == 502
    assert exc_info.value.code == "server_error"
    assert "empty_stream" in exc_info.value.message
    assert gw.ledger.stats()["open_reservations"] == 0
    assert len(gw.records) == 1
    assert gw.records[0].status == 502
    assert gw.records[0].error_class == "server_error"


@pytest.mark.parametrize("protocol,adapter,req_body,healthy_sse", [
    ("anthropic", "anthropic", _anthropic_body(stream=True), ANTHROPIC_SSE_STREAM),
    ("openai", "openai_compatible", _openai_body(stream=True), OPENAI_SSE_STREAM),
])
def test_empty_native_stream_fails_over_to_healthy_leg(
    tmp_path, monkeypatch, protocol, adapter, req_body, healthy_sse
):
    monkeypatch.setenv("TEST_KEY", "sk-test")

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "empty.test":
            return httpx.Response(
                200,
                stream=EmptyAsyncByteStream(),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            content=healthy_sse,
            headers={"content-type": "text/event-stream"},
        )

    cfg = _write_dual_cfg(tmp_path, adapter=adapter)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gw = Gateway(cfg, tmp_path / "ledger.db", client=client)
    gw.retry_backoff_s = 0.0

    async def go():
        result = await gw.handle(protocol, req_body, {"x-session-id": "s3"})
        chunks = []
        async for chunk in result.stream:
            chunks.append(chunk)
        return result, b"".join(chunks)

    result, wire = asyncio.run(go())

    assert calls == ["empty.test", "healthy.test"]
    assert result.provider_id == "p_healthy"
    assert b"hello" in wire
    # All reservations released/settled without hanging entries.
    assert gw.ledger.stats()["open_reservations"] == 0

    # Audit/attribution: first leg 502, second 200; attribute only the healthy leg.
    records = list(gw.records)
    assert len(records) == 2
    assert records[0].provider == "p_empty"
    assert records[0].status == 502
    assert records[0].error_class == "server_error"
    assert records[0].amount == 0.0

    assert records[1].provider == "p_healthy"
    assert records[1].status == 200
    assert records[1].error_class == "ok"


def test_translated_empty_stream_preserves_existing_behavior(tmp_path, monkeypatch):
    """Translated empty streams retain HTTP 502 and reservation release."""
    monkeypatch.setenv("TEST_KEY", "sk-test")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=EmptyAsyncByteStream(),
            headers={"content-type": "text/event-stream"},
        )

    cfg = _write_single_cfg(tmp_path, adapter="openai_compatible", translate=True)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gw = Gateway(cfg, tmp_path / "ledger.db", client=client)
    gw.max_attempts = 1

    async def go():
        await gw.handle("anthropic", _anthropic_body(stream=True), {"x-session-id": "s4"})

    with pytest.raises(GatewayError) as exc_info:
        asyncio.run(go())

    assert exc_info.value.status == 502
    assert exc_info.value.code == "server_error"
    assert "empty_stream" in exc_info.value.message
    assert gw.ledger.stats()["open_reservations"] == 0
    assert len(gw.records) == 1
    assert gw.records[0].status == 502
    assert gw.records[0].error_class == "server_error"
