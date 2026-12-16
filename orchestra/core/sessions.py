"""Shared session identity for affinity, usage and routing.

Follow magpie: prefer client-provided native session headers, then a stable prefix hash.
Centralize this rule, formerly embedded in `engine.Gateway.derive_session_id`,
so new Responses/Gemini/admin entry points need not copy it.

Prefix hashes must be stable across turns or affinity/prompt caching fail;
use the complete first user message plus system/tools without truncated sampling.
"""
from __future__ import annotations

import hashlib
import re

from .ir import text_of

# Client native-session headers in descending precedence.
# - x-session-id          Gateway-client convention.
# - x-conversation-id     WorkBuddy / CodeBuddy Code native header, also recognized by magpie.
# - x-opencode-session    OpenCode native session header.
SESSION_HEADERS: tuple[str, ...] = (
    "x-session-id",
    "x-conversation-id",
    "x-opencode-session",
)


def claude_cache_headers(headers: dict[str, str]) -> tuple[tuple[str, str], ...]:
    """从已小写的入站头提取缓存身份；缺失时让 CPA 继续解析 metadata。"""
    return tuple(
        (name, value)
        for name in ("x-claude-code-session-id", "x-claude-code-agent-id")
        if (value := headers.get(name)) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value)
    )


def _digest(prefix: object) -> str:
    import json

    raw = json.dumps(prefix, sort_keys=True, ensure_ascii=False)
    return "sess-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def derive(
    body: dict,
    protocol: str,
    headers: dict[str, str] | None = None,
) -> str:
    """Session ID: explicit header > Anthropic metadata.user_id > stable prefix hash."""
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    for name in SESSION_HEADERS:
        value = headers.get(name)
        if value:
            return value

    if protocol == "responses":
        items = body.get("input")
        if isinstance(items, str):
            first_user = items
        else:
            first_user = next((item for item in (items or [])
                               if isinstance(item, dict) and item.get("role") == "user"), None)
        return _digest([body.get("instructions"), body.get("tools"), first_user])

    if protocol == "anthropic":
        meta = body.get("metadata") or {}
        user = meta.get("user_id")
        if user:
            return f"uid-{hashlib.sha1(str(user).encode()).hexdigest()[:12]}"
        msgs = body.get("messages") or []
        first_user = ""
        for m in msgs:
            if isinstance(m, dict) and m.get("role") == "user":
                first_user = text_of(m.get("content"))
                break
        return _digest([body.get("system"), body.get("tools"), first_user])

    msgs = body.get("messages") or []
    first_user = ""
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user":
            first_user = text_of(m.get("content"))
            break
    first = msgs[0].get("content") if msgs and isinstance(msgs[0], dict) else None
    return _digest([first, body.get("tools"), first_user])
