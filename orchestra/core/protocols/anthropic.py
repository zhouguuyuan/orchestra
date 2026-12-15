"""Anthropic Messages 协议 codec。

四个方向都是**纯转换**，不碰路由/额度/重试：

- `read` / `build`：客户端 body ↔ IR
- `read_response` / `decode_sse`：上游回复 → IR
- `render` / `render_stream`：IR → 客户端要的 JSON / SSE

同协议直通不走这里（引擎直接转发字节），所以本模块只需要把语义翻译对，
不必复刻 Anthropic 的每一个厂商怪癖；认不出的字段由 `Request.raw` 原样兜底。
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

# Anthropic 自己认的 stop_reason。render 时 `stop_raw` 落在这里就优先用原文。
_ANTHROPIC_STOP_REASONS = {
    "end_turn",
    "max_tokens",
    "stop_sequence",
    "tool_use",
    "refusal",
    "pause_turn",
}

# 请求没带 max_tokens 时的兜底（Anthropic Messages 必填）。
_DEFAULT_MAX_TOKENS = 4096


# ---------------------------------------------------------------- 通用小工具


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _usage_from(data: dict | None, *, output: bool = True) -> Usage | None:
    """Anthropic usage 字段 → IR Usage。

    `message_start` 只上报输入侧（output_tokens 在真实流里是占位值），
    因此用 `output=False` 把这部分清零，避免把占位值当成最终输出量。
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
    """IR image Part → Anthropic image 内容块（base64 或 url）。"""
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


