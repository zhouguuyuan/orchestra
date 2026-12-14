"""Cross-protocol translation fidelity: semantics unrepresentable in the destination protocol.

Following magpie’s design, translation is not an opaque best-effort operation: record
unrepresentable fields instead of silently dropping them.
Silent feature loss is harder to diagnose than an explicit error.

This module identifies losses without deciding policy:
- The engine logs specific losses; `x-gateway-reason` only marks translation direction;
- Routing does not change candidates based on this report; capability filtering remains with `inspect` + `ModelSpec.capabilities` .
"""
from __future__ import annotations

from .ir import Request

LOSS_TEXT: dict[str, str] = {
    "thinking_budget": "Reasoning budget has no equivalent destination field",
    "top_k": "Chat Completions does not support top_k",
    "cache_control": "Prompt-cache breakpoints do not guarantee cross-protocol hits",
    "metadata": "Request metadata is attribution-only and does not affect semantics",
    "response_format": "response_format / structured-output constraints",
    "reasoning_effort": "reasoning_effort; Anthropic uses thinking.budget_tokens",
    "parallel_tool_calls": "parallel_tool_calls switch",
    "documents": "Document/file blocks; IR represents only text and images",
    "tool_result_image": "Images in tool results; Chat tool messages accept text only",
    "deferred_tool_loading": "Deferred tool loading; Chat receives complete function definitions and search references as text",
}


def _features(value: object):
    """Walk structure without copying text/base64; field names inside text are not protocol fields."""
    if isinstance(value, dict):
        if "cache_control" in value:
            yield "cache_control"
        if value.get("type") in ("document", "file"):
            yield "documents"
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from _features(child)
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, (dict, list)):
                yield from _features(child)


def losses(req: Request, outbound: str) -> list[str]:
    """Return semantic keys lost in this translation; an empty list means lossless."""
    out: list[str] = []
    raw = req.raw or {}
    features = set(_features(raw))
    if outbound == "openai":
        if req.thinking is not None and req.thinking.budget_tokens:
            out.append("thinking_budget")
        if req.top_k is not None:
            out.append("top_k")
        if raw.get("metadata"):
            out.append("metadata")
        if "cache_control" in features:
            out.append("cache_control")
        if any(isinstance(tool, dict) and tool.get("defer_loading") is True
               for tool in raw.get("tools") or []):
            out.append("deferred_tool_loading")
        if any(
            p.kind == "tool_result" and (p.media_type or p.url or p.data)
            for m in req.messages for p in m.parts
        ):
            out.append("tool_result_image")
    elif outbound == "anthropic":
        if raw.get("response_format"):
            out.append("response_format")
        if raw.get("reasoning_effort") is not None:
            out.append("reasoning_effort")
        if raw.get("parallel_tool_calls") is not None:
            out.append("parallel_tool_calls")
    # Both protocols support stop sequences; do not report a false loss.
    if "documents" in features:
        out.append("documents")
    return out


def describe(keys: list[str]) -> str:
    return "; ".join(LOSS_TEXT.get(k, k) for k in keys)
