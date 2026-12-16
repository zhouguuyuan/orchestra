"""HTTP disconnect before first output must cancel this inference without leaving native execution."""
import asyncio
import json

import pytest
from test_native_messages import request

pytest_plugins = ["test_native_messages"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cause", ["disconnect", "cancel"])
def test_disconnect_during_handle_cancels_only_owned_request(native_app, monkeypatch, stream, cause):
    async def check():
        gw = native_app.state.gateway
        started = asyncio.Event()
        stopped = asyncio.Event()
        disconnected = asyncio.Event()
        independent = asyncio.Event()
        sent = []
        request_task = None

        async def handle(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                # Active-disconnect monitoring must not repeatedly interrupt cancellation cleanup.
                await asyncio.sleep(.01)
                stopped.set()

        monkeypatch.setattr(gw, "handle", handle)
        body = json.dumps(request(stream)).encode()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        async def unrelated():
            await independent.wait()

        peer = asyncio.create_task(unrelated())
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": "/v1/messages", "raw_path": b"/v1/messages", "query_string": b"",
                 "root_path": "", "server": ("127.0.0.1", 8000), "client": ("127.0.0.1", 12345),
                 "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]}
        try:
            request_task = asyncio.create_task(native_app(scope, receive, send))
            await asyncio.wait_for(started.wait(), 1)
            if cause == "disconnect":
                disconnected.set()
            else:
                request_task.cancel()
            await asyncio.wait_for(stopped.wait(), .4)
            assert not peer.done()
            if cause == "disconnect":
                await asyncio.wait_for(request_task, 1)
                statuses = [message["status"] for message in sent if message["type"] == "http.response.start"]
                assert statuses == [499]
            else:
                with pytest.raises(asyncio.CancelledError):
                    await request_task
        finally:
            if request_task is not None:
                request_task.cancel()
                await asyncio.gather(request_task, return_exceptions=True)
            independent.set()
            await peer
            await gw.aclose()
    asyncio.run(check())


def test_simultaneous_disconnect_closes_stream_before_response_owns_it():
    from types import SimpleNamespace

    from orchestra.app import _handle_until_disconnect
    from orchestra.engine import GatewayError

    async def check():
        closed = asyncio.Event()

        class Stream:
            async def aclose(self):
                closed.set()

        class Request:
            async def receive(self):
                return {"type": "http.disconnect"}

        async def operation():
            return SimpleNamespace(stream=Stream())

        with pytest.raises(GatewayError) as error:
            await _handle_until_disconnect(Request(), operation())
        assert error.value.status == 499
        assert closed.is_set()
    asyncio.run(check())


def test_receive_failure_is_not_a_client_disconnect():
    from types import SimpleNamespace

    from orchestra.app import _handle_until_disconnect

    async def check():
        observed = asyncio.Event()
        completed = []
        class Request:
            async def receive(self):
                observed.set()
                raise RuntimeError("receive wrapper unavailable")
        async def operation():
            await observed.wait()
            await asyncio.sleep(0)
            completed.append(True)
            return SimpleNamespace(stream=None, body={"ok": True})
        result = await _handle_until_disconnect(Request(), operation())
        assert result.body == {"ok": True}
        assert completed == [True]
    asyncio.run(check())
