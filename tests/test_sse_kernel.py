from _orchestra_sse_kernel import SSESplitter
from orchestra.core import stream


class PythonSSESplitter:
    def __init__(self):
        self._buf = bytearray()

    def feed(self, chunk):
        self._buf.extend(chunk)
        out = []
        while True:
            i_lf = self._buf.find(b"\n\n")
            i_crlf = self._buf.find(b"\r\n\r\n")
            if i_lf < 0 and i_crlf < 0:
                break
            if i_crlf >= 0 and (i_lf < 0 or i_crlf < i_lf):
                idx, sep = i_crlf, 4
            else:
                idx, sep = i_lf, 2
            frame = bytes(self._buf[:idx])
            del self._buf[: idx + sep]
            data = data_of(frame)
            if data is not None:
                out.append(data)
        return out

    def flush(self):
        if not self._buf:
            return []
        frame = bytes(self._buf)
        self._buf.clear()
        data = data_of(frame)
        return [data] if data is not None else []


def data_of(frame):
    lines = []
    for raw in frame.split(b"\n"):
        line = raw.strip(b"\r")
        if line.startswith(b"data:"):
            value = line[5:]
            if value.startswith(b" "):
                value = value[1:]
            lines.append(value.decode("utf-8", "replace"))
    return "\n".join(lines) if lines else None


def test_sse_kernel_matches_python_at_every_split():
    assert stream.SSESplitter is SSESplitter
    raw = (b": hello\r\ndata:  a\r\ndata: b\r\n\r\ndata:\n\ndata: \xff\n\n"
           + "data: 中文\n\ndata: 尾帧".encode())
    for kind in (bytes, bytearray, memoryview):
        for i in range(len(raw) + 1):
            rust, python = stream.SSESplitter(), PythonSSESplitter()
            for chunk in (raw[:i], b"", raw[i:]):
                assert rust.feed(kind(chunk)) == python.feed(kind(chunk))
            assert rust.flush() == python.flush() == ["尾帧"]
            assert rust.flush() == []
            assert rust.feed(b"data: again\n\n") == ["again"]