# ---------------------------------------------------------------- 入站：JSON → IR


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
    """system 可以是字符串，也可以是 text 块列表。"""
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
    """content 支持字符串及 text/image/tool_reference 块列表。

    引用转成包含工具名的 JSON 文本；跨到 Chat 时函数 schema 已全量提供。
    IR 的 tool_result 只有一个文本槽 + 一张图的字段；多图时保留第一张，
    完整原文仍在 `Request.raw` 里。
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
                # Chat 没有引用展开机制，但已收到全部函数定义；保留搜索命中的身份。
                name = item.get("tool_name", item.get("name"))
                if not isinstance(name, str) or not name:
                    raise ValueError("tool_reference 需要非空的 tool_name")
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
        # IR 没有 redacted 槽位：把密文放进 data，render 时按同一约定还原。
        return Part("thinking", data=block.get("data", ""))
    return None


def _read_tool_choice(tool_choice: Any) -> dict:
    """Anthropic tool_choice → IR 的 auto / none / required / {name}。"""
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


# ---------------------------------------------------------------- 出站：IR → JSON


def _render_part(part: Part) -> dict | None:
    """一个 IR Part → Anthropic 内容块；空文本等不可表达的内容返回 None。"""
    if part.kind == "text":
        # Anthropic 拒绝空 text 块。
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
        # data 是 redacted_thinking 的密文（read() 的约定）。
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
    # file 等 IR 专有块在 Anthropic Messages 里没有直接对应，丢弃。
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
        # 已经是 Anthropic 原样形状：直接透传。
        return dict(tool_choice)
    return None


# ---------------------------------------------------------------- codec


class AnthropicCodec(Codec):
    protocol = "anthropic"

    # ------------------------------------------------------------ 请求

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
            # Anthropic 的 user/assistant 必须交替；OpenAI 的多个 tool 消息会
            # 渲染成连续 user ⇒ 必须并进同一条，否则上游直接 400。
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

    # ------------------------------------------------------------ 上游回复

    def read_response(self, payload: dict) -> Result:
        """一次性回复 → 事件序列 → Collector。

        与流式共用同一条折叠路径，用量/结束原因的结算口径不会分叉。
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
                # IR 没有 redacted 事件：开一个 thinking 块，把密文放到 data。
                collector.add(Event("thinking_start"))
                if collector.parts:
                    collector.parts[-1].data = block.get("data", "")
            elif kind == "tool_use":
                collector.add(
                    Event(
                        "tool_start",
                        # 请求侧可能把客户端 id 编码过；上游若原样回传，解回原 id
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
            # 其他厂商块在 IR 里没有槽位，跳过；原文仍在调用方手里。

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
                # 正常流在 start 里给 `input: {}`，真正的参数走 input_json_delta；
                # 只有上游直接给了非空 input 才在这里补一条。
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
            # 块的边界由下一条 text/thinking/tool_start 事件隐式收口。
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

    # ------------------------------------------------------------ 客户端回复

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
        """流式渲染的便捷入口：逐个事件喂给有状态渲染器，边收边发。"""
        renderer = AnthropicStreamRenderer(model)
        for event in events:
            yield from renderer.feed(event)
        yield from renderer.finish()

    def stream_renderer(self, model: str) -> "AnthropicStreamRenderer":
        """引擎实时翻译用：一条事件进、一批帧出。"""
        return AnthropicStreamRenderer(model)


class AnthropicStreamRenderer:
    """有状态 Anthropic SSE 渲染器。

    为什么要拆出来：跨协议转发时引擎拿到的是**上游事件流**，它需要
    「收到一件事就立刻发一批帧」，而不是等整条流结束再统一渲染。
    `feed()` 只追加、不回写已经发过的帧；`finish()` 只负责收口。

    帧顺序（与 `render_stream` 完全一致）：
    message_start → 每个块的 content_block_start/delta*/content_block_stop
    → message_delta → message_stop
    """

    def __init__(self, model: str) -> None:
        self.model = model
        self.usage = Usage()
        self.message_id = ""
        self.started = False
        self.finished = False
        self.errored = False
        self.current: str | None = None  # 当前打开的块类型
        self.index = -1  # 当前块的 index
        self.stop_reason = "end_turn"
        # 跨协议来源没有签名：Anthropic 官方会校验签名，伪造的 thinking 一旦
        # 被客户端回放就会被 400。跨协议时置 True，整块推理不发给客户端。
        self.drop_unsigned_thinking = False
        # 并行工具调用：index → (id, name) / 参数片段 / 出现顺序。
        # Anthropic 的 content block 必须逐个连续输出，而 OpenAI 的参数按 index
        # 交错到达 ⇒ 先缓存，finish() 时按顺序各发一个完整块。
        self._tool_meta: dict[int, tuple[str, str]] = {}
        self._tool_args: dict[int, list[str]] = {}
        self._tool_order: list[int] = []

    # ------------------------------------------------------------ 内部状态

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

    # ------------------------------------------------------------ 对外接口

    def feed(self, event: Event) -> list[bytes]:
        """喂一个 IR 事件，返回**现在就该发**的 SSE 帧。"""
        if self.finished:
            return []

        if event.kind == "start":
            self.message_id = event.id or self.message_id
            # ⛔ 不覆盖构造时传入的公开模型名：上游 wire model（如 deepseek-reasoner）
            # 不该泄漏给客户端；非流式 render() 用的就是公开别名。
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

        # 报错之后上游可能还有残帧，一律不再发给客户端。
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
            # 只做块边界；空推理块不发，等真的来了文本/签名再开块。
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
                # 并行调用：只登记，等 finish() 按顺序各发一个完整块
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
            # Event.tool_args 一般带 JSON 片段原文；若调用方塞的是
            # dict/list，就在这里序列化。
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
            # 裸 stop（例如 message_stop 解码出来的）不该把已有 stop_reason 覆盖成 end_turn
            if not event.stop and not event.text:
                return frames
            raw = event.text if event.text in _ANTHROPIC_STOP_REASONS else ""
            self.stop_reason = raw or IR_TO_ANTHROPIC_STOP.get(
                event.stop or "end_turn", "end_turn"
            )
        # 未知事件类型忽略。

        return frames

    def _flush_indexed_tools(self) -> list[bytes]:
        """把缓存的并行工具调用逐个发成完整的 content block（顺序 = 首次出现）。"""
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
        """收口：关掉未闭合的块，补 message_delta / message_stop（幂等）。"""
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
