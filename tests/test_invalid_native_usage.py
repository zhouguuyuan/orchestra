"""Invalid native counters must neither damage a valid response nor masquerade as measured zero usage."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.engine import Gateway
from orchestra.providers import build as build_adapter
from orchestra.providers.base import StreamUsageAccumulator
from orchestra.types import ModelSpec, ProviderSpec


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, wire):
        self.wire = wire
        self.closed = False

    async def __aiter__(self):
        for index in range(0, len(self.wire), 23):
            yield self.wire[index:index + 23]

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("protocol,adapter", [("openai", "openai_compatible"), ("anthropic", "anthropic")])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bad", ["Infinity", {"invalid": "counter"}, "not-a-number", -1, 0.5, True, False, "-1"])
def test_invalid_usage_keeps_response_and_records_unknown(tmp_path, monkeypatch, protocol, adapter, stream, bad):
    monkeypatch.setenv("GW_INVALID_USAGE_TEST_KEY", "synthetic-key")
    spec = ProviderSpec(id="p", adapter=adapter, base_url="http://upstream.invalid",
                        api_key_env="GW_INVALID_USAGE_TEST_KEY", cache_domain="synthetic",
                        billing="payg", models={"m": ModelSpec(name="m")})
    cfg = GatewayConfig(providers={"p": spec}, aliases={"test": AliasSpec("test", (("p", "m"),))})
    if protocol == "openai":
        usage = {"prompt_tokens": 10, "completion_tokens": 1, "prompt_cache_hit_tokens": bad}
        reply = {"id": "synthetic", "choices": [{"message": {"role": "assistant", "content": "hello"},
                  "finish_reason": "stop"}], "usage": usage}
        events = [{"choices": [{"delta": {"content": "hello"}}]}, {"choices": [], "usage": usage}]
        wire = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
        wire += b"data: [DONE]\n\n"
    else:
        usage = {"input_tokens": 10, "output_tokens": bad}
        reply = {"id": "synthetic", "type": "message", "role": "assistant",
                 "content": [{"type": "text", "text": "hello"}], "stop_reason": "end_turn", "usage": usage}
        events = [{"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
                  {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello"}},
                  {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage},
                  {"type": "message_stop"}]
        wire = b"".join(b"event: " + event["type"].encode() + b"\ndata: " + json.dumps(event).encode()
                        + b"\n\n" for event in events)
    calls = []
    source = _Chunks(wire)

    def handler(request):
        calls.append(request)
        return (httpx.Response(200, stream=source, headers={"content-type": "text/event-stream"})
                if stream else httpx.Response(200, content=json.dumps(reply).encode(),
                                               headers={"content-type": "application/json"}))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(cfg, tmp_path / "ledger.db", client=client, max_attempts=1)
            try:
                body = {"model": "test", "max_tokens": 16, "stream": stream,
                        "messages": [{"role": "user", "content": "hi"}]}
                estimate = gateway.inspect(body, protocol)[1]
                result = await gateway.handle(protocol, body, {})
                assert result.status == 200
                if stream:
                    assert b"".join([chunk async for chunk in result.stream]) == wire
                    assert source.closed
                else:
                    assert result.body == reply
                row = gateway.ledger.request_records(limit=1)[0]["payload"]
                assert row["usage"] is None and row["usage_known"] is False
                assert row["amount"] == pytest.approx(estimate)
                assert gateway.ledger.usage("p", 0, time.time() + 1) == pytest.approx(estimate)
                assert gateway.ledger.stats() == {"charges": 1, "open_reservations": 0}
                assert not gateway.stats()["active"]
            finally:
                await gateway.aclose()
                gateway.events.close()
                gateway.ledger.close()
        assert len(calls) == 1, "Invalid usage must not replay valid generation across requests"

    asyncio.run(run())


@pytest.mark.parametrize("adapter", ["openai_compatible", "anthropic"])
@pytest.mark.parametrize("bad", [float("inf"), float("nan"), "not-a-number", {"invalid": 1}])
def test_invalid_stream_count_cannot_become_partial_known_usage(adapter, bad):
    spec = ProviderSpec(id="p", adapter=adapter, base_url="http://unused.invalid",
                        api_key_env="KEY", cache_domain="synthetic")
    collector = StreamUsageAccumulator(build_adapter(spec, "synthetic-key"))
    if adapter == "anthropic":
        valid = {"type": "message_delta", "usage": {"input_tokens": 10, "output_tokens": 2}}
        invalid = {"type": "message_delta", "usage": {"input_tokens": 10, "output_tokens": bad}}
    else:
        valid = {"usage": {"prompt_tokens": 10, "completion_tokens": 2}}
        invalid = {"usage": {"prompt_tokens": 10, "prompt_cache_hit_tokens": bad}}
    collector.add(json.dumps(valid))
    assert collector.usage is not None
    collector.add(json.dumps(invalid))
    collector.add(json.dumps(valid))
    collector.add("[DONE]")
    assert collector.usage is None, "Partial counters before or after error frames must not be represented as complete usage"
