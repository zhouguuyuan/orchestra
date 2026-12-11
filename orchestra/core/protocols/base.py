"""协议 codec 的公共契约。

一个 codec 只做四件事，且**只碰自己的协议**：

1. `read(body)`    —— 入站 JSON → IR
2. `build(req, m)` —— IR → 出站 JSON（上游要的形状）
3. `read_response(payload)` / `decode_sse(data)` —— 上游回复 → IR（Result / 事件）
4. `render(result, m)` / `render_stream(events, m)` —— IR → 客户端要的形状

⛔ codec 里不许出现路由、额度、重试、日志。它们全是纯函数式转换，
   这样才能被单测直接喂 JSON 断言，而不用起进程。
"""
from __future__ import annotations

import json
from typing import Iterable, Iterator

from ..ir import Request, Result


class Codec:
    protocol: str = ""

    # ------------------------------------------------------------------ 入站

    def read(self, body: dict) -> Request:
        raise NotImplementedError

    def build(self, req: Request, model: str) -> dict:
        raise NotImplementedError

    # ------------------------------------------------------------------ 出站

    def read_response(self, payload: dict) -> Result:
        raise NotImplementedError

    def decode_sse(self, data: str) -> list:
        """一条 SSE 的 data 载荷 → IR 事件列表。`[DONE]` 返回空列表。"""
        raise NotImplementedError

    def render(self, result: Result, model: str) -> dict:
        raise NotImplementedError

    def render_stream(self, events: Iterable, model: str) -> Iterator[bytes]:
        raise NotImplementedError


def sse_frame(obj: dict, event: str | None = None) -> bytes:
    """拼一条 SSE 帧。OpenAI 不带 event 名，Anthropic 带。"""
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")


def sse_done() -> bytes:
    return b"data: [DONE]\n\n"


def stop_to_ir(raw: str | None) -> str:
    """各家的结束词 → IR 的 `StopReason`。认不出就原样放 `stop_raw`。"""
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
