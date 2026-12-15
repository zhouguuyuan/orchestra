"""OpenAI Chat Completions codec。

线上形状：`messages` 数组 + `tools`，流式是一串 `chat.completion.chunk`，
最后一帧 `data: [DONE]`。本模块只做 IR 与这种形状之间的纯转换。
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Iterable, Iterator

from ...types import parse_token_count
from ..ir import Collector, Event, Message, Part, Request, Result, Tool, Usage, parse_args
from .base import IR_TO_OPENAI_FINISH, Codec, sse_done, sse_frame, stop_to_ir


# ---------------------------------------------------------------- 读取工具


def _split_data_uri(url: str) -> tuple[str, str] | None:
    """`data:image/png;base64,AAAA` → ("image/png", "AAAA")；不是就返回 None。"""
    if not url.startswith("data:"):
        return None
    head, _, data = url.partition(",")
    if ";base64" not in head:
        return None
    return head[5:-7], data


def _image_part(url: str) -> Part:
    """图片 URL → IR 图片块；data URI 拆成 media_type + base64。"""
    split = _split_data_uri(url)
    if split is not None:
        return Part("image", media_type=split[0], data=split[1])
    return Part("image", url=url)


def _read_content(content: Any) -> list[Part]:
    """OpenAI 的 `content`（字符串或部件数组）→ IR 部件列表。"""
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
        # 其余部件（input_audio / file …）IR 暂不表达，跳过
    return parts


def _read_tool_message(msg: dict) -> list[Part]:
    """tool 消息 → 一个 tool_result 块；content 里的图片另存为 image 块。"""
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
    """OpenAI 的 tool_choice → IR 语义（auto / none / required / {"name": x}）。"""
    if isinstance(value, str):
        return {"type": value} if value in ("auto", "none", "required") else {}
    if isinstance(value, dict):
        if value.get("type") == "function":
            name = (value.get("function") or {}).get("name")
            return {"name": name} if name else {}
        return dict(value)
    return {}


# ---------------------------------------------------------------- 渲染工具


def _render_image_url(part: Part) -> str:
    if part.url:
        return part.url
    if part.data:
        return f"data:{part.media_type or 'image/png'};base64,{part.data}"
    return ""


def _render_content(parts: list[Part]) -> Any:
    """IR 部件 → OpenAI content。纯文本压成字符串，有图片才用部件数组。"""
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
    """工具参数必须还原成 JSON 字符串；解析失败时无法还原，给空串。"""
    if part.args is None:
        return ""
    return json.dumps(part.args, ensure_ascii=False)


def _usage_payload(usage: Usage) -> dict:
    # IR 的 input 不含缓存读/写；OpenAI 的 prompt_tokens 含整个输入 ⇒ 加回两者。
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

    # ------------------------------------------------------------ 入站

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
                    # 只有开头的 system/developer 属于「系统提示」
                    req.system.extend(_read_content(msg.get("content")))
                elif text:
                    # 会话中间的系统指令不能提升到顶部（会丢掉「就近约束」的语义）；
                    # 与 magpie 一样折成一条 system-reminder 的 user 消息。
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
        # 新客户端用 max_completion_tokens，老客户端用 max_tokens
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
            # Chat 兼容端（DeepSeek 等）只保证接受字符串型 system content；
            # 多段 system 直接无分隔拼接，避免上游 400（原文不改变）。
            messages.append(
                {"role": role, "content": "".join(p.text for p in req.system if p.kind == "text")}
            )

        for msg in req.messages:
            if msg.role == "assistant":
                messages.append(self._build_assistant(msg))
            elif msg.role == "tool" or any(
                p.kind == "tool_result" for p in msg.parts
            ):
                # Anthropic 把 tool_result 放在 **user** 消息里；判据必须是
                # 「这条消息里有没有 tool_result」，不能只看 role。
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
            # 入站用了新字段就沿用新字段，避免客户端/上游口径漂移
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
        """入站用 developer 就沿用 developer，默认 system。"""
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
        # thinking 不是 Chat 的请求字段：跨协议时直接丢弃
        return out

    @staticmethod
    def _build_tool(msg: Message) -> list[dict]:
        """每个 tool_result 单独一条 tool 消息；同一轮的文本/图片后置一条 user 消息。"""
        out: list[dict] = []
        extras: list[Part] = []
        for part in msg.parts:
            if part.kind == "tool_result":
                out.append(
                    {"role": "tool", "tool_call_id": part.call_id, "content": part.text}
                )
                # Anthropic 允许 tool_result 带图片；Chat 的 tool 消息只能放文本
                # ⇒ 图片挪到后面一条 user 消息，并用一句说明保持绑定关系。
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
            # 没有 tool_result 却有文本：当成普通 user 消息，别丢内容
            return [{"role": "user", "content": _render_content(extras)}]
        if extras:
            # tool 角色放不了图片/同轮文本，只能后置一条 user 消息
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

    # ------------------------------------------------------------ 出站

    def read_response(self, payload: dict) -> Result:
        collector = Collector()
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("OpenAI 回复缺少非空 choices 列表")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ValueError("OpenAI 回复缺少 message 对象")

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
        """OpenAI 的 prompt_tokens **包含** cached_tokens，IR 的 input 不包含。

        ⛔ 不减这一下就是双重记账：缓存读的 token 会按全价再算一次，翻译腿的
        账比同协议腿贵一倍（实测口径见 providers/openai_compat.parse_usage，
        原生直通路径早就减掉了；两条路径必须同口径）。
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
            # `data: []` / 数字：合法 JSON 但不是 chunk。放过它，别让一条怪帧
            # 把整条流打断（AttributeError 会穿出翻译器）。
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
                # index 是并行调用的唯一身份：首片带 id/name，后续片只有 arguments。
                # ⛔ 不带 index 会把两个调用的参数串到同一个块上。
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
        # 有状态渲染器的薄包装：引擎实时推时用 OpenAIStreamRenderer
        renderer = OpenAIStreamRenderer(model)
        for ev in events:
            yield from renderer.feed(ev)
        yield from renderer.finish()

    def stream_renderer(self, model: str) -> "OpenAIStreamRenderer":
        """引擎实时翻译用：一条事件进、一批帧出。"""
        return OpenAIStreamRenderer(model)


class OpenAIStreamRenderer:
    """逐事件渲染 Chat Completions SSE。

    事件来一条推一条，不在内存里攒整段流：`feed` 返回"现在就能发"的帧，
    `finish` 补上 usage 帧与 `[DONE]`。帧顺序与 `render_stream` 完全一致。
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

    # ---------------------------------------------------------------- 帧构造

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
        """流式里 usage 会分段到达（start 给输入、最后给全部）：逐字段取 max。

        Anthropic 上游的 message_start 带输入侧读数；不合并它，OpenAI 客户端
        看到的 prompt/cache 会恒为 0。
        """
        if value is None:
            return
        if self._usage is None:
            self._usage = Usage()
        from ..usage import merge_max

        merge_max(self._usage, value)

    # ---------------------------------------------------------------- 推事件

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
            # 错误帧之后直接收尾，避免再给客户端一个"正常结束"的假象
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
        # thinking_start / signature / alive 没有 Chat 对应的帧
        return out

    def finish(self) -> list[bytes]:
        """补齐 finish 帧、usage 帧和 `[DONE]`；重复调用返回空。"""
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
