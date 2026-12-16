"""Streaming SSE framing and cross-protocol translation.

Upstream chunks do not necessarily align to SSE frames; a chunk may contain half a frame or ten.
`SSESplitter` reconstructs individual `data:` payloads; `StreamTranslator`
rewrites outbound protocol events into inbound protocol frames in realtime through IR.

Never buffer the whole response: delaying Agent output until stream completion turns streaming
   into a nonstreaming request and can cause client timeouts on long responses. `feed()` must return sendable frames immediately.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from _orchestra_sse_kernel import SSESplitter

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


@dataclass
class StreamTranslator:
    """Outbound codec events to inbound codec frames, accumulating usage."""

    outbound: object            # Upstream codec with decode_sse
    inbound: object             # Client codec with stream_renderer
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
        # Cross-protocol reasoning has no valid signature; Anthropic rejects replay of unsigned thinking.
        # Omit the entire block for Anthropic clients: fail closed without inventing signatures.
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
