import pytest

from orchestra.core import stream


def test_sse_kernel_matches_python_at_every_split():
    kernel = pytest.importorskip("orchestra_sse_kernel")
    assert stream.SSESplitter is kernel.SSESplitter
    raw = (b": hello\r\ndata:  a\r\ndata: b\r\n\r\ndata:\n\ndata: \xff\n\n"
           + "data: 中文\n\ndata: 尾帧".encode())
    for kind in (bytes, bytearray, memoryview):
        for i in range(len(raw) + 1):
            rust, python = stream.SSESplitter(), stream._PythonSSESplitter()
            for chunk in (raw[:i], b"", raw[i:]):
                assert rust.feed(kind(chunk)) == python.feed(kind(chunk))
            assert rust.flush() == python.flush() == ["尾帧"]
            assert rust.flush() == []
            assert rust.feed(b"data: again\n\n") == ["again"]
