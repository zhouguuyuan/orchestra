"""Protocol-neutral intermediate representation (IR): the sole exchange format between codecs.

Rationale, following magpie’s foundational layering; see `docs/magpie-refactor.md`:

- The old design coupled provider identity to wire protocol, forcing one account’s
  Anthropic and OpenAI endpoints into separate providers and separate quota ledgers,
  while routing rejected each through `protocol mismatch` checks.
- IR separates what a request/response means from its wire format:
  Anthropic Messages and OpenAI Chat Completions each have a codec,
  while routing consumes IR, allowing one alias/group to mix upstream protocols.

IR describes semantics without vendor field names. Vendor-specific blocks
such as Anthropic’s `redacted_thinking` are retained as `signature` / `raw` without modification;
only the original vendor’s codec interprets them. Cross-protocol conversion degrades to the closest supported semantics.

Same-protocol passthrough bypasses this module: the engine forwards original bytes,
preserving vendor-specific behavior, including thinking replay and inline tools, bit for bit.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Literal

PartKind = Literal[
    "text", "image", "file", "tool_call", "tool_result", "thinking", "provider_block"
]

# Shared client/upstream finish reasons; retain vendor-specific strings in `Result.stop_raw`.
StopReason = Literal[
    "end_turn", "max_tokens", "tool_use", "stop_sequence", "refusal", "error"
]

EventKind = Literal[
    "start",        # Response start: id / model
    "text",         # Visible text delta
    "thinking",     # Reasoning text delta
    "thinking_start",# Start of a reasoning block: Anthropic thinking / Responses reasoning
    "signature",    # Vendor-specific reasoning signature; discarded across protocols
    "tool_start",   # Tool call start: id / name
    "tool_args",    # Incremental tool-argument JSON text
    "stop",         # Finish reason: stop
    "usage",        # Usage reading
    "error",        # In-stream error: status / code / text / wait
    "alive",        # Keepalive: no content, only confirmation that upstream is alive
    "provider_block", # Complete vendor content block; interpret only in its source protocol, never invent cross-protocol equivalence
]


@dataclass
class Part:
    """One message content block. Fields form a union; `kind` determines which fields apply."""

    kind: PartKind
    # Text for text / thinking / tool_result
    text: str = ""
    # image / file
    media_type: str = ""
    data: str = ""          # Base64 without the data: prefix
    url: str = ""
    # tool_call
    id: str = ""
    name: str = ""
    args: Any = None        # Parsed JSON object, or None if parsing fails
    # tool_result
    call_id: str = ""
    is_error: bool = False
    # Thinking signatures are not translated across protocols: they have no meaning to another upstream,
    # which may reject them as invalid fields. Magpie likewise encapsulates them by API.
    signature: str = ""
    raw: dict = field(default_factory=dict)

    def as_text(self) -> str:
        """Coarse text view for token estimates, logs and degradation."""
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
    """The caller’s requested reasoning budget. `budget_tokens` uses Anthropic’s definition."""

    budget_tokens: int = 0


@dataclass
class Request:
    """Semantics of one model invocation. `raw` retains the original incoming body for same-protocol use and diagnostics."""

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
    # tool_choice semantics: auto / none / required / {"name": ...}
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
    """One event in a streaming response. Every codec decoder emits only these event types."""

    kind: EventKind
    text: str = ""
    id: str = ""
    name: str = ""
    # Upstream distinguishes parallel calls by index, as in OpenAI tool_calls[].index.
    # -1 means no index: Anthropic single-block streams or nontool events.
    index: int = -1
    stop: str = ""
    # None in a usage event means invalid readings; None at start means readings were not supplied.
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
    # Original upstream finish marker, stop_reason / finish_reason, for diagnostics
    stop_raw: str = ""
    usage: Usage = field(default_factory=Usage)
    # Whether upstream actually reported usage. When False, `usage` contains all zeros; callers must treat this as
    # unknown and write null to the ledger, never as a measured zero-token result.
    saw_usage: bool = False
    id: str = ""
    model: str = ""

    def text(self) -> str:
        return "".join(p.as_text() for p in self.parts if p.kind == "text")

    def tool_calls(self) -> list[Part]:
        return [p for p in self.parts if p.kind == "tool_call"]


class Collector:
    """Fold an event stream into `Result`.

    Streaming and nonstreaming responses share one collector: the nonstreaming codec expands JSON
    into events before passing them here, so settlement semantics cannot diverge.
    The old design separately scanned SSE for streaming usage and parsed nonstreaming usage.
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
        # Indexed parallel calls: index -> Part / argument buffer.
        # Never reuse `_open`: interleaved parallel arguments would all reach the last opened block,
        # combining two calls into invalid JSON, a previously observed P1 failure.
        self._tool_parts: dict[int, Part] = {}
        self._tool_bufs: dict[int, str] = {}

    # ------------------------------------------------------------------ Collection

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
                # Parallel calls: create the block immediately, record index, and buffer arguments separately.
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
                # Arguments without tool_start: create a block rather than dropping them.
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
                # One invalid reading prevents proof of complete usage; later valid fragments cannot restore measured status.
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
        # Text cannot share a block with tools/reasoning. Append to a matching text block,
        # or open a new one, following Anthropic content_block semantics.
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
        """Repeated streaming readings are cumulative: merge with max, never sum.

        Anthropic’s `message_delta.usage.output_tokens` is cumulative,
        and OpenAI final usage covers the entire response, making max the safe merge.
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
    """Tool-argument fragments to parsed object; return None on failure without discarding raw text."""
    if text is None:
        return {}
    if isinstance(text, (dict, list)):
        # Some clients/proxies supply arguments as an already serialized object.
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
    """Flatten the original protocol’s content field to text.

    Used only for session fingerprints and token estimates, not semantic conversion, so a coarse view suffices.
    Accept strings, block lists and either vendor’s block shapes.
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
