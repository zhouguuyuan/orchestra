"""Native streaming response and incremental usage memory regression."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import yaml

from orchestra.config import GatewayConfig
from orchestra.engine import Gateway
from orchestra.providers.anthropic import AnthropicAdapter
from orchestra.providers.base import StreamUsageAccumulator
from orchestra.providers.openai_compat import OpenAICompatAdapter
from orchestra.types import ProviderSpec, Usage


class GeneratedByteStream(httpx.AsyncByteStream):
    """Generate chunks incrementally without preconstructing/retaining the complete response."""

    def __init__(self, frames, chunk_size: int = 4096) -> None:
        self._frames = iter(frames)
        self._pending = bytearray()
        self.chunk_size = chunk_size
        self.emitted = 0
        self.closed = 0
        self._done = False

    async def __aiter__(self):
        try:
            while True:
                while len(self._pending) < self.chunk_size:
                    try:
                        self._pending.extend(next(self._frames))
                    except StopIteration:
                        break
                if not self._pending:
                    return
                chunk = bytes(self._pending[: self.chunk_size])
                del self._pending[: self.chunk_size]
                self.emitted += len(chunk)
                yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if not self._done:
            self._done = True
            self.closed += 1


class BlockingByteStream(httpx.AsyncByteStream):
    def __init__(self, first_frame: bytes) -> None:
        self.first_frame = first_frame
        self.started = asyncio.Event()
        self.closed = 0
        self._step = 0
        self._done = False

    async def __aiter__(self):
        if self._step == 0:
            self._step = 1
            yield self.first_frame
        self.started.set()
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        if not self._done:
            self._done = True
            self.closed += 1


def _spec(adapter: str = "anthropic") -> ProviderSpec:
    return ProviderSpec(
        id="p1", adapter=adapter, base_url="http://up.test", api_key_env="KEY",
        cache_domain="test",
    )


def _write_cfg(tmp_path: Path, adapter: str) -> GatewayConfig:
    raw = {
        "providers": {
            "p1": {
                "adapter": adapter,
                "base_url": "http://up.test",
                "api_key_env": "TEST_KEY",
                "cache_domain": "test",
                "billing": "payg",
                "tier": 1,
                "models": {"m-test": {}},
            }
        },
        "model_aliases": {"model-alias": ["p1/m-test"]},
    }
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return GatewayConfig.load(path)


def _body(protocol: str, stream: bool = True) -> dict:
    return {
        "model": "model-alias", "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 32, "stream": stream,
    }


def _anthropic_frames(*, crlf: bool = False, usage: bool = True):
    eol = b"\r\n" if crlf else b"\n"
    sep = eol + eol
    frames = [
        b"event: message_start" + eol
        + b'data: {"type":"message_start","message":{' + eol
        + b'data: "usage":{"input_tokens":11}}}' + sep,
        b"event: content_block_delta" + eol
        + b'data: {"type":"content_block_delta","delta":{"text":"hello"}}' + sep,
    ]
    if usage:
        frames.append(
            b"event: message_delta" + eol
            + b'data: {"type":"message_delta","usage":{"output_tokens":7}}' + sep
        )
    frames.append(b"event: message_stop" + eol + b'data: {"type":"message_stop"}' + sep)
    return frames


def _openai_frames(*, crlf: bool = False, usage: bool = True):
    eol = b"\r\n" if crlf else b"\n"
    sep = eol + eol
    frames = [
        b'data: {"choices":[{"delta":{"content":"hello"}}]}' + sep,
    ]
    if usage:
        frames.append(
            b'data: {"choices":[],"usage":{"prompt_tokens":13,"completion_tokens":7}}' + sep
        )
    frames.append(b"data: [DONE]" + sep)
    return frames


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(
    "protocol,adapter,frames,legacy,incomplete",
    [
        ("anthropic", "anthropic", _anthropic_frames(crlf=True), False, False),
        ("openai", "openai_compatible", _openai_frames(crlf=True), False, False),
        ("openai", "openai_compatible",
         [_openai_frames()[0], _openai_frames()[1].rstrip(b"\n")], False, True),
        ("openai", "openai_compatible", _openai_frames(), True, False),
    ],
)
def test_native_stream_bytes_are_passthrough_and_usage_is_incremental(
    tmp_path, monkeypatch, protocol, adapter, frames, legacy, incomplete
):
    monkeypatch.setenv("TEST_KEY", "sk-test")
    legacy_calls = []
    if legacy:
        def legacy_usage(self, raw):
            legacy_calls.append(raw)
            return Usage(input_tokens=13, output_tokens=7)
        monkeypatch.setattr(OpenAICompatAdapter, "usage_from_stream", legacy_usage)
    source = GeneratedByteStream(iter(frames), chunk_size=13)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=source, headers={"content-type": "text/event-stream"})

    async def run_case():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gw = Gateway(_write_cfg(tmp_path, adapter), tmp_path / "ledger.db", client=client)
        try:
            result = await gw.handle(protocol, _body(protocol), {"x-session-id": "s1"})
            wire = bytearray()
            if incomplete:
                # 没有 [DONE] 的末尾用量仍须结算，但不能把截断流记为成功。
                with pytest.raises(RuntimeError, match="missing a terminal state"):
                    async for chunk in result.stream:
                        wire.extend(chunk)
            else:
                async for chunk in result.stream:
                    wire.extend(chunk)
            return bytes(wire), gw.records[-1], source.closed
        finally:
            await client.aclose()
            await gw.aclose()

    wire, record, closed = _run(run_case())
    expected = b"".join(frames)
    assert wire == expected
    assert closed == 1
    if legacy:
        assert legacy_calls == [expected]
    expected_input = 11 if protocol == "anthropic" else 13
    assert record.usage["input_tokens"] == expected_input
    assert record.usage["output_tokens"] == 7
    assert record.status == (502 if incomplete else 200)
    assert record.error_class == ("server_error" if incomplete else "ok")


def test_long_native_stream_keeps_usage_after_eight_mib(tmp_path, monkeypatch):
    """Usage event occurs beyond the old 8 MiB capture window."""
    monkeypatch.setenv("TEST_KEY", "sk-test")
    filler = b'data: {"choices":[{"delta":{"content":"' + (b"x" * 4090) + b'"}}]}\n\n'
    final = b'data: {"choices":[],"usage":{"prompt_tokens":101,"completion_tokens":202}}\n\ndata: [DONE]\n\n'
    count = (8 * 1024 * 1024 // len(filler)) + 300
    def frames():
        for _ in range(count):
            yield filler
        yield final

    source = GeneratedByteStream(frames(), chunk_size=8191)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=source, headers={"content-type": "text/event-stream"})

    async def run_case():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gw = Gateway(_write_cfg(tmp_path, "openai_compatible"), tmp_path / "ledger.db", client=client)
        try:
            result = await gw.handle("openai", _body("openai"), {"x-session-id": "long"})
            total = 0
            tail = bytearray()
            async for chunk in result.stream:
                if chunk:
                    total += len(chunk)
                    tail = bytearray((tail + chunk)[-len(final):])
            return total, bytes(tail), gw.records[-1].usage
        finally:
            await client.aclose()
            await gw.aclose()

    total, tail, usage = _run(run_case())
    assert total > 8 * 1024 * 1024
    assert tail == final[-len(tail):]
    assert usage["input_tokens"] == 101
    assert usage["output_tokens"] == 202


def test_stream_without_usage_records_unknown_not_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_KEY", "sk-test")
    frames = _openai_frames(usage=False)
    source = GeneratedByteStream(iter(frames), chunk_size=7)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=source, headers={"content-type": "text/event-stream"})

    async def run_case():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gw = Gateway(_write_cfg(tmp_path, "openai_compatible"), tmp_path / "ledger.db", client=client)
        try:
            result = await gw.handle("openai", _body("openai"), {})
            async for _ in result.stream:
                pass
            return gw.ledger.request_records(limit=1)[0]
        finally:
            await client.aclose()
            await gw.aclose()

    row = _run(run_case())
    assert row["payload"]["usage"] is None
    assert row["payload"]["usage_known"] is False


def test_stream_cancel_closes_upstream_and_releases_reservation(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_KEY", "sk-test")
    source = BlockingByteStream(_openai_frames()[0])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=source, headers={"content-type": "text/event-stream"})

    async def run_case():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gw = Gateway(_write_cfg(tmp_path, "openai_compatible"), tmp_path / "ledger.db", client=client)
        try:
            result = await gw.handle("openai", _body("openai"), {})
            await result.stream.__anext__()
            task = asyncio.create_task(result.stream.__anext__())
            await source.started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return source.closed, gw.ledger.stats()["open_reservations"]
        finally:
            await client.aclose()
            await gw.aclose()

    closed, open_reservations = _run(run_case())
    assert closed == 1
    assert open_reservations == 0


def test_stream_usage_accumulator_and_custom_override_contract():
    adapter = AnthropicAdapter(_spec(), "sk-test")
    collector = StreamUsageAccumulator(adapter)
    collector.add(json.dumps({"type": "message_start", "usage": {"input_tokens": 5}}))
    collector.add(json.dumps({"type": "message_delta", "usage": {"output_tokens": 9}}))
    collector.add("[DONE]")
    assert collector.usage == Usage(input_tokens=5, output_tokens=9)
    assert collector.add(json.dumps({"usage": {"input_tokens": 99}})) is None
    assert collector.usage == Usage(input_tokens=5, output_tokens=9)

    class LegacyAdapter(AnthropicAdapter):
        def usage_from_stream(self, sse_bytes: bytes) -> Usage | None:
            return Usage(output_tokens=77)

    legacy = LegacyAdapter(_spec(), "sk-test")
    assert legacy.stream_usage_collector() is None
    assert legacy.usage_from_stream(b"legacy") == Usage(output_tokens=77)

    sentinel = object()

    class ExplicitAdapter(AnthropicAdapter):
        def stream_usage_collector(self):
            return sentinel

    assert ExplicitAdapter(_spec(), "sk-test").stream_usage_collector() is sentinel
