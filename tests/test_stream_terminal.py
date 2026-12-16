"""同协议直通也必须有真实终态，HTTP 200 和干净 EOF 都不代表完成。"""
import asyncio

import httpx
import pytest
from test_gateway_translation import _gateway


@pytest.mark.parametrize("protocol", ["anthropic", "openai"])
@pytest.mark.parametrize("ending", ["missing", "complete", "without_delimiter"])
def test_passthrough_stream_requires_terminal_without_replay(tmp_path, monkeypatch, protocol, ending):
    monkeypatch.setenv("TRANSLATE_KEY", "synthetic")
    if protocol == "anthropic":
        first = b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"partial"}}\n\n'
        terminal = b'data: {"type":"message_stop"}\n\n'
    else:
        first = b'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}\n\n'
        terminal = b'data: [DONE]\n\n'
    if ending == "missing":
        terminal = b""
    elif ending == "without_delimiter":
        terminal = terminal.rstrip(b"\n")
    calls = []
    closed = []
    successes = []

    class Wire(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield first
            # 终态可能跨网络分块，也可能只在 splitter.flush() 时被识别。
            for offset in range(0, len(terminal), 3):
                yield terminal[offset:offset + 3]

        async def aclose(self):
            closed.append(True)

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, stream=Wire())

    gw = _gateway(tmp_path, handler, adapter="anthropic" if protocol == "anthropic" else "openai_compatible")
    monkeypatch.setattr(gw.router, "on_success", lambda *args: successes.append(args))
    body = {"model": "claude-alias", "stream": True, "max_tokens": 32,
            "messages": [{"role": "user", "content": "hello"}]}

    async def check():
        output = bytearray()
        try:
            result = await gw.handle(protocol, body)
            if ending == "missing":
                with pytest.raises(RuntimeError, match="terminal state|end event"):
                    async for chunk in result.stream:
                        output.extend(chunk)
                assert successes == []
                assert gw.records[-1].status == 502
                assert gw.records[-1].error_class == "server_error"
            else:
                async for chunk in result.stream:
                    output.extend(chunk)
                assert len(successes) == 1
                assert gw.records[-1].status == 200
            assert bytes(output) == first + terminal, "观察终态不得改写直通字节"
            assert len(calls) == 1, "已交出部分输出，不能重新提交到任何目标"
            assert closed
            assert gw.ledger.stats()["open_reservations"] == 0
        finally:
            await gw.aclose()
    asyncio.run(check())
