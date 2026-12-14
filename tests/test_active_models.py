"""Active model lifecycle tests.

Verify:
1. In-flight request metadata appears exactly in stats()['active'and clears automatically after completion.
2. Streaming phase is streaming; full consumption or early aclose clears active state without quota reservations.
3. _ActiveStream callbacks are guaranteed/idempotent across errors, cancellation and explicit aclose.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from orchestra.engine import Gateway, _ActiveStream
from tests.test_empty_native_stream import (
    ANTHROPIC_SSE_STREAM,
    _anthropic_body,
    _write_single_cfg,
)


def test_active_model_non_stream_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Group 1: blocked non-streaming requests appear accurately in active; completion clears them."""
    monkeypatch.setenv("TEST_KEY", "sk-test")

    entered = asyncio.Event()
    gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        entered.set()
        await gate.wait()
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "model": "m-test",
                "usage": {"input_tokens": 5, "output_tokens": 1},
            },
        )

    cfg = _write_single_cfg(tmp_path, "anthropic")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gw = Gateway(
        cfg,
        tmp_path / "ledger.db",
        client=client,
        max_attempts=1,
        retry_backoff_s=0,
    )

    async def run() -> None:
        task = asyncio.create_task(
            gw.handle(
                "anthropic",
                _anthropic_body(False),
                {"x-session-id": "s1"},
                request_id="r1",
            )
        )
        await entered.wait()

        active = gw.stats()["active"]
        assert len(active) == 1
        entry = active[0]
        assert entry["request_id"] == "r1"
        assert entry["session"] == "s1"
        assert entry["alias"] == "model-alias"
        assert entry["provider"] == "p1"
        assert entry["model"] == "m-test"
        assert entry["phase"] == "requesting"
        assert entry["stream"] is False
        assert entry["elapsed_s"] >= 0.0

        gate.set()
        result = await task
        assert result.status == 200
        assert gw.stats()["active"] == []

    asyncio.run(run())


def test_active_model_stream_lifecycle_and_aclose_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Group 2: full stream consumption or early unconsumed aclose clears activity and releases quota."""
    monkeypatch.setenv("TEST_KEY", "sk-test")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=ANTHROPIC_SSE_STREAM,
            headers={"content-type": "text/event-stream"},
        )

    cfg = _write_single_cfg(tmp_path, "anthropic")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gw = Gateway(
        cfg,
        tmp_path / "ledger.db",
        client=client,
        max_attempts=1,
        retry_backoff_s=0,
    )

    async def run() -> None:
        # 1. Consume the complete stream.
        res1 = await gw.handle(
            "anthropic",
            _anthropic_body(True),
            {"x-session-id": "s1"},
            request_id="r1",
        )
        active1 = gw.stats()["active"]
        assert len(active1) == 1
        assert active1[0]["request_id"] == "r1"
        assert active1[0]["phase"] == "streaming"
        assert active1[0]["stream"] is True

        chunks = [chunk async for chunk in res1.stream]
        assert len(chunks) > 0
        assert gw.stats()["active"] == []

        # 2. Close a new request without consumption.
        res2 = await gw.handle(
            "anthropic",
            _anthropic_body(True),
            {"x-session-id": "s2"},
            request_id="r2",
        )
        active2 = gw.stats()["active"]
        assert len(active2) == 1
        assert active2[0]["request_id"] == "r2"
        assert active2[0]["phase"] == "streaming"

        await res2.stream.aclose()
        assert gw.stats()["active"] == []
        assert gw.ledger.stats()["open_reservations"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("close_method", ["error", "cancel", "explicit_aclose"])
def test_active_stream_callback_and_idempotence(close_method: str) -> None:
    """Group 3: _ActiveStream calls back once on errors/cancel/aclose; repeated close is idempotent."""
    calls: list[int] = []

    def on_close() -> None:
        calls.append(1)

    async def run() -> None:
        if close_method == "error":
            async def faulty_gen():
                yield b"chunk1"
                raise RuntimeError("upstream error")

            stream = _ActiveStream(faulty_gen(), on_close)
            first = await stream.__anext__()
            assert first == b"chunk1"
            with pytest.raises(RuntimeError, match="upstream error"):
                await stream.__anext__()
            assert calls == [1]
            # Another explicit close remains idempotent.
            await stream.aclose()
            assert calls == [1]

        elif close_method == "cancel":
            async def infinite_gen():
                while True:
                    yield b"data"
                    await asyncio.sleep(0.01)

            async def consumer() -> None:
                stream = _ActiveStream(infinite_gen(), on_close)
                async for _ in stream:
                    pass

            task = asyncio.create_task(consumer())
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert calls == [1]

        elif close_method == "explicit_aclose":
            closed_inner: list[int] = []

            async def blocking_gen():
                try:
                    yield b"prime"
                    await asyncio.sleep(10)
                finally:
                    closed_inner.append(1)

            stream = _ActiveStream(blocking_gen(), on_close)
            chunk = await stream.__anext__()
            assert chunk == b"prime"
            assert calls == []

            await stream.aclose()
            assert calls == [1]
            assert closed_inner == [1]

            # Repeated close is idempotent.
            await stream.aclose()
            assert calls == [1]

    asyncio.run(run())
