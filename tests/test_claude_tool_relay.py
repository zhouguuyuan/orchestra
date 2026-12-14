import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "orchestra" / "claude_tool_relay.py"


class FakeParent:
    """Unix socket server; `handler(request_dict) -> bytes | None` per connection."""

    def __init__(self, handler):
        self.dir = tempfile.mkdtemp(prefix="relay", dir="/tmp")
        self.path = os.path.join(self.dir, "p.sock")
        self.handler = handler
        self.requests = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen(8)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as reader:
                request = json.loads(reader.readline())
                self.requests.append(request)
                reply = self.handler(request)
                if reply is not None:
                    conn.sendall(reply)

    def close(self):
        self.server.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def echo_result(result):
    def handler(req):
        return (json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}, ensure_ascii=False) + "\n").encode()
    return handler


@pytest.fixture
def relay():
    procs, parents = [], []

    def start(handler=None):
        parent = FakeParent(handler or echo_result({}))
        parents.append(parent)
        proc = subprocess.Popen(
            [sys.executable, "-I", str(SCRIPT), parent.path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        procs.append(proc)

        def call(obj_or_raw):
            raw = obj_or_raw if isinstance(obj_or_raw, bytes) else json.dumps(obj_or_raw, ensure_ascii=False).encode()
            proc.stdin.write(raw + b"\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        return proc, parent, call

    yield start
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()
        if proc.stdin:
            proc.stdin.close()
    for parent in parents:
        parent.close()


def test_initialize_ping_and_notification(relay):
    proc, parent, call = relay()
    r = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert r == {"jsonrpc": "2.0", "id": 1, "result": {
        "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
        "serverInfo": {"name": "cliweave-relay", "version": "1"}}}
    r = call({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}})
    assert r["result"]["protocolVersion"] == "2024-11-05"
    # Notification produces no output; next response must be the ping.
    proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    r = call({"jsonrpc": "2.0", "id": "p", "method": "ping"})
    assert r == {"jsonrpc": "2.0", "id": "p", "result": {}}
    assert parent.requests == []
    proc.stdin.close()
    assert proc.wait(timeout=5) == 0
    assert proc.stderr.read() == b""


def test_list_and_call_roundtrip_unicode_and_iserror(relay):
    tools = {"tools": [{"name": "Read", "description": "Tool succeeded", "inputSchema": {"type": "object"}}]}
    call_result = {"content": [{"type": "text", "text": "Failure: file does not exist"}], "isError": True}

    def handler(req):
        result = tools if req["method"] == "tools/list" else call_result
        return (json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}, ensure_ascii=False) + "\n").encode()

    _, parent, call = relay(handler)
    assert call({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}) == {"jsonrpc": "2.0", "id": 7, "result": tools}
    req = {"jsonrpc": "2.0", "id": "c-1", "method": "tools/call", "params": {"name": "Read", "arguments": {"Path": "é"}}}
    assert call(req) == {"jsonrpc": "2.0", "id": "c-1", "result": call_result}
    assert parent.requests == [{"jsonrpc": "2.0", "id": 7, "method": "tools/list"}, req]


def test_parent_error_response_passthrough(relay):
    def handler(req):
        return (json.dumps({"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32602, "message": "x"}}) + "\n").encode()

    _, _, call = relay(handler)
    r = call({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "a"}})
    assert r == {"jsonrpc": "2.0", "id": 3, "error": {"code": -32602, "message": "x"}}


def test_unknown_method(relay):
    _, parent, call = relay()
    r = call({"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
    assert r["id"] == 4 and r["error"]["code"] == -32601
    assert parent.requests == []


def test_parent_disconnect_and_missing_socket(relay):
    proc, parent, call = relay(lambda req: None)
    r = call({"jsonrpc": "2.0", "id": 5, "method": "tools/list"})
    assert r["id"] == 5 and r["error"]["code"] == -32603
    assert parent.path not in json.dumps(r) and "/tmp" not in json.dumps(r)
    parent.close()  # socket now gone entirely
    r = call({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "secret-token"}})
    assert r["error"]["code"] == -32603
    assert "secret-token" not in json.dumps(r) and parent.path not in json.dumps(r)
    proc.stdin.close()
    assert proc.wait(timeout=5) == 0
    assert proc.stderr.read() == b""


def test_bad_json_and_invalid_request(relay):
    _, _, call = relay()
    r = call(b"{not json")
    assert r == {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": r["error"]["message"]}}
    assert call(b"[1,2]")["error"]["code"] == -32600
    assert call({"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"]["code"] == -32600
    r = call({"jsonrpc": "2.0", "id": 9, "method": 5})
    assert r["id"] == 9 and r["error"]["code"] == -32600
    assert call({"jsonrpc": "2.0", "id": {"x": 1}, "method": "ping"})["error"]["code"] == -32600


def test_id_mismatch_and_malformed_parent_reply(relay):
    replies = iter([
        b'{"jsonrpc":"2.0","id":999,"result":{}}\n',
        b'{"jsonrpc":"2.0","id":"8","result":{}}\n',
        b'garbage\n',
    ])
    _, _, call = relay(lambda req: next(replies))
    for _ in range(3):
        r = call({"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
        assert r["id"] == 8 and r["error"]["code"] == -32603
