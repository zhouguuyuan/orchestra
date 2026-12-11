import asyncio
import pytest
from starlette.requests import ClientDisconnect

from orchestra.app import _ClosingStreamingResponse


class MockIter:
    def __init__(self, fail_on_next: bool = False):
        self.closed = 0
        self.consumed = 0
        self.fail_on_next = fail_on_next

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.fail_on_next:
            raise RuntimeError("iteration failed")
        if self.consumed == 0:
            self.consumed += 1
            return b"x"
        raise StopAsyncIteration

    async def aclose(self):
        self.closed += 1


def test_stream_response_normal_close():
    async def run():
        mock_iter = MockIter()
        response = _ClosingStreamingResponse(mock_iter)
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        await response(scope, receive, send)
        assert mock_iter.closed == 1
        assert mock_iter.consumed == 1

    asyncio.run(run())


def test_stream_response_send_error_at_start():
    async def run():
        mock_iter = MockIter()
        response = _ClosingStreamingResponse(mock_iter)
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                raise OSError("socket closed at start")

        with pytest.raises(ClientDisconnect):
            await response(scope, receive, send)

        assert mock_iter.closed == 1
        assert mock_iter.consumed == 0

    asyncio.run(run())


def test_stream_response_send_error_at_first_body():
    async def run():
        mock_iter = MockIter()
        response = _ClosingStreamingResponse(mock_iter)
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                raise OSError("socket closed at body")

        with pytest.raises(ClientDisconnect):
            await response(scope, receive, send)

        assert mock_iter.closed == 1

    asyncio.run(run())


def test_stream_response_anext_runtime_error():
    async def run():
        mock_iter = MockIter(fail_on_next=True)
        response = _ClosingStreamingResponse(mock_iter)
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        with pytest.raises(RuntimeError):
            await response(scope, receive, send)

        assert mock_iter.closed == 1

    asyncio.run(run())
