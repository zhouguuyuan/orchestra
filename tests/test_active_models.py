"""活动模型生命周期测试。

验证：
1. 请求执行中在 stats()['active'] 中精确展示元数据，请求完成后自动清空；
2. 流式响应阶段 phase 标记为 streaming，消费完成或提前 aclose 均清空活动状态且无额度预占残留；
3. _ActiveStream 对异常、任务取消及显式 aclose 的回调保障与幂等性。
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
    """组 1：非流式请求在上游阻塞期间精确反映在 active 中，完成后活动清空。"""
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
    """组 2：流式响应进入 streaming 阶段，完整消费或未消费提前 aclose 均能清空活动调用且释放额度。"""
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
        # 1. 完整消费流式响应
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

        # 2. 新请求未消费直接 aclose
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
    """组 3：_ActiveStream 针对异常、取消及主动 aclose 保证回调只执行一次，且重复 aclose 幂等。"""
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
            # 再次显式关闭保持幂等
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

            # 重复关闭幂等
            await stream.aclose()
            assert calls == [1]

    asyncio.run(run())
