"""IR 层的工具交换不变式（跨协议共用）。

两条协议对「工具调用 ↔ 工具结果」的配对要求不同，但**语义**相同：

1. 每个 `tool_call` 的 `id` 至多有一条 `tool_result` 与它配对；
2. `tool_result` 的 `call_id` 必须指向**前面**出现过的 `tool_call`；
3. 没有配对调用的结果（历史被裁剪、客户端重放）不能原样发出去 ——
   OpenAI 会以 `Invalid parameter: tool_call_id` 拒绝，Anthropic 会 400。
4. Anthropic 的工具 id 只接受 `[A-Za-z0-9_-]`；OpenAI 侧可能出现 `|`、`:`、`#`。
   需要**可逆**编码：发出去时编码，收回来的同值还能解回原 id。

⛔ `repair()` 只在**翻译路径**上调用。同协议直通必须逐字节保留客户端的原请求。
"""
from __future__ import annotations

import base64
import re
from dataclasses import replace

from .ir import Message, Part

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ENCODED_PREFIX = "mp_"


def is_safe_id(value: str) -> bool:
    return bool(_SAFE_ID.match(value or ""))


def to_anthropic_id(value: str) -> str:
    """OpenAI 风格的 id → Anthropic 可接受的 id（可逆）。"""
    if not value or is_safe_id(value) and not value.startswith(_ENCODED_PREFIX):
        return value
    raw = base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")
    return _ENCODED_PREFIX + raw


def from_anthropic_id(value: str) -> str:
    """`to_anthropic_id` 的逆操作；解不开就原样返回。"""
    if not value or not value.startswith(_ENCODED_PREFIX):
        return value
    body = value[len(_ENCODED_PREFIX):]
    try:
        return base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return value


def repair(messages: list[Message]) -> tuple[list[Message], list[str]]:
    """修正配对：丢弃孤儿/重复的 tool_result，返回 (新消息, 丢弃记录)。

    不重建缺失的结果 —— 那是客户端的事；伪造一个「工具没返回」比 400 更糟。
    """
    calls: set[str] = set()
    seen_results: set[str] = set()
    out: list[Message] = []
    dropped: list[str] = []

    for msg in messages:
        kept: list[Part] = []
        for part in msg.parts:
            if part.kind == "tool_call":
                if part.id:
                    calls.add(part.id)
                kept.append(part)
                continue
            if part.kind == "tool_result":
                cid = part.call_id
                if cid not in calls:
                    dropped.append(f"orphan_tool_result:{cid or '<empty>'}")
                    continue
                if cid in seen_results:
                    dropped.append(f"duplicate_tool_result:{cid}")
                    continue
                seen_results.add(cid)
                kept.append(part)
                continue
            kept.append(part)
        if kept:
            out.append(Message(msg.role, kept))
    return out, dropped


def sanitize_ids(messages: list[Message]) -> list[Message]:
    """把工具 id 编码成 Anthropic 可接受的形式（只改 id，不改内容）。"""
    out: list[Message] = []
    for msg in messages:
        parts: list[Part] = []
        for part in msg.parts:
            if part.kind == "tool_call":
                parts.append(replace(part, id=to_anthropic_id(part.id)))
            elif part.kind == "tool_result":
                parts.append(replace(part, call_id=to_anthropic_id(part.call_id)))
            else:
                parts.append(part)
        out.append(Message(msg.role, parts))
    return out
