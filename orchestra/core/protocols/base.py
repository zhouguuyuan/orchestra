"""Shared protocol codec contract.

A codec performs four operations, touching only its own protocol:

1. `read(body)`    -- inbound JSON -> IR
2. `build(req, m)` -- IR -> outbound JSON in the upstream format
3. `read_response(payload)` / `decode_sse(data)` -- upstream response -> IR Result/events
4. `render(result, m)` / `render_stream(events, m)` -- IR -> client format

Codecs contain no routing, quota, retries or logging. Keep conversions pure
so tests can feed JSON and assert results without starting processes.
"""
from __future__ import annotations

import json
from typing import Iterable, Iterator

from ..ir import Request, Result


class Codec:
    protocol: str = ""

    # ------------------------------------------------------------------ Inbound

    def read(self, body: dict) -> Request:
        raise NotImplementedError

    def build(self, req: Request, model: str) -> dict:
        raise NotImplementedError

    # ------------------------------------------------------------------ Outbound

    def read_response(self, payload: dict) -> Result:
        raise NotImplementedError

    def decode_sse(self, data: str) -> list:
        """One SSE data payload to a list of IR events. `[DONE]` returns an empty list."""
        raise NotImplementedError

    def render(self, result: Result, model: str) -> dict:
        raise NotImplementedError

    def render_stream(self, events: Iterable, model: str) -> Iterator[bytes]:
        raise NotImplementedError


def sse_frame(obj: dict, event: str | None = None) -> bytes:
    """Build one SSE frame. OpenAI omits event names; Anthropic includes them."""
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")


def sse_done() -> bytes:
    return b"data: [DONE]\n\n"


def stop_to_ir(raw: str | None) -> str:
    """Vendor finish markers to IR `StopReason`. Preserve unrecognized values in `stop_raw`."""
    if raw in (None, ""):
        return "end_turn"
    return {
        # Anthropic
        "end_turn": "end_turn",
        "max_tokens": "max_tokens",
        "tool_use": "tool_use",
        "stop_sequence": "stop_sequence",
        "refusal": "refusal",
        # OpenAI
        "stop": "end_turn",
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "function_call": "tool_use",
        "content_filter": "refusal",
    }.get(raw, "end_turn")


IR_TO_ANTHROPIC_STOP = {
    "end_turn": "end_turn",
    "max_tokens": "max_tokens",
    "tool_use": "tool_use",
    "stop_sequence": "stop_sequence",
    "refusal": "refusal",
    "error": "end_turn",
}

IR_TO_OPENAI_FINISH = {
    "end_turn": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "stop_sequence": "stop",
    "refusal": "content_filter",
    "error": "stop",
}
