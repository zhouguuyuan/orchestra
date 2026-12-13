"""透明 Anthropic 流的干净 EOF 不能把未完成回复记成成功。"""
import asyncio
import json

import httpx
import pytest

from orchestra.app import create_app
from orchestra.engine import GatewayError
from test_responses_gateway import config


@pytest.mark.parametrize("terminal", ["empty", "ping-only", "missing", "message-stop", "stop-reason", "flushed-stop-reason", "invalid-stop-reason"])
@pytest.mark.parametrize("chunk_size", [7, 4096])
def test_transparent_anthropic_eof_requires_a_terminal_without_rewriting_bytes(tmp_path, monkeypatch, terminal, chunk_size):
    monkeypatch.setenv("SYNTHETIC_RESPONSES_KEY", "synthetic")
    calls = []
    closed = []

    def frame(value, ending=b"\n\n"):
        return b"data: " + json.dumps(value, ensure_ascii=False).encode() + ending

    raw = frame({"type": "message_start", "message": {"id": "msg_eof", "type": "message", "content": []}})
    raw += frame({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "未截断的字节"}})
    if terminal == "empty":
        raw = b""
    elif terminal == "ping-only":
        raw = frame({"type": "ping"})
    elif terminal == "message-stop":
        raw += frame({"type": "message_stop"})
    elif terminal in {"stop-reason", "flushed-stop-reason", "invalid-stop-reason"}:
        raw += frame({"type": "message_delta", "delta": {"stop_reason": True if terminal == "invalid-stop-reason" else "end_turn"}},
                     b"" if terminal == "flushed-stop-reason" else b"\n\n")

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for offset in range(0, len(raw), chunk_size):
                yield raw[offset:offset + chunk_size]

        async def aclose(self):
            closed.append(True)

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, stream=Stream())

    async def scenario():
        app = create_app(config(tmp_path, adapter="anthropic"), tmp_path / "ledger.db")
        gateway = app.state.gateway
        gateway.max_attempts = 1
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                async def client_for(_):
                    return client
                monkeypatch.setattr(gateway, "_client_for", client_for)
                body = {"model": "test", "stream": True, "max_tokens": 16,
                        "messages": [{"role": "user", "content": "synthetic EOF check"}]}
                if terminal == "empty":
                    # 真正的空流在本地发头前已被拒绝，保留原有处理边界。
                    with pytest.raises(GatewayError) as error:
                        await gateway.handle("anthropic", body)
                    assert error.value.status == 502 and len(calls) == 1 and closed
                    return
                result = await gateway.handle("anthropic", body)
                received = []
                if terminal in {"ping-only", "missing", "invalid-stop-reason"}:
                    with pytest.raises(RuntimeError, match="Anthropic SSE"):
                        async for chunk in result.stream:
                            received.append(chunk)
                    assert gateway.records[-1].status == 502
                    assert gateway.records[-1].error_class != "ok"
                else:
                    async for chunk in result.stream:
                        received.append(chunk)
                    assert gateway.records[-1].status == 200
                assert b"".join(received) == raw
                assert len(calls) == 1 and closed
        finally:
            await gateway.aclose()
    asyncio.run(scenario())
