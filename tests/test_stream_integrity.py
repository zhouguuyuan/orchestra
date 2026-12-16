"""跨协议转换不得把内容结束标记当作完整传输终态。"""
import asyncio
import json

import httpx
import pytest

from orchestra.core.protocols.anthropic import AnthropicCodec
from orchestra.core.protocols.openai import OpenAICodec
from orchestra.core.stream import StreamTranslator
from test_gateway_translation import _gateway


@pytest.mark.parametrize("protocol", ["anthropic", "openai"])
@pytest.mark.parametrize("terminal", [False, True])
def test_translated_transport_requires_its_own_terminal(tmp_path, monkeypatch, protocol, terminal):
    monkeypatch.setenv("TRANSLATE_KEY", "synthetic")
    if protocol == "anthropic":
        inbound = "openai"
        events = [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": "partial"}},
                  {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}}]
        wire = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
        end = b'data: {"type":"message_stop"}\n\n'
    else:
        inbound = "anthropic"
        wire = b'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":"stop"}]}\n\n'
        end = b"data: [DONE]\n\n"
    if terminal:
        wire += end
    calls = []
    def response(request):
        calls.append(True)
        return httpx.Response(200, content=wire)
    gw = _gateway(tmp_path, response, adapter="anthropic" if protocol == "anthropic" else "openai_compatible")
    async def check():
        output = bytearray()
        try:
            result = await gw.handle(inbound, {"model": "claude-alias", "stream": True,
                "max_tokens": 32, "messages": [{"role": "user", "content": "hello"}]})
            if terminal:
                async for chunk in result.stream:
                    output.extend(chunk)
                assert gw.records[-1].status == 200
            else:
                with pytest.raises(RuntimeError, match="without an end event"):
                    async for chunk in result.stream:
                        output.extend(chunk)
                assert gw.records[-1].status == 502
                assert b"message_stop" not in output and b"[DONE]" not in output
            assert len(calls) == 1
            assert gw.ledger.stats()["open_reservations"] == 0
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_anthropic_done_string_is_not_an_anthropic_terminal():
    translator = StreamTranslator.build(AnthropicCodec(), OpenAICodec(), "test")
    translator.feed(b"data: [DONE]\n\n")
    assert not translator.complete
