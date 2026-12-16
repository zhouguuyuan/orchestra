"""Anthropic Messages codec.

All four directions are pure conversions without routing, quota or retries:

- `read` / `build`: client body <-> IR
- `read_response` / `decode_sse`: upstream response -> IR
- `render` / `render_stream`: IR -> client JSON / SSE

Same-protocol passthrough bypasses this module, forwarding bytes directly. Translate semantics correctly
rather than reproducing every vendor-specific behavior; unknown fields fall back to `Request.raw` without modification.
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Iterable, Iterator

from ...types import parse_token_count
from ..ir import (
    Collector,
    Event,
    Message,
    Part,
    Request,
    Result,
    ThinkingSpec,
    Tool,
    Usage,
)
from ..tools import from_anthropic_id
from .base import (
    IR_TO_ANTHROPIC_STOP,
    Codec,
    sse_frame,
    stop_to_ir,
)

# Anthropic-supported stop_reason values. Prefer the original during rendering when `stop_raw` is in this set.
_ANTHROPIC_STOP_REASONS = {
    "end_turn",
    "max_tokens",
    "stop_sequence",
    "tool_use",
    "refusal",
    "pause_turn",
}

# Fallback when max_tokens is absent; Anthropic Messages requires it.
_DEFAULT_MAX_TOKENS = 4096


# ---------------------------------------------------------------- Shared helpers


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _usage_from(data: dict | None, *, output: bool = True) -> Usage | None:
    """Anthropic usage fields to IR Usage.

    `message_start` reports input only; output_tokens is a placeholder in real streams,
    so use `output=False` to clear that value rather than treating it as final output usage.
    """
    data = data or {}

    def count(key: str) -> int:
        value = data.get(key)
        return parse_token_count(value)

    try:
        return Usage(
            input=count("input_tokens"),
            output=count("output_tokens") if output else 0,
            cache_read=count("cache_read_input_tokens"),
            cache_write=count("cache_creation_input_tokens"),
        )
    except (TypeError, ValueError, OverflowError):
        return None


def _render_usage(usage: Usage) -> dict:
    return {
        "input_tokens": usage.input,
        "output_tokens": usage.output,
        "cache_read_input_tokens": usage.cache_read,
        "cache_creation_input_tokens": usage.cache_write,
    }


def _image_block(part: Part) -> dict:
    """IR image Part to Anthropic image block, using base64 or URL."""
    if part.url:
        return {"type": "image", "source": {"type": "url", "url": part.url}}
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": part.media_type,
            "data": part.data,
        },
    }


def _render_stop(result: Result) -> str:
    if result.stop_raw in _ANTHROPIC_STOP_REASONS:
        return result.stop_raw
    return IR_TO_ANTHROPIC_STOP.get(result.stop, "end_turn")


# ---------------------------------------------------------------- Inbound: JSON -> IR


def _read_image(block: dict) -> Part:
    source = block.get("source") or {}
    if source.get("type") == "url":
        return Part("image", url=source.get("url", ""))
    return Part(
        "image",
        media_type=source.get("media_type", ""),
        data=source.get("data", ""),
    )


def _read_system(system: Any) -> list[Part]:
    """system accepts a string or text-block list."""
    if isinstance(system, str):
        return [Part("text", text=system)] if system else []
    if not isinstance(system, list):
        return []
    parts: list[Part] = []
    for block in system:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(Part("text", text=block.get("text", "")))
    return parts


def _read_tool_result(block: dict) -> Part:
    """content accepts strings and lists of text/image/tool_reference blocks.

    Represent references as JSON text containing tool names; Chat already receives complete function schemas.
    IR tool_result has one text slot and one image; retain the first image when several are present,
    while the complete original remains in `Request.raw`.
    """
    part = Part(
        "tool_result",
        call_id=block.get("tool_use_id", ""),
        is_error=bool(block.get("is_error", False)),
    )
    content = block.get("content")
    if isinstance(content, str):
        part.text = content
    elif isinstance(content, list):
        texts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                texts.append(item.get("text", ""))
            elif item.get("type") == "tool_reference":
                # Chat has no reference expansion but receives all function definitions; retain search-result identity.
                name = item.get("tool_name", item.get("name"))
                if not isinstance(name, str) or not name:
                    raise ValueError("tool_reference requires a nonempty tool_name")
                texts.append(json.dumps({"type": "tool_reference", "tool_name": name}, ensure_ascii=False))
            elif item.get("type") == "image" and not part.data and not part.url:
                image = _read_image(item)
                part.media_type = image.media_type
                part.data = image.data
                part.url = image.url
        part.text = "".join(texts)
    return part


def _read_block(block: dict) -> Part | None:
    kind = block.get("type")
    if kind == "text":
        return Part("text", text=block.get("text", ""))
    if kind == "image":
        return _read_image(block)
    if kind == "tool_use":
        return Part(
            "tool_call",
            id=block.get("id", ""),
            name=block.get("name", ""),
            args=block.get("input"),
        )
    if kind == "tool_result":
        return _read_tool_result(block)
    if kind == "thinking":
        return Part(
            "thinking",
            text=block.get("thinking", ""),
            signature=block.get("signature", ""),
        )
    if kind == "redacted_thinking":
        # IR has no redacted slot: retain ciphertext in data and restore using the same rendering convention.
        return Part("thinking", data=block.get("data", ""))
    return None


def _read_tool_choice(tool_choice: Any) -> dict:
    """Anthropic tool_choice to IR auto / none / required / {name}."""
    if not isinstance(tool_choice, dict):
        return {}
    kind = tool_choice.get("type")
    if kind in ("auto", "none"):
        return {"type": kind}
    if kind == "any":
        return {"type": "required"}
    if kind == "tool" and tool_choice.get("name"):
        return {"name": tool_choice["name"]}
    return {}


# ---------------------------------------------------------------- Outbound: IR -> JSON


def _render_part(part: Part) -> dict | None:
    """One IR Part to Anthropic block; return None for unrepresentable content, including empty text."""
    if part.kind == "text":
        # Anthropic rejects empty text blocks.
        return {"type": "text", "text": part.text} if part.text else None
    if part.kind == "image":
        return _image_block(part)
    if part.kind == "tool_call":
        return {
            "type": "tool_use",
            "id": part.id,
            "name": part.name,
            "input": part.args if part.args is not None else {},
        }
    if part.kind == "tool_result":
        blocks: list[dict] = []
        if part.text:
            blocks.append({"type": "text", "text": part.text})
        if part.media_type or part.url:
            blocks.append(_image_block(part))
        return {
            "type": "tool_result",
            "tool_use_id": part.call_id,
            "content": blocks if blocks else "",
            "is_error": part.is_error,
        }
    if part.kind == "thinking":
        # data contains redacted_thinking ciphertext by the read() convention.
        if part.data and not part.text:
            return {"type": "redacted_thinking", "data": part.data}
        if not part.text and not part.signature:
            return None
        block = {"type": "thinking", "thinking": part.text}
        if part.signature:
            block["signature"] = part.signature
        return block
    if part.kind == "provider_block" and part.raw.get("type") in {"server_tool_use", "web_search_tool_result"}:
        return dict(part.raw)
    # Omit IR-specific blocks such as file, which have no direct Anthropic Messages equivalent.
    return None


def _build_tool_choice(tool_choice: dict) -> dict | None:
    if not tool_choice:
        return None
    if tool_choice.get("name"):
        return {"type": "tool", "name": tool_choice["name"]}
    kind = tool_choice.get("type")
    if kind in ("auto", "none"):
        return {"type": kind}
    if kind == "required":
        return {"type": "any"}
    if kind in ("tool", "any"):
        # Already in the original Anthropic shape: pass through.
        return dict(tool_choice)
    return None


# ---------------------------------------------------------------- codec


class AnthropicCodec(Codec):
    protocol = "anthropic"

    # ------------------------------------------------------------ Requests

    def read(self, body: dict) -> Request:
        req = Request(raw=body)
        req.system = _read_system(body.get("system"))

        for raw_message in body.get("messages") or []:
            if not isinstance(raw_message, dict):
                continue
            content = raw_message.get("content")
            parts: list[Part] = []
            if isinstance(content, str):
                parts.append(Part("text", text=content))
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        part = _read_block(block)
                        if part is not None:
                            parts.append(part)
            req.messages.append(Message(raw_message.get("role", "user"), parts))

        for raw_tool in body.get("tools") or []:
            if not isinstance(raw_tool, dict) or not raw_tool.get("name"):
                continue
            req.tools.append(
                Tool(
                    name=raw_tool["name"],
                    description=raw_tool.get("description", ""),
                    schema=raw_tool.get("input_schema") or {},
                )
            )

        req.max_tokens = body.get("max_tokens")
        req.temperature = body.get("temperature")
        req.top_p = body.get("top_p")
        req.top_k = body.get("top_k")
        stop_sequences = body.get("stop_sequences")
        req.stop = [str(s) for s in stop_sequences] if isinstance(stop_sequences, list) else []
        req.stream = bool(body.get("stream", False))

        thinking = body.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") == "enabled":
            req.thinking = ThinkingSpec(budget_tokens=_int(thinking.get("budget_tokens")))

        req.metadata = dict(body.get("metadata") or {})
        req.tool_choice = _read_tool_choice(body.get("tool_choice"))
        return req

    def build(self, req: Request, model: str) -> dict:
        body: dict[str, Any] = {"model": model}

        system = [
            block
            for block in (_render_part(part) for part in req.system if part.kind == "text")
            if block is not None
        ]
        if system:
            body["system"] = system[0]["text"] if len(system) == 1 else system

        messages: list[dict] = []
        for message in req.messages:
            has_tool_result = any(part.kind == "tool_result" for part in message.parts)
            role = "user" if has_tool_result or message.role == "tool" else message.role
            content = [block for block in (_render_part(p) for p in message.parts) if block is not None]
            if not content:
                continue
            # Anthropic requires alternating user/assistant turns. Multiple OpenAI tool messages
            # become consecutive user messages; merge them to avoid an upstream 400.
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"].extend(content)
            else:
                messages.append({"role": role, "content": content})
        body["messages"] = messages

        if req.tools:
            body["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.schema or {"type": "object", "properties": {}},
                }
                for tool in req.tools
            ]

        body["max_tokens"] = (
            req.max_tokens if req.max_tokens is not None else _DEFAULT_MAX_TOKENS
        )
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if req.top_p is not None:
            body["top_p"] = req.top_p
        if req.top_k is not None:
            body["top_k"] = req.top_k
        if req.stop:
            body["stop_sequences"] = list(req.stop)
        body["stream"] = bool(req.stream)

        if req.thinking is not None and req.thinking.budget_tokens > 0:
            body["thinking"] = {
                "type": "enabled",
                "budget_tokens": req.thinking.budget_tokens,
            }
        if req.metadata:
            body["metadata"] = dict(req.metadata)

        tool_choice = _build_tool_choice(req.tool_choice)
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
        return body

    # ------------------------------------------------------------ Upstream responses

    def read_response(self, payload: dict) -> Result:
        """Nonstreaming response -> event sequence -> Collector.

        Share the streaming collection path so usage and finish-reason settlement cannot diverge.
        """
        collector = Collector()
        collector.add(
            Event(
                "start",
                id=payload.get("id", ""),
                model=payload.get("model", ""),
                usage=(
                    _usage_from(payload["usage"], output=False)
                    if isinstance(payload.get("usage"), dict) else None
                ),
            )
        )

        for block in payload.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                collector.add(Event("text", text=block.get("text", "")))
            elif kind == "thinking":
                collector.add(Event("thinking_start"))
                if block.get("thinking"):
                    collector.add(Event("thinking", text=block["thinking"]))
                if block.get("signature"):
                    collector.add(Event("signature", text=block["signature"]))
            elif kind == "redacted_thinking":
                # IR has no redacted event: start a thinking block and retain ciphertext in data.
                collector.add(Event("thinking_start"))
                if collector.parts:
                    collector.parts[-1].data = block.get("data", "")
            elif kind == "tool_use":
                collector.add(
                    Event(
                        "tool_start",
                        # The request may encode client IDs; decode original IDs if upstream returns them unchanged.
                        id=from_anthropic_id(block.get("id", "")),
                        name=block.get("name", ""),
                    )
                )
                collector.add(
                    Event(
                        "tool_args",
                        text=json.dumps(block.get("input", {}), ensure_ascii=False),
                    )
                )
            # Skip other vendor blocks without IR slots; the caller still retains their originals.

        raw_stop = payload.get("stop_reason")
        collector.add(Event("stop", stop=stop_to_ir(raw_stop), text=raw_stop or ""))
        if isinstance(payload.get("usage"), dict):
            collector.add(Event("usage", usage=_usage_from(payload["usage"])))
        return collector.finish()

    def decode_sse(self, data: str) -> list[Event]:
        text = (data or "").strip()
        if not text or text == "[DONE]":
            return []
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return []
        if not isinstance(obj, dict):
            return []

        kind = obj.get("type")

        if kind == "message_start":
            message = obj.get("message") or {}
            has_usage = isinstance(message.get("usage"), dict)
            usage = _usage_from(message["usage"], output=False) if has_usage else None
            events = [
                Event(
                    "start",
                    id=message.get("id", ""),
                    model=message.get("model", ""),
                    usage=usage,
                )
            ]
            if has_usage and usage is None:
                events.append(Event("usage"))
            return events

        if kind == "content_block_start":
            block = obj.get("content_block") or {}
            block_type = block.get("type")
            if block_type == "text":
                return [Event("text", text=block.get("text", ""))]
            if block_type == "thinking":
                events = [Event("thinking_start")]
                if block.get("thinking"):
                    events.append(Event("thinking", text=block["thinking"]))
                return events
            if block_type == "tool_use":
                events = [
                    Event(
                        "tool_start",
                        id=from_anthropic_id(block.get("id", "")),
                        name=block.get("name", ""),
                    )
                ]
                # Normal streams send `input: {}`at start; actual arguments arrive through input_json_delta.
                # Add an argument event here only when upstream supplied nonempty input directly.
                if block.get("input"):
                    events.append(
                        Event(
                            "tool_args",
                            text=json.dumps(block["input"], ensure_ascii=False),
                        )
                    )
                return events
            return []

        if kind == "content_block_delta":
            delta = obj.get("delta") or {}
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                return [Event("text", text=delta.get("text", ""))]
            if delta_type == "thinking_delta":
                return [Event("thinking", text=delta.get("thinking", ""))]
            if delta_type == "input_json_delta":
                return [Event("tool_args", text=delta.get("partial_json", ""))]
            if delta_type == "signature_delta":
                return [Event("signature", text=delta.get("signature", ""))]
            return []

        if kind == "content_block_stop":
            # The next text/thinking/tool_start event implicitly closes the current block.
            return []

        if kind == "message_delta":
            events: list[Event] = []
            raw_stop = (obj.get("delta") or {}).get("stop_reason")
            if raw_stop:
                events.append(
                    Event("stop", stop=stop_to_ir(raw_stop), text=raw_stop)
                )
            usage = obj.get("usage")
            if isinstance(usage, dict):
                events.append(Event("usage", usage=_usage_from(usage)))
            return events

        if kind == "message_stop":
            return [Event("stop")]

        if kind == "ping":
            return [Event("alive")]

        if kind == "error":
            error = obj.get("error") or {}
            return [
                Event(
                    "error",
                    status=_int(obj.get("status")),
                    code=error.get("type", ""),
                    text=error.get("message", ""),
                )
            ]

        return []

    # ------------------------------------------------------------ Client responses

    def render(self, result: Result, model: str) -> dict:
        content = [
            block for block in (_render_part(part) for part in result.parts) if block is not None
        ]
        return {
            "id": result.id or f"msg_{uuid.uuid4().hex}",
            "type": "message",
            "role": "assistant",
            "model": model or result.model,
            "content": content,
            "stop_reason": _render_stop(result),
            "stop_sequence": None,
            "usage": _render_usage(result.usage),
        }

    def render_stream(self, events: Iterable[Event], model: str) -> Iterator[bytes]:
        """Convenient streaming renderer: feed events individually and emit frames as they arrive."""
        renderer = AnthropicStreamRenderer(model)
        for event in events:
            yield from renderer.feed(event)
        yield from renderer.finish()

    def stream_renderer(self, model: str) -> "AnthropicStreamRenderer":
        """For realtime engine translation: one event in, a batch of frames out."""
        return AnthropicStreamRenderer(model)


class AnthropicStreamRenderer:
    """Stateful Anthropic SSE renderer.

    Cross-protocol forwarding receives an upstream event stream and must emit frames immediately,
    rather than waiting until the complete stream ends.
    `feed()` appends without rewriting frames already sent; `finish()` closes the stream.

    Frame order, identical to `render_stream`:
    message_start -> content_block_start/delta*/content_block_stop for each block
    → message_delta → message_stop
    """

    def __init__(self, model: str) -> None:
        self.model = model
        self.usage = Usage()
        self.message_id = ""
        self.started = False
        self.finished = False
        self.errored = False
        self.current: str | None = None  # Currently open block type
        self.index = -1  # Current block index
        self.stop_reason = "end_turn"
        # Cross-protocol reasoning has no valid signature. Anthropic validates signatures and rejects
        # fabricated thinking replay with 400. Set True across protocols to omit the reasoning block.
        self.drop_unsigned_thinking = False
        # Parallel calls: index -> (id, name) / argument fragments / appearance order.
        # Anthropic requires sequential complete content blocks, but OpenAI arguments arrive interleaved
        # by index. Buffer them and emit complete blocks in order at finish().
        self._tool_meta: dict[int, tuple[str, str]] = {}
        self._tool_args: dict[int, list[str]] = {}
        self._tool_order: list[int] = []

    # ------------------------------------------------------------ Internal state

    def _merge_usage(self, value: Usage | None) -> None:
        if value is None:
            return
        from ..usage import merge_max

        merge_max(self.usage, value)

    def _start(self) -> list[bytes]:
        if self.started:
            return []
        self.started = True
        self.message_id = self.message_id or f"msg_{uuid.uuid4().hex}"
        self._initial_usage = _render_usage(self.usage)
        return [
            sse_frame(
                {
                    "type": "message_start",
                    "message": {
                        "id": self.message_id,
                        "type": "message",
                        "role": "assistant",
                        "model": self.model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": self.usage.input,
                            "output_tokens": 0,
                            "cache_read_input_tokens": self.usage.cache_read,
                            "cache_creation_input_tokens": self.usage.cache_write,
                        },
                    },
                },
                "message_start",
            )
        ]

    def _close_block(self) -> list[bytes]:
        if self.current is None:
            return []
        self.current = None
        return [
            sse_frame(
                {"type": "content_block_stop", "index": self.index},
                "content_block_stop",
            )
        ]

    def _open_block(self, kind: str, block: dict) -> list[bytes]:
        frames = self._close_block()
        self.index += 1
        self.current = kind
        frames.append(
            sse_frame(
                {
                    "type": "content_block_start",
                    "index": self.index,
                    "content_block": block,
                },
                "content_block_start",
            )
        )
        return frames

    @staticmethod
    def _thinking_block() -> dict:
        return {"type": "thinking", "thinking": "", "signature": ""}

    # ------------------------------------------------------------ Public interface

    def feed(self, event: Event) -> list[bytes]:
        """Feed one IR event and return SSE frames ready to send now."""
        if self.finished:
            return []

        if event.kind == "start":
            self.message_id = event.id or self.message_id
            # Retain the public model name supplied at construction; never expose upstream wire models
            # such as deepseek-reasoner to the client. Nonstreaming render() also uses the public alias.
            self._merge_usage(event.usage)
            return self._start()

        if event.kind == "alive":
            return [sse_frame({"type": "ping"}, "ping")]

        if event.kind == "error":
            frames = self._close_block() if self.started else []
            self.errored = True
            frames.append(
                sse_frame(
                    {
                        "type": "error",
                        "error": {
                            "type": event.code or "api_error",
                            "message": event.text or "upstream error",
                        },
                    },
                    "error",
                )
            )
            return frames

        # Ignore residual upstream frames after an error.
        if self.errored:
            return []

        frames = self._start()

        if event.kind == "text":
            if not event.text:
                return frames
            if self.current != "text":
                frames += self._open_block("text", {"type": "text", "text": ""})
            frames.append(
                sse_frame(
                    {
                        "type": "content_block_delta",
                        "index": self.index,
                        "delta": {"type": "text_delta", "text": event.text},
                    },
                    "content_block_delta",
                )
            )
        elif event.kind == "provider_block":
            if event.raw.get("type") in {"server_tool_use", "web_search_tool_result"}:
                frames += self._open_block("provider_block", dict(event.raw))
                frames += self._close_block()
        elif event.kind == "thinking_start":
            if self.drop_unsigned_thinking:
                return frames
            # Establish block boundaries only; defer empty reasoning blocks until text/signature actually arrives.
            frames += self._close_block()
        elif event.kind == "thinking":
            if self.drop_unsigned_thinking or not event.text:
                return frames
            if self.current != "thinking":
                frames += self._open_block("thinking", self._thinking_block())
            frames.append(
                sse_frame(
                    {
                        "type": "content_block_delta",
                        "index": self.index,
                        "delta": {"type": "thinking_delta", "thinking": event.text},
                    },
                    "content_block_delta",
                )
            )
        elif event.kind == "signature":
            if self.drop_unsigned_thinking or not event.text:
                return frames
            if self.current != "thinking":
                frames += self._open_block("thinking", self._thinking_block())
            frames.append(
                sse_frame(
                    {
                        "type": "content_block_delta",
                        "index": self.index,
                        "delta": {"type": "signature_delta", "signature": event.text},
                    },
                    "content_block_delta",
                )
            )
        elif event.kind == "tool_start":
            if event.index >= 0:
                # Register parallel calls now; finish() emits complete blocks in order.
                self._tool_meta[event.index] = (event.id, event.name)
                if event.index not in self._tool_args:
                    self._tool_args[event.index] = []
                    self._tool_order.append(event.index)
                return frames
            frames += self._open_block(
                "tool_call",
                {
                    "type": "tool_use",
                    "id": event.id or f"toolu_{uuid.uuid4().hex}",
                    "name": event.name,
                    "input": {},
                },
            )
        elif event.kind == "tool_args":
            if event.index >= 0:
                self._tool_args.setdefault(event.index, []).append(event.text)
                if event.index not in self._tool_order:
                    self._tool_order.append(event.index)
                return frames
            # Event.tool_args usually contains raw JSON fragments; if the caller supplies
            # dict/list, serialize it here.
            fragment = event.text
            if isinstance(fragment, str):
                if not fragment:
                    return frames
            else:
                fragment = json.dumps(fragment, ensure_ascii=False)
            if self.current != "tool_call":
                frames += self._open_block(
                    "tool_call",
                    {
                        "type": "tool_use",
                        "id": f"toolu_{uuid.uuid4().hex}",
                        "name": event.name,
                        "input": {},
                    },
                )
            frames.append(
                sse_frame(
                    {
                        "type": "content_block_delta",
                        "index": self.index,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": fragment,
                        },
                    },
                    "content_block_delta",
                )
            )
        elif event.kind == "usage":
            self._merge_usage(event.usage)
        elif event.kind == "stop":
            # A bare stop, such as decoded message_stop, must not replace an existing stop_reason with end_turn.
            if not event.stop and not event.text:
                return frames
            raw = event.text if event.text in _ANTHROPIC_STOP_REASONS else ""
            self.stop_reason = raw or IR_TO_ANTHROPIC_STOP.get(
                event.stop or "end_turn", "end_turn"
            )
        # Ignore unknown event types.

        return frames

    def _flush_indexed_tools(self) -> list[bytes]:
        """Emit buffered parallel tool calls as complete content blocks in first-appearance order."""
        frames: list[bytes] = []
        for idx in self._tool_order:
            tid, name = self._tool_meta.get(idx, ("", ""))
            frames += self._open_block(
                "tool_call",
                {
                    "type": "tool_use",
                    "id": tid or f"toolu_{uuid.uuid4().hex}",
                    "name": name,
                    "input": {},
                },
            )
            payload = "".join(self._tool_args.get(idx, []))
            if payload:
                frames.append(
                    sse_frame(
                        {
                            "type": "content_block_delta",
                            "index": self.index,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": payload,
                            },
                        },
                        "content_block_delta",
                    )
                )
        self._tool_meta.clear()
        self._tool_args.clear()
        self._tool_order.clear()
        return frames

    def finish(self) -> list[bytes]:
        """Close open blocks and append message_delta / message_stop; idempotent."""
        if self.finished:
            return []
        self.finished = True
        if self.errored:
            return []

        frames = self._start()
        frames += self._flush_indexed_tools()
        frames += self._close_block()
        usage = {"output_tokens": self.usage.output}
        for key, value in _render_usage(self.usage).items():
            if key != "output_tokens" and value != self._initial_usage[key]:
                usage[key] = value
        frames.append(
            sse_frame(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": self.stop_reason, "stop_sequence": None},
                    "usage": usage,
                },
                "message_delta",
            )
        )
        frames.append(sse_frame({"type": "message_stop"}, "message_stop"))
        return frames
