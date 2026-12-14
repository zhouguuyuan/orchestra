"""Identical cache usage must settle with the same units across passthrough/IR and streaming/non-streaming."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.core.protocols import codec_for
from orchestra.core.usage import to_ledger
from orchestra.engine import Gateway
from orchestra.providers.base import StreamUsageAccumulator
from orchestra.providers.openai_compat import OpenAICompatAdapter
from orchestra.types import MeterSpec, ModelSpec, ProviderSpec, Usage


_FIELDS = [
    pytest.param({"prompt_cache_hit_tokens": 40}, 40, id="compatible"),
    pytest.param({"prompt_tokens_details": {"cached_tokens": 40}}, 40, id="standard"),
    pytest.param({"prompt_cache_hit_tokens": 40,
                  "prompt_tokens_details": {"cached_tokens": 20}}, 40, id="compatible-priority"),
    pytest.param({"prompt_cache_hit_tokens": 0,
                  "prompt_tokens_details": {"cached_tokens": 20}}, 20, id="existing-zero-fallback"),
]


def _spec():
    return ProviderSpec(id="p", adapter="openai_compatible", base_url="http://upstream.invalid",
                        api_key_env="GW_CACHE_ACCOUNTING_TEST_KEY", cache_domain="synthetic",
                        billing="payg", translate=True, models={"m": ModelSpec(name="m")},
                        meter=MeterSpec(input=1, output=2, cache_read=0.1))


def _response(usage):
    return {"id": "synthetic", "object": "chat.completion", "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                         "finish_reason": "stop"}], "usage": usage}


@pytest.mark.parametrize("fields,cached", _FIELDS)
def test_adapter_stream_and_ir_match_nonstream_usage(fields, cached):
    raw = {"prompt_tokens": 100, "completion_tokens": 5, **fields}
    adapter = OpenAICompatAdapter(_spec(), "synthetic-key")
    expected = Usage(input_tokens=100 - cached, output_tokens=5, cache_read_tokens=cached)
    assert adapter.parse_usage(_response(raw)) == expected
    acc = StreamUsageAccumulator(adapter)
    for _ in range(2):
        acc.add(json.dumps({"choices": [], "usage": raw}))
    acc.add("[DONE]")
    assert acc.usage == expected, "Repeated cumulative cache usage must neither add twice nor disappear"
    codec = codec_for("openai")
    assert to_ledger(codec.read_response(_response(raw)).usage) == expected
    usage_events = [event for event in codec.decode_sse(json.dumps({"choices": [], "usage": raw}))
                    if event.kind == "usage"]
    assert len(usage_events) == 1
    assert to_ledger(usage_events[0].usage) == expected


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fields", [{"prompt_cache_hit_tokens": 40},
                                    {"prompt_tokens_details": {"cached_tokens": 40}}],
                         ids=["compatible", "standard"])
def test_gateway_settles_same_weighted_amount_for_all_paths(tmp_path, monkeypatch, protocol, stream, fields):
    monkeypatch.setenv("GW_CACHE_ACCOUNTING_TEST_KEY", "synthetic-key")
    spec = _spec()
    cfg = GatewayConfig(providers={"p": spec}, aliases={"test": AliasSpec("test", (("p", "m"),))})
    usage = {"prompt_tokens": 100, "completion_tokens": 5, **fields}
    frames = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in [
        {"id": "synthetic", "model": "m", "choices": [
            {"index": 0, "delta": {"role": "assistant", "content": "hello"}, "finish_reason": None}]},
        {"id": "synthetic", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": usage},
    ]) + b"data: [DONE]\n\n"
    calls = []

    def handler(request):
        calls.append(request)
        if stream:
            return httpx.Response(200, content=frames, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=_response(usage))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(cfg, tmp_path / "ledger.db", client=client)
            try:
                result = await gateway.handle(protocol, {"model": "test", "max_tokens": 16,
                    "messages": [{"role": "user", "content": "hi"}], "stream": stream},
                    {"x-session-id": "synthetic"})
                assert result.status == 200
                if stream:
                    wire = b"".join([chunk async for chunk in result.stream])
                    assert b"hello" in wire
                    if protocol == "openai":
                        assert wire == frames, "Passthrough must not rewrite upstream bytes to correct accounting"
                record = gateway.records[-1]
                assert record.usage["input_tokens"] == 60
                assert record.usage["cache_read_tokens"] == 40
                assert record.usage["output_tokens"] == 5
                assert record.amount == pytest.approx(74)  # 60×1 + 40×0.1 + 5×2
                assert gateway.ledger.usage(spec.ledger_key, 0, time.time() + 1) == pytest.approx(74)
                assert gateway.ledger.stats() == {"charges": 1, "open_reservations": 0}
            finally:
                await gateway.aclose()
                gateway.events.close()
                gateway.ledger.close()
        assert len(calls) == 1

    asyncio.run(run())
