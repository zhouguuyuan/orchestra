"""流式 SSE 的切帧与跨协议翻译。

上游的字节流不保证按 SSE 帧边界到达（一个 chunk 里可能半帧，也可能十帧）。
`SSESplitter` 负责把字节流还原成一条条 `data:` 载荷；`StreamTranslator`
把「出口协议的事件流」经 IR 实时改写成「入口协议的帧」。

⛔ 不许整段缓冲：Agent 的流式回复一旦被攒到结束才发，等于把流式退化成
   一次性请求，长回复会先被客户端判超时。`feed()` 必须**立刻**返回可发送的帧。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from .ir import Collector, Event, Usage


def stream_terminal(protocol: str, data: str) -> bool:
    """传输完成只认所属协议的终帧，内容 stop_reason 不代表流已完整结束。"""
    if protocol == "openai":
        return data.strip() == "[DONE]"
    if protocol == "anthropic":
        try:
            payload = json.loads(data)
        except ValueError:
            return False
        return isinstance(payload, dict) and payload.get("type") == "message_stop"
    return False


class _PythonSSESplitter:
    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[str]:
        """喂入字节，返回**完整帧**的 data 载荷（多行 data 用换行拼接）。"""
        self._buf.extend(chunk)
        out: list[str] = []
        while True:
            i_lf = self._buf.find(b"\n\n")
            i_crlf = self._buf.find(b"\r\n\r\n")
            if i_lf < 0 and i_crlf < 0:
                break
            # 取**最早出现**的边界：只找 `\n\n` 会把前一帧的 `\r\n\r\n` 吞进
            # frame，让两帧的 data 行被拼成一条（两个事件静默消失）。
            if i_crlf >= 0 and (i_lf < 0 or i_crlf < i_lf):
                idx, sep = i_crlf, 4
            else:
                idx, sep = i_lf, 2
            frame = bytes(self._buf[:idx])
            del self._buf[: idx + sep]
            data = _data_of(frame)
            if data is not None:
                out.append(data)
        return out

    def flush(self) -> list[str]:
        if not self._buf:
            return []
        frame = bytes(self._buf)
        self._buf.clear()
        data = _data_of(frame)
        return [data] if data is not None else []


def _data_of(frame: bytes) -> str | None:
    lines: list[str] = []
    for raw in frame.split(b"\n"):
        line = raw.strip(b"\r")
        if line.startswith(b"data:"):
            value = line[5:]
            if value.startswith(b" "):
                value = value[1:]
            lines.append(value.decode("utf-8", "replace"))
    return "\n".join(lines) if lines else None


try:
    from orchestra_sse_kernel import SSESplitter
except ModuleNotFoundError as exc:
    if exc.name != "orchestra_sse_kernel":
        raise
    SSESplitter = _PythonSSESplitter


@dataclass
class StreamTranslator:
    """出口 codec 的事件 → 入口 codec 的帧，同时累计用量。"""

    outbound: object            # 上游协议 codec（有 decode_sse）
    inbound: object             # 客户端协议 codec（有 stream_renderer）
    model: str
    renderer: object
    splitter: SSESplitter = field(default_factory=SSESplitter)
    collector: Collector = field(default_factory=lambda: Collector(capture_parts=False))
    chain: object | None = None
    ctx: object | None = None
    _seen: int = 0
    complete: bool = False

    @classmethod
    def build(cls, outbound, inbound, model: str, chain=None, ctx=None) -> "StreamTranslator":
        renderer = inbound.stream_renderer(model)
        # 跨协议来源的推理块没有签名：Anthropic 官方会拒收回放的未签名 thinking，
        # 所以发给 Anthropic 客户端时整块丢弃（fail closed，不伪造签名）。
        if getattr(inbound, "protocol", "") == "anthropic" and getattr(
            outbound, "protocol", ""
        ) != "anthropic":
            renderer.drop_unsigned_thinking = True
        return cls(
            outbound=outbound,
            inbound=inbound,
            model=model,
            renderer=renderer,
            chain=chain,
            ctx=ctx,
        )

    def feed(self, chunk: bytes) -> list[bytes]:
        frames: list[bytes] = []
        for data in self.splitter.feed(chunk):
            frames.extend(self._one(data))
        return frames

    def finish(self) -> list[bytes]:
        frames: list[bytes] = []
        for data in self.splitter.flush():
            frames.extend(self._one(data))
        frames.extend(self.renderer.finish())
        return frames

    def _one(self, data: str) -> list[bytes]:
        self.complete = self.complete or stream_terminal(self.outbound.protocol, data)
        if data.strip() == "[DONE]":
            return []
        events: list[Event] = self.outbound.decode_sse(data)
        out: list[bytes] = []
        for ev in events:
            if self.chain is not None:
                ev = self.chain.event(self.ctx, ev) if self.ctx is not None else ev
                if ev is None:
                    continue
            self.collector.add(ev)
            self._seen += 1
            out.extend(self.renderer.feed(ev))
        return out

    @property
    def usage(self) -> Usage:
        return self.collector.usage

    @property
    def saw_usage(self) -> bool:
        return self.collector.saw_usage

    @property
    def saw_events(self) -> bool:
        return self._seen > 0
