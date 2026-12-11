"""协议中立表示（IR）——所有协议 codec 之间唯一的交换格式。

为什么要有这一层（照 magpie 的基础分层，见 `docs/magpie-refactor.md`）：

- 旧基础把「provider」和「这条腿说哪种协议」焊死在一起 ⇒ 一个账号的
  Anthropic 入口和 OpenAI 入口被迫写成两个 provider，各记一本额度账，
  而路由层再用 `协议不匹配` 把它们互相挡掉。
- IR 把「请求/回复**是什么**」与「它**用哪种线上格式**说」拆开：
  Anthropic Messages、OpenAI Chat Completions 各写一个 codec，
  路由只认 IR，于是同一个 alias/group 可以混排两种上游。

⛔ 纪律：IR 只描述**语义**，不携带任何一家厂商的字段名。厂商私有块
（例如 Anthropic 的 `redacted_thinking`）以 `signature` / `raw` 原样保留，
只有原厂商的 codec 可以解释它；跨协议时降级为它语义上最近的东西。

同协议直通**不经过本模块**：引擎仍然原样转发字节，因此既有链路上的
一切厂商怪癖（thinking 回传、inline tools ……）逐位不变。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Literal

PartKind = Literal[
    "text", "image", "file", "tool_call", "tool_result", "thinking", "provider_block"
]

# 客户端/上游共同能表达的结束原因。厂商专有的字符串放进 `Result.stop_raw`。
StopReason = Literal[
    "end_turn", "max_tokens", "tool_use", "stop_sequence", "refusal", "error"
]

EventKind = Literal[
    "start",        # 回复开始：id / model
    "text",         # 可见文本增量
    "thinking",     # 推理文本增量
    "thinking_start",# 新的推理块开始（Anthropic thinking / Responses reasoning）
    "signature",    # 推理签名（厂商私有，跨协议丢弃）
    "tool_start",   # 工具调用开始：id / name
    "tool_args",    # 工具参数 JSON 的增量文本
    "stop",         # 结束原因：stop
    "usage",        # 用量读数
    "error",        # 流内错误：status / code / text / wait
    "alive",        # keepalive：没有任何内容，只表示上游还活着
    "provider_block", # 完整厂商内容块；仅原协议解释，跨协议不伪造等价语义
]


@dataclass
class Part:
    """消息里的一个内容块。字段是**并集**，由 `kind` 决定哪些有意义。"""

    kind: PartKind
    # text / thinking / tool_result 的文本
    text: str = ""
    # image / file
    media_type: str = ""
    data: str = ""          # base64（不含 data: 前缀）
    url: str = ""
    # tool_call
    id: str = ""
    name: str = ""
    args: Any = None        # 已解析的 JSON（对象）；无法解析时为 None
    # tool_result
    call_id: str = ""
    is_error: bool = False
    # thinking 的签名。跨协议时**不翻译**：换一家上游后它没有意义，
    # 发过去只可能被当成非法字段（magpie 的做法同样是按 API 封存）。
    signature: str = ""
    raw: dict = field(default_factory=dict)

    def as_text(self) -> str:
        """粗粒度文本视图：给 token 预估、日志、降级用。"""
        if self.kind in ("text", "thinking"):
            return self.text
        if self.kind == "tool_result":
            return self.text
        if self.kind == "tool_call":
            return f"{self.name}({self.args!r})"
        return ""


@dataclass
class Message:
    role: str                      # user | assistant | system | tool
    parts: list[Part] = field(default_factory=list)

    def text(self) -> str:
        return "".join(p.as_text() for p in self.parts)


@dataclass
class Tool:
    name: str
    description: str = ""
    schema: dict = field(default_factory=dict)   # JSON Schema of arguments
    strict: bool = False


@dataclass
class ThinkingSpec:
    """请求方要的推理预算。`budget_tokens` 是 Anthropic 的口径。"""

    budget_tokens: int = 0


@dataclass
class Request:
    """一次模型调用的语义。`raw` 保留入站原始 body，供同协议/诊断使用。"""

    system: list[Part] = field(default_factory=list)
    messages: list[Message] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    stop: list[str] = field(default_factory=list)
    stream: bool = False
    thinking: ThinkingSpec | None = None
    metadata: dict = field(default_factory=dict)
    # tool_choice 的语义：auto / none / required / {"name": ...}
    tool_choice: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0

    def total(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write


@dataclass
class Event:
    """流式回复里的一件事。所有 codec 的 decoder 都只能发这几种事件。"""

    kind: EventKind
    text: str = ""
    id: str = ""
    name: str = ""
    # 并行工具调用时上游用 index 区分（OpenAI 的 tool_calls[].index）。
    # -1 = 不带 index（Anthropic 的单块流、或非工具事件）。
    index: int = -1
    stop: str = ""
    # usage 事件的 None 明确表示读数无效；start 的 None 只表示未提供读数。
    usage: Usage | None = None
    status: int = 0
    code: str = ""
    wait: float | None = None
    model: str = ""
    raw: dict = field(default_factory=dict)


@dataclass
class Result:
    parts: list[Part] = field(default_factory=list)
    stop: str = "end_turn"
    # 上游自己的结束词（stop_reason / finish_reason），排障用
    stop_raw: str = ""
    usage: Usage = field(default_factory=Usage)
    # 上游**是否真的报过** usage。False 时 `usage` 是全零，调用方必须按
    # 「未知」处理（账本写 null），⛔ 不能当成「实测 0 token」。
    saw_usage: bool = False
    id: str = ""
    model: str = ""

    def text(self) -> str:
        return "".join(p.as_text() for p in self.parts if p.kind == "text")

    def tool_calls(self) -> list[Part]:
        return [p for p in self.parts if p.kind == "tool_call"]


class Collector:
    """把事件流折成 `Result`。

    流式与一次性回复共用同一条折叠路径：一次性回复的 codec 先把 JSON
    展开成一串事件，再交给本类 ⇒ 两种模式的结算口径不会分叉（旧基础里
    「流式用量靠扫 SSE、非流式靠 parse_usage」正是两套口径）。
    """

    def __init__(self, *, capture_parts: bool = True) -> None:
        self.capture_parts = capture_parts
        self.parts: list[Part] = []
        self.stop = "end_turn"
        self.stop_raw = ""
        self.usage = Usage()
        self.id = ""
        self.model = ""
        self.error: Event | None = None
        self.saw_usage = False
        self._invalid_usage = False
        self._open: Part | None = None
        self._args_buf: str = ""
        # 带 index 的并行工具调用：index → Part / 参数缓冲。
        # ⛔ 不能复用 `_open`：并行调用的参数会交错到达，全部落到最后打开的块上
        #    会把两个调用的 JSON 串成一段非法 JSON（实测过的 P1）。
        self._tool_parts: dict[int, Part] = {}
        self._tool_bufs: dict[int, str] = {}

    # ------------------------------------------------------------------ 折叠

    def add(self, ev: Event) -> None:
        if not self.capture_parts and ev.kind not in ("start", "stop", "usage", "error"):
            return
        if ev.kind == "start":
            self.id = ev.id or self.id
            self.model = ev.model or self.model
            if ev.usage is not None and not self._invalid_usage:
                self.saw_usage = True
                self._merge_usage(ev.usage)
        elif ev.kind == "provider_block":
            self._close_open()
            self.parts.append(Part("provider_block", raw=ev.raw))
        elif ev.kind == "text":
            self._append_text("text", ev.text)
        elif ev.kind == "thinking":
            if self._open is None or self._open.kind != "thinking":
                self._close_open()
                self._open = Part("thinking")
                self.parts.append(self._open)
            self._open.text += ev.text
        elif ev.kind == "thinking_start":
            self._close_open()
            self._open = Part("thinking")
            self.parts.append(self._open)
        elif ev.kind == "signature":
            if self._open is not None and self._open.kind == "thinking":
                self._open.signature += ev.text
            elif self.parts:
                self.parts[-1].signature += ev.text
        elif ev.kind == "tool_start":
            if ev.index >= 0:
                # 并行调用：立刻落块并记下 index，参数走各自的缓冲
                self._close_open()
                part = Part("tool_call", id=ev.id, name=ev.name, args=None)
                self.parts.append(part)
                self._tool_parts[ev.index] = part
                self._tool_bufs.setdefault(ev.index, "")
            else:
                self._close_open()
                part = Part("tool_call", id=ev.id, name=ev.name, args=None)
                self.parts.append(part)
                self._open = part
                self._args_buf = ""
        elif ev.kind == "tool_args":
            if ev.index >= 0:
                self._tool_bufs[ev.index] = (
                    self._tool_bufs.get(ev.index, "") + ev.text
                )
                return
            if self._open is None or self._open.kind != "tool_call":
                # 上游没发 tool_start 就发参数：自建一个块，别把参数丢掉
                self._close_open()
                self._open = Part("tool_call")
                self.parts.append(self._open)
                self._args_buf = ""
            self._args_buf += ev.text
        elif ev.kind == "stop":
            self.stop = ev.stop or self.stop
            if ev.text:
                self.stop_raw = ev.text
        elif ev.kind == "usage":
            if ev.usage is None:
                # 一帧坏读数就无法证明完整用量；之后的合法片段也不能补成实测。
                self._invalid_usage = True
                self.saw_usage = False
                self.usage = Usage()
            elif not self._invalid_usage:
                self.saw_usage = True
                self._merge_usage(ev.usage)
        elif ev.kind == "error":
            self.error = ev

    def _append_text(self, kind: PartKind, text: str) -> None:
        if not text:
            return
        # 文本块与工具/推理块不能混：飞过来的文本若跟当前块同类就续写，
        # 否则开新块（Anthropic 的 content_block 语义）。
        if self._open is None or self._open.kind != kind:
            self._close_open()
            self._open = Part(kind)
            self.parts.append(self._open)
        self._open.text += text

    def _close_open(self) -> None:
        if self._open is not None and self._open.kind == "tool_call":
            self._open.args = parse_args(self._args_buf)
        self._open = None
        self._args_buf = ""

    def _merge_usage(self, u: Usage) -> None:
        """流式里同一字段会反复上报：累计量取 max，不累加。

        Anthropic 的 `message_delta.usage.output_tokens` 是**累计值**，
        OpenAI 的 final usage 也是整段回复的累计值 ⇒ max 是唯一安全的合并。
        """
        from .usage import merge_max

        merge_max(self.usage, u)

    def finish(self) -> Result:
        self._close_open()
        for idx, part in self._tool_parts.items():
            part.args = parse_args(self._tool_bufs.get(idx, ""))
        self._tool_parts.clear()
        self._tool_bufs.clear()
        return Result(
            parts=self.parts,
            stop=self.stop,
            stop_raw=self.stop_raw,
            usage=self.usage,
            saw_usage=self.saw_usage,
            id=self.id,
            model=self.model,
        )


def parse_args(text: Any) -> Any:
    """工具参数增量 → 解析后的对象；解析不了返回 None（不要吞掉原文）。"""
    if text is None:
        return {}
    if isinstance(text, (dict, list)):
        # 有些客户端/代理直接把 arguments 序列化成对象
        return text
    if not isinstance(text, str) or not text.strip():
        return {}
    import json

    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None


def parts_text(parts: Iterable[Part]) -> str:
    return "".join(p.as_text() for p in parts if p.kind in ("text", "thinking"))


def text_of(content: Any) -> str:
    """把**原始协议**里的 content 字段压成纯文本。

    只用于会话指纹与 token 预估，不参与任何语义转换 ⇒ 这里可以粗。
    能接受 str、block 列表、以及两家的 block 形状。
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return str(content.get("text") or content.get("content") or "")
    if isinstance(content, list):
        out = []
        for block in content:
            if isinstance(block, str):
                out.append(block)
            elif isinstance(block, dict):
                if block.get("type") in ("text", "thinking", "input_text", "output_text"):
                    out.append(str(block.get("text") or block.get("thinking") or ""))
                elif block.get("type") == "tool_result":
                    out.append(text_of(block.get("content")))
        return "".join(out)
    return str(content)
