"""OpenAI Chat Completions codec.

Wire shape: `messages` array plus `tools`; streaming emits a sequence of `chat.completion.chunk`,
with a final frame `data: [DONE]`. This module performs pure conversion between IR and that wire shape.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Iterable, Iterator

from ...types import parse_token_count
from ..ir import Collector, Event, Message, Part, Request, Result, Tool, Usage, parse_args
from .base import IR_TO_OPENAI_FINISH, Codec, sse_done, sse_frame, stop_to_ir


# ---------------------------------------------------------------- Reading helpers


def _split_data_uri(url: str) -> tuple[str, str] | None:
    """`data:image/png;base64,AAAA` → ("image/png", "AAAA"); otherwise return None."""
    if not url.startswith("data:"):
        return None
    head, _, data = url.partition(",")
    if ";base64" not in head:
        return None
    return head[5:-7], data


def _image_part(url: str) -> Part:
    """Image URL to IR image block; split data URIs into media_type and base64."""
    split = _split_data_uri(url)
    if split is not None:
        return Part("image", media_type=split[0], data=split[1])
    return Part("image", url=url)


def _read_content(content: Any) -> list[Part]:
    """OpenAI’s `content`, a string or part array, to IR parts."""
    if content is None:
        return []
    if isinstance(content, str):
        return [Part("text", text=content)] if content else []
    parts: list[Part] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        typ = item.get("type")
        if typ == "text":
            text = item.get("text") or ""
            if text:
                parts.append(Part("text", text=text))
        elif typ == "image_url":
            image = item.get("image_url") or {}
            url = image.get("url") if isinstance(image, dict) else image
            if url:
                parts.append(_image_part(url))
        # Skip input_audio / file and other parts not currently represented in IR.
    return parts


def _read_tool_message(msg: dict) -> list[Part]:
    """tool message to one tool_result block; retain content images as separate image blocks."""
    call_id = msg.get("tool_call_id") or ""
    content = msg.get("content")
    texts: list[str] = []
    extras: list[Part] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in _read_content(content):
            if part.kind == "text":
                texts.append(part.text)
            else:
                extras.append(part)
    return [Part("tool_result", call_id=call_id, text="".join(texts))] + extras


def _read_stop(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value if v is not None]
    return []


def _read_tool_choice(value: Any) -> dict:
    """OpenAI tool_choice to IR semantics: auto / none / required / {"name": x}."""
    if isinstance(value, str):
        return {"type": value} if value in ("auto", "none", "required") else {}
    if isinstance(value, dict):
        if value.get("type") == "function":
            name = (value.get("function") or {}).get("name")
            return {"name": name} if name else {}
        return dict(value)
    return {}


# ---------------------------------------------------------------- Rendering helpers


def _render_image_url(part: Part) -> str:
    if part.url:
        return part.url
    if part.data:
        return f"data:{part.media_type or 'image/png'};base64,{part.data}"
    return ""


def _render_content(parts: list[Part]) -> Any:
    """IR parts to OpenAI content. Collapse text-only content to a string; use arrays when images are present."""
    if all(p.kind == "text" for p in parts):
        return "".join(p.text for p in parts)
    rendered: list[dict] = []
    for p in parts:
        if p.kind == "text" and p.text:
            rendered.append({"type": "text", "text": p.text})
        elif p.kind == "image":
            url = _render_image_url(p)
            if url:
                rendered.append({"type": "image_url", "image_url": {"url": url}})
    return rendered


def _render_args(part: Part) -> str:
    """Restore tool arguments as a JSON string; return an empty string when parsing prevents restoration."""
    if part.args is None:
        return ""
    return json.dumps(part.args, ensure_ascii=False)


def _usage_payload(usage: Usage) -> dict:
    # IR input excludes cache reads/writes; OpenAI prompt_tokens includes total input, so add both back.
    prompt = usage.input + usage.cache_read + usage.cache_write
    return {
        "prompt_tokens": prompt,
        "completion_tokens": usage.output,
        "total_tokens": prompt + usage.output,
        "prompt_tokens_details": {"cached_tokens": usage.cache_read},
    }


# ---------------------------------------------------------------- codec


class OpenAICodec(Codec):
    protocol = "openai"

    # ------------------------------------------------------------ Inbound

    def read(self, body: dict) -> Request:
        req = Request(raw=body)
        seen_turn = False
        for msg in body.get("messages") or []:
            role = msg.get("role") or "user"
            if role in ("system", "developer"):
                text = "".join(
                    p.text for p in _read_content(msg.get("content"))
                    if p.kind == "text"
                )
                if not seen_turn:
                    # Only leading system/developer messages belong to the top-level system prompt.
                    req.system.extend(_read_content(msg.get("content")))
                elif text:
                    # Never promote midconversation system instructions, which would lose their local scope;
                    # fold them into a system-reminder user message, as magpie does.
                    req.messages.append(
                        Message("user", [Part(
                            "text",
                            text=f"<system-reminder>\n{text}\n</system-reminder>",
                        )])
                    )
                continue
            seen_turn = True
            if role == "tool":
                req.messages.append(Message("tool", _read_tool_message(msg)))
                continue
            if role == "assistant":
                parts: list[Part] = []
                reasoning = msg.get("reasoning_content")
                if reasoning:
                    parts.append(Part("thinking", text=reasoning))
                parts.extend(_read_content(msg.get("content")))
                for call in msg.get("tool_calls") or []:
                    fn = call.get("function") or {}
                    parts.append(
                        Part(
                            "tool_call",
                            id=call.get("id") or "",
                            name=fn.get("name") or "",
                            args=parse_args(fn.get("arguments") or ""),
                        )
                    )
                req.messages.append(Message("assistant", parts))
                continue
            req.messages.append(Message(role, _read_content(msg.get("content"))))

        for tool in body.get("tools") or []:
            if tool.get("type") != "function":
                continue
            fn = tool.get("function") or {}
            req.tools.append(
                Tool(
                    name=fn.get("name") or "",
                    description=fn.get("description") or "",
                    schema=fn.get("parameters") or {},
                    strict=bool(fn.get("strict", False)),
                )
            )

        req.tool_choice = _read_tool_choice(body.get("tool_choice"))
        # New clients use max_completion_tokens; older clients use max_tokens.
        max_tokens = body.get("max_completion_tokens")
        if max_tokens is None:
            max_tokens = body.get("max_tokens")
        req.max_tokens = max_tokens
        req.temperature = body.get("temperature")
        req.top_p = body.get("top_p")
        req.stop = _read_stop(body.get("stop"))
        req.stream = bool(body.get("stream", False))
        if body.get("stream_options") is not None:
            req.metadata["stream_options"] = body["stream_options"]
        return req

    def build(self, req: Request, model: str) -> dict:
        body: dict = {"model": model}
        messages: list[dict] = []

        if req.system:
            role = self._system_role(req.raw)
            # Chat-compatible services such as DeepSeek only guarantee string-valued system content.
            # Concatenate system fragments without separators to avoid 400 while preserving original text.
            messages.append(
                {"role": role, "content": "".join(p.text for p in req.system if p.kind == "text")}
            )

        for msg in req.messages:
            if msg.role == "assistant":
                messages.append(self._build_assistant(msg))
            elif msg.role == "tool" or any(
                p.kind == "tool_result" for p in msg.parts
            ):
                # Anthropic places tool_result in user messages. Detect whether the message contains tool_result,
                # not merely its role.
                messages.extend(self._build_tool(msg))
            else:
                messages.append({"role": msg.role, "content": _render_content(msg.parts)})

        body["messages"] = messages

        if req.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.schema or {},
                        "strict": tool.strict,
                    },
                }
                for tool in req.tools
            ]
        choice = self._build_tool_choice(req.tool_choice)
        if choice is not None:
            body["tool_choice"] = choice

        if req.max_tokens is not None:
            # Retain the incoming field spelling to prevent client/upstream semantic drift.
            key = (
                "max_completion_tokens"
                if "max_completion_tokens" in (req.raw or {})
                else "max_tokens"
            )
            body[key] = req.max_tokens
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if req.top_p is not None:
            body["top_p"] = req.top_p
        if req.stop:
            body["stop"] = req.stop
        if req.stream:
            body["stream"] = True
            body["stream_options"] = req.metadata.get("stream_options", {"include_usage": True})
        return body

    @staticmethod
    def _system_role(raw: dict) -> str:
        """Retain developer when supplied inbound; otherwise default to system."""
        for msg in (raw or {}).get("messages") or []:
            role = msg.get("role")
            if role == "developer":
                return "developer"
            if role == "system":
                return "system"
        return "system"

    @staticmethod
    def _build_assistant(msg: Message) -> dict:
        text = "".join(p.text for p in msg.parts if p.kind == "text")
        calls = [
            {
                "id": p.id,
                "type": "function",
                "function": {"name": p.name, "arguments": _render_args(p)},
            }
            for p in msg.parts
            if p.kind == "tool_call"
        ]
        out: dict = {"role": "assistant", "content": text if text else (None if calls else "")}
        if calls:
            out["tool_calls"] = calls
        # thinking is not a Chat request field; omit it across protocols.
        return out

    @staticmethod
    def _build_tool(msg: Message) -> list[dict]:
        """One tool message per tool_result; place same-turn text/images in a subsequent user message."""
        out: list[dict] = []
        extras: list[Part] = []
        for part in msg.parts:
            if part.kind == "tool_result":
                out.append(
                    {"role": "tool", "tool_call_id": part.call_id, "content": part.text}
                )
                # Anthropic tool_result permits images, but Chat tool messages accept text only.
                # Move images to a subsequent user message with a note retaining their association.
                if part.media_type or part.url or part.data:
                    extras.append(
                        Part(
                            "text",
                            text=f"[From the result of tool call {part.call_id}]",
                        )
                    )
                    extras.append(
                        Part(
                            "image",
                            media_type=part.media_type,
                            data=part.data,
                            url=part.url,
                        )
                    )
            elif part.kind in ("image", "text"):
                extras.append(part)
        if not out:
            # Text without tool_result is an ordinary user message; retain its content.
            return [{"role": "user", "content": _render_content(extras)}]
        if extras:
            # tool cannot carry images/same-turn text; append a user message instead.
            out.append({"role": "user", "content": _render_content(extras)})
        return out

    @staticmethod
    def _build_tool_choice(choice: dict) -> Any:
        if not choice:
            return None
        if "name" in choice:
            return {"type": "function", "function": {"name": choice["name"]}}
        typ = choice.get("type")
        if typ in ("auto", "none", "required"):
            return typ
        return None

    # ------------------------------------------------------------ Outbound

    def read_response(self, payload: dict) -> Result:
        collector = Collector()
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("OpenAI response requires a nonempty choices list")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ValueError("OpenAI response requires a message object")

        collector.add(
            Event("start", id=payload.get("id") or "", model=payload.get("model") or "")
        )
        if message.get("reasoning_content"):
            collector.add(Event("thinking", text=message["reasoning_content"]))
        if message.get("content"):
            collector.add(Event("text", text=message["content"]))
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            collector.add(
                Event("tool_start", id=call.get("id") or "", name=fn.get("name") or "")
            )
            if fn.get("arguments"):
                collector.add(Event("tool_args", text=fn["arguments"]))
        finish = choice.get("finish_reason")
        if finish:
            collector.add(Event("stop", stop=stop_to_ir(finish), text=finish))
        usage = payload.get("usage")
        if usage:
            collector.add(Event("usage", usage=self._read_usage(usage)))
        return collector.finish()

    @staticmethod
    def _read_usage(usage: dict) -> Usage | None:
        """OpenAI prompt_tokens includes cached_tokens; IR input excludes them.

        Subtract cached input to avoid double charging at full price, which makes translated usage
        appear twice as expensive as same-protocol usage. See providers/openai_compat.parse_usage;
        the native passthrough path already subtracts it, and both paths must agree.
        """
        if not isinstance(usage, dict):
            return None
        details = usage.get("prompt_tokens_details")
        if details is None:
            details = {}
        if not isinstance(details, dict):
            return None
        try:
            prompt = parse_token_count(usage.get("prompt_tokens"))
            cached = parse_token_count(details.get("cached_tokens"))
            if usage.get("prompt_cache_hit_tokens") is not None:
                cached = parse_token_count(usage["prompt_cache_hit_tokens"]) or cached
            return Usage(
                input=parse_token_count(prompt - cached),
                output=parse_token_count(usage.get("completion_tokens")),
                cache_read=cached,
            )
        except (TypeError, ValueError, OverflowError):
            return None

    def decode_sse(self, data: str) -> list[Event]:
        data = data.strip()
        if not data or data == "[DONE]":
            return []
        try:
            payload = json.loads(data)
        except (json.JSONDecodeError, ValueError):
            return []
        if not isinstance(payload, dict):
            # `data: []` / numbers: valid JSON but not a chunk. Ignore anomalous frames rather than
            # terminating the entire stream with AttributeError escaping the translator.
            return []

        if payload.get("error"):
            err = payload["error"]
            if not isinstance(err, dict):
                err = {"message": str(err)}
            return [
                Event(
                    "error",
                    text=err.get("message") or "",
                    code=str(err.get("code") or err.get("type") or ""),
                    status=int(err.get("status") or 0) if str(err.get("status") or "0").isdigit() else 0,
                )
            ]

        events: list[Event] = []
        if payload.get("id") or payload.get("model"):
            events.append(
                Event("start", id=payload.get("id") or "", model=payload.get("model") or "")
            )
        for choice in payload.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("reasoning_content"):
                events.append(Event("thinking", text=delta["reasoning_content"]))
            if delta.get("content"):
                events.append(Event("text", text=delta["content"]))
            for call in delta.get("tool_calls") or []:
                fn = call.get("function") or {}
                name = fn.get("name") or ""
                # index uniquely identifies parallel calls: the first fragment has id/name, later fragments only arguments.
                # Without index, arguments from separate calls would merge into one block.
                raw_index = call.get("index")
                idx = raw_index if isinstance(raw_index, int) else -1
                if call.get("id") or name:
                    events.append(
                        Event(
                            "tool_start",
                            id=call.get("id") or "",
                            name=name,
                            index=idx,
                        )
                    )
                if fn.get("arguments"):
                    events.append(Event("tool_args", text=fn["arguments"], index=idx))
            finish = choice.get("finish_reason")
            if finish:
                events.append(Event("stop", stop=stop_to_ir(finish), text=finish))
        if payload.get("usage"):
            events.append(Event("usage", usage=self._read_usage(payload["usage"])))
        return events

    def render(self, result: Result, model: str) -> dict:
        message: dict = {"role": "assistant", "content": result.text() or None}
        thinking = "".join(p.text for p in result.parts if p.kind == "thinking")
        if thinking:
            message["reasoning_content"] = thinking
        calls = [
            {
                "id": p.id,
                "type": "function",
                "function": {"name": p.name, "arguments": _render_args(p)},
            }
            for p in result.tool_calls()
        ]
        if calls:
            message["tool_calls"] = calls
        return {
            "id": result.id,
            "object": "chat.completion",
            "created": int(getattr(result, "created", 0) or 0),
            "model": model or result.model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": IR_TO_OPENAI_FINISH.get(result.stop, "stop"),
                }
            ],
            "usage": _usage_payload(result.usage),
        }

    def render_stream(self, events: Iterable[Event], model: str) -> Iterator[bytes]:
        # Thin stateful-renderer wrapper; realtime engine forwarding uses OpenAIStreamRenderer.
        renderer = OpenAIStreamRenderer(model)
        for ev in events:
            yield from renderer.feed(ev)
        yield from renderer.finish()

    def stream_renderer(self, model: str) -> "OpenAIStreamRenderer":
        """For realtime engine translation: one event in, a batch of frames out."""
        return OpenAIStreamRenderer(model)


class OpenAIStreamRenderer:
    """Render Chat Completions SSE one event at a time.

    Emit frames as events arrive rather than buffering the complete stream: `feed` returns ready-to-send frames;
    `finish` adds the usage frame and `[DONE]`. Frame order matches `render_stream` .
    """

    def __init__(self, model: str) -> None:
        self.model = model
        self.created = int(time.time())
        self.id = f"chatcmpl-{uuid.uuid4().hex}"
        self._role_sent = False
        self._finish_sent = False
        self._usage: Usage | None = None
        self._tool_index = -1
        self._closed = False

    # ---------------------------------------------------------------- Frame construction

    def _chunk(self, delta: dict, finish: str | None = None) -> bytes:
        return sse_frame(
            {
                "id": self.id,
                "object": "chat.completion.chunk",
                "created": self.created,
                "model": self.model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
        )

    def _role_frame(self) -> list[bytes]:
        if self._role_sent:
            return []
        self._role_sent = True
        return [self._chunk({"role": "assistant", "content": ""})]

    def _merge_usage(self, value: Usage | None) -> None:
        """Usage arrives in stages, input at start and totals at end; merge each field with max.

        Anthropic message_start carries input readings; omitting them would leave OpenAI client
        prompt/cache readings permanently at zero.
        """
        if value is None:
            return
        if self._usage is None:
            self._usage = Usage()
        from ..usage import merge_max

        merge_max(self._usage, value)

    # ---------------------------------------------------------------- Event handling

    def feed(self, ev: Event) -> list[bytes]:
        if self._closed:
            return []
        out: list[bytes] = []
        if ev.kind == "start":
            if ev.id:
                self.id = ev.id
            self._merge_usage(ev.usage)
            out += self._role_frame()
        elif ev.kind == "text":
            out += self._role_frame()
            if ev.text:
                out.append(self._chunk({"content": ev.text}))
        elif ev.kind == "thinking":
            out += self._role_frame()
            if ev.text:
                out.append(self._chunk({"reasoning_content": ev.text}))
        elif ev.kind == "tool_start":
            out += self._role_frame()
            if ev.index >= 0:
                idx = ev.index
            else:
                self._tool_index += 1
                idx = self._tool_index
            out.append(
                self._chunk(
                    {
                        "tool_calls": [
                            {
                                "index": idx,
                                "id": ev.id,
                                "type": "function",
                                "function": {"name": ev.name, "arguments": ""},
                            }
                        ]
                    }
                )
            )
        elif ev.kind == "tool_args":
            out += self._role_frame()
            idx = ev.index if ev.index >= 0 else max(self._tool_index, 0)
            out.append(
                self._chunk(
                    {"tool_calls": [{"index": idx, "function": {"arguments": ev.text}}]}
                )
            )
        elif ev.kind == "stop":
            out += self._role_frame()
            if not self._finish_sent:
                self._finish_sent = True
                out.append(self._chunk({}, IR_TO_OPENAI_FINISH.get(ev.stop, "stop")))
        elif ev.kind == "usage":
            self._merge_usage(ev.usage)
        elif ev.kind == "error":
            # Close after an error frame; never give clients the false impression of"normal completion".
            out.append(
                sse_frame(
                    {
                        "error": {
                            "message": ev.text,
                            "type": ev.code or "error",
                            "code": ev.code or None,
                        }
                    }
                )
            )
            out.append(sse_done())
            self._closed = True
        # thinking_start / signature / alive have no Chat frame equivalent.
        return out

    def finish(self) -> list[bytes]:
        """Append finish and usage frames plus `[DONE]`; repeated calls return an empty list."""
        if self._closed:
            return []
        self._closed = True
        out = self._role_frame()
        if not self._finish_sent:
            self._finish_sent = True
            out.append(self._chunk({}, "stop"))
        out.append(
            sse_frame(
                {
                    "id": self.id,
                    "object": "chat.completion.chunk",
                    "created": self.created,
                    "model": self.model,
                    "choices": [],
                    "usage": _usage_payload(self._usage or Usage()),
                }
            )
        )
        out.append(sse_done())
        return out
