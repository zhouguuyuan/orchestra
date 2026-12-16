"""Retain bodies on cross-protocol usage errors; billing is Unknown, not partially measured."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from orchestra.config import AliasSpec, GatewayConfig
from orchestra.core.ir import Collector
from orchestra.core.protocols.anthropic import AnthropicCodec
from orchestra.core.protocols.openai import OpenAICodec
from orchestra.core.stream import SSESplitter
from orchestra.engine import Gateway
from orchestra.types import ModelSpec, ProviderSpec


class Chunks(httpx.AsyncByteStream):
    def __init__(self, wire):
        self.wire = wire
        self.closed = False

    async def __aiter__(self):
        for offset in range(0, len(self.wire), 23):
            yield self.wire[offset:offset + 23]

    async def aclose(self):
        self.closed = True


def _source(protocol, bad):
    if protocol == "openai":
        usage = {"prompt_tokens": 10, "completion_tokens": 1, "prompt_cache_hit_tokens": bad}
        reply = {"id": "synthetic", "choices": [{"message": {"role": "assistant", "content": "hello"},
                 "finish_reason": "stop"}], "usage": usage}
        events = [{"choices": [{"delta": {"content": "hello"}}]}, {"choices": [], "usage": usage}]
        wire = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
        return reply, wire + b"data: [DONE]\n\n"
    usage = {"input_tokens": 10, "output_tokens": bad}
    reply = {"id": "synthetic", "type": "message", "role": "assistant",
             "content": [{"type": "text", "text": "hello"}], "stop_reason": "end_turn", "usage": usage}
    events = [{"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
              {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello"}},
              {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage},
              {"type": "message_stop"}]
    wire = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
    return reply, wire


@pytest.mark.parametrize("outbound,adapter", [("openai", "openai_compatible"), ("anthropic", "anthropic")])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bad", ["Infinity", {"invalid": "counter"}, "not-a-number", -1, 0.5, True, False, "-1"])
def test_translated_bad_usage_preserves_reply_and_records_unknown(
    tmp_path, monkeypatch, outbound, adapter, stream, bad,
):
    monkeypatch.setenv("GW_IR_USAGE_TEST_KEY", "synthetic-key")
    spec = ProviderSpec(id="p", adapter=adapter, base_url="http://unused.invalid",
                        api_key_env="GW_IR_USAGE_TEST_KEY", cache_domain="synthetic",
                        billing="payg", translate=True, models={"m": ModelSpec(name="m")})
    cfg = GatewayConfig(providers={"p": spec}, aliases={"test": AliasSpec("test", (("p", "m"),))})
    inbound = "anthropic" if outbound == "openai" else "openai"
    reply, wire = _source(outbound, bad)
    source = Chunks(wire)
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.path.endswith("/chat/completions" if outbound == "openai" else "/messages")
        return (httpx.Response(200, stream=source, headers={"content-type": "text/event-stream"})
                if stream else httpx.Response(200, json=reply))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(cfg, tmp_path / "ledger.db", client=client, max_attempts=1)
            try:
                body = {"model": "test", "max_tokens": 16, "stream": stream,
                        "messages": [{"role": "user", "content": "hi"}]}
                estimate = gateway.inspect(body, inbound)[1]
                result = await gateway.handle(inbound, body, {})
                assert result.status == 200
                if stream:
                    translated = b"".join([chunk async for chunk in result.stream])
                    assert b"hello" in translated
                    splitter = SSESplitter()
                    frames = splitter.feed(translated) + splitter.flush()
                    decoded = [json.loads(frame) for frame in frames if frame.strip() != "[DONE]"]
                    assert all("error" not in frame and frame.get("type") != "error" for frame in decoded)
                    assert source.closed
                elif inbound == "anthropic":
                    assert result.body["content"][0]["text"] == "hello"
                else:
                    assert result.body["choices"][0]["message"]["content"] == "hello"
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
        assert len(calls) == 1, "Counter errors must not replay already generated content"

    asyncio.run(run())


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("bad", [float("inf"), float("nan"), "not-a-number", {"invalid": 1}])
@pytest.mark.parametrize("bad_first", [False, True])
def test_partial_ir_usage_cannot_become_complete_again(protocol, bad, bad_first):
    codec = OpenAICodec() if protocol == "openai" else AnthropicCodec()
    if protocol == "openai":
        valid = {"usage": {"prompt_tokens": 10, "completion_tokens": 2}}
        invalid = {"usage": {"prompt_tokens": 10, "prompt_cache_hit_tokens": bad}}
    else:
        valid = {"type": "message_delta", "usage": {"input_tokens": 10, "output_tokens": 2}}
        invalid = ({"type": "message_start", "message": {"usage": {"input_tokens": bad}}}
                   if bad_first else {"type": "message_delta", "usage": {"input_tokens": 10, "output_tokens": bad}})
    collector = Collector(capture_parts=False)
    sequence = [invalid, valid] if bad_first else [valid, invalid, valid]
    for frame in sequence:
        for event in codec.decode_sse(json.dumps(frame)):
            collector.add(event)
    assert collector.saw_usage is False
    assert collector.finish().saw_usage is False


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_known_zero_and_missing_ir_usage_remain_distinct(protocol):
    codec = OpenAICodec() if protocol == "openai" else AnthropicCodec()
    if protocol == "openai":
        reply = {"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}]}
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
    else:
        reply = {"content": [{"type": "text", "text": "hello"}], "stop_reason": "end_turn"}
        usage = {"input_tokens": 0, "output_tokens": 0}
    assert not codec.read_response(reply).saw_usage
    reply["usage"] = usage
    result = codec.read_response(reply)
    assert result.saw_usage and result.usage.total() == 0
