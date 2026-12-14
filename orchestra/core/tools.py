"""IR tool-exchange invariants shared across protocols.

Pairing requirements differ on the wire, but semantics are the same:

1. Each `tool_call` with `id` pairs with at most one `tool_result` ;
2. `tool_result` with `call_id` must reference a preceding `tool_call`;
3. Never forward orphan results from trimmed history or client replay unchanged:
   OpenAI rejects them with `Invalid parameter: tool_call_id` and Anthropic returns 400.
4. Anthropic tool IDs accept only `[A-Za-z0-9_-]`; OpenAI may use `|`、`:`、`#`.
   and therefore requires reversible encoding: encode outbound and recover the original on return.

⛔ `repair()` Use only on translation paths. Same-protocol passthrough preserves client request bytes.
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
    """OpenAI-style ID to a reversibly encoded Anthropic-compatible ID."""
    if not value or is_safe_id(value) and not value.startswith(_ENCODED_PREFIX):
        return value
    raw = base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")
    return _ENCODED_PREFIX + raw


def from_anthropic_id(value: str) -> str:
    """`to_anthropic_id` inverse; retain the original if decoding fails."""
    if not value or not value.startswith(_ENCODED_PREFIX):
        return value
    body = value[len(_ENCODED_PREFIX):]
    try:
        return base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return value


def repair(messages: list[Message]) -> tuple[list[Message], list[str]]:
    """Repair pairing: discard orphan/duplicate tool_result blocks; return new messages and drop records.

    Never synthesize missing results; the client owns them. Invented tool output is worse than 400.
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
    """Encode tool IDs for Anthropic, changing IDs only, never content."""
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
