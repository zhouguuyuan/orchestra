"""Anthropic Messages adapter for native /v1/messages passthrough."""
from __future__ import annotations

from typing import Any

from ..types import Usage, parse_token_count
from .base import PROTOCOL_ANTHROPIC, ProviderAdapter, UpstreamCall, _merge_max

API_VERSION = "2023-06-01"


class AnthropicAdapter(ProviderAdapter):
    protocol = PROTOCOL_ANTHROPIC
    path = "/v1/messages"

    def prepare(
        self, body: dict, model: str, stream: bool, session_id: str | None = None,
        query: str = "",
    ) -> UpstreamCall:
        if not self.spec.supports_inline_tool_additions:
            body = lower_inline_tool_additions(body)
        if self.spec.thinking_echo_required:
            body = repair_thinking_history(_clean_references(body))
        return super().prepare(body, model, stream, session_id, query)

    def auth_headers(self) -> dict[str, str]:
        if not self.api_key:
            raise RuntimeError(f"{self.spec.id}: environment variable {self.spec.api_key_env} is not set")
        return {
            "x-api-key": self.api_key,
            "anthropic-version": API_VERSION,
        }

    def parse_usage(self, payload: Any) -> Usage | None:
        if not isinstance(payload, dict):
            return None
        u = payload.get("usage")
        if not isinstance(u, dict):
            return None
        return Usage(
            input_tokens=parse_token_count(u.get("input_tokens")),
            output_tokens=parse_token_count(u.get("output_tokens")),
            cache_read_tokens=parse_token_count(u.get("cache_read_input_tokens")),
            cache_write_tokens=parse_token_count(u.get("cache_creation_input_tokens")),
        )

    def merge_stream_usage(self, obj: Any, acc: dict[str, int]) -> None:
        """Anthropic streams: message_start provides input; message_delta provides cumulative output."""
        if not isinstance(obj, dict):
            return
        u = obj.get("usage")
        if isinstance(u, dict):
            _merge_max(acc, "input_tokens", u.get("input_tokens"))
            _merge_max(acc, "cache_read_tokens", u.get("cache_read_input_tokens"))
            _merge_max(acc, "cache_write_tokens", u.get("cache_creation_input_tokens"))
        if obj.get("type") == "message_delta" and isinstance(u, dict):
            _merge_max(acc, "output_tokens", u.get("output_tokens"))
        # Some gateways place usage in message_start.message.usage.
        msg = obj.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
            mu = msg["usage"]
            _merge_max(acc, "input_tokens", mu.get("input_tokens"))
            _merge_max(acc, "output_tokens", mu.get("output_tokens"))
            _merge_max(acc, "cache_read_tokens", mu.get("cache_read_input_tokens"))
            _merge_max(acc, "cache_write_tokens", mu.get("cache_creation_input_tokens"))


_THINKING_PLACEHOLDER = {"type": "thinking", "thinking": "", "signature": ""}


def _clean_references(body: dict) -> dict:
    # 在工具定义提升后检查最终目录。不要递归修改工具参数或删除配对的结果。
    names = {t["name"] for t in body.get("tools") or []
             if isinstance(t, dict) and isinstance(t.get("name"), str)}

    def clean(blocks):
        result = []
        for block in blocks:
            if isinstance(block, dict):
                kind = block.get("type")
                ref = block.get("tool") if kind == "tool_addition" else block
                if isinstance(ref, dict) and ref.get("type") == "tool_reference":
                    name = ref.get("name" if kind == "tool_addition" else "tool_name")
                    if not isinstance(name, str) or name not in names:
                        continue
                if kind == "tool_result" and isinstance(block.get("content"), list) and block["content"]:
                    block = {**block, "content": clean(block["content"]) or ""}
            result.append(block)
        return result

    out = dict(body)
    if isinstance(body.get("system"), list):
        out["system"] = clean(body["system"])
    if isinstance(body.get("messages"), list):
        messages = []
        for message in body["messages"]:
            if isinstance(message, dict) and isinstance(message.get("content"), list) and message["content"]:
                content = clean(message["content"])
                if not content:
                    continue
                message = {**message, "content": content}
            messages.append(message)
        out["messages"] = messages
    return out


def repair_thinking_history(body: dict) -> dict:
    """Add missing historical thinking placeholders only for upstreams requiring replayed thinking blocks.

    Observed on 2026-10-29 with DeepSeek `POST /anthropic/v1/messages`,deepseek-flash):

      1. With thinking enabled, the last assistant turn contained tool_use but no
         thinking block, producing
         400 invalid_request: The `content[].thinking` in the thinking mode
                              must be passed back to the API.
      2. Adding an empty thinking block to the same request,`thinking:""`、`signature:""`)⇒ 200.
      3. Changing `thinking` to disabled also returned 200, but removed reasoning from all subsequent session turns.

    Choose option2. The missing turn came from another route after a session switch, or the client
    removed an unverifiable thinking block. Original reasoning cannot be recovered and must not be invented;
    the placeholder has empty thinking text, not fabricated reasoning. A later real upstream thinking block restores history naturally.

    The endpoint also rejects `redacted_thinking` with 422 unknown variant; remove it as well.
    """
    if not isinstance(body, dict):
        return body
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        return body

    #1. Find nonfinal assistant messages requiring thinking placeholders.
    # The final assistant message is prefill continuation; do not add a placeholder.
    indexes_needing_placeholder = set()
    thinking = body.get("thinking")
    # Observed on 2026-11-09: even without a thinking request field, history containing tool_use
    # requires replayed thinking blocks and returns the same400 otherwise. Only explicit disabled exempts it.
    # The old enabled-only criterion caused repeated400 after switching routes when clients omitted thinking.
    thinking_type = thinking.get("type") if isinstance(thinking, dict) else None
    if thinking_type in (None, "enabled", "adaptive"):
        last_idx = len(raw_messages) - 1
        for i, m in enumerate(raw_messages):
            if i >= last_idx:
                break
            if isinstance(m, dict) and m.get("role") == "assistant":
                content = m.get("content")
                if isinstance(content, list) and content:
                    types = {b.get("type") for b in content if isinstance(b, dict)}
                    if "tool_use" in types and "thinking" not in types:
                        indexes_needing_placeholder.add(i)

    #2. Check whether redacted_thinking needs removal.
    has_redacted = any(
        isinstance(m, dict)
        and isinstance(m.get("content"), list)
        and any(isinstance(b, dict) and b.get("type") == "redacted_thinking" for b in m["content"])
        for m in raw_messages
    )

    if not indexes_needing_placeholder and not has_redacted:
        return body

    #3. Create a modified copy without mutating the original input structure.
    messages: list = []
    for i, message in enumerate(raw_messages):
        if not isinstance(message, dict):
            messages.append(message)
            continue
        content = message.get("content")
        if isinstance(content, list):
            if has_redacted and any(isinstance(b, dict) and b.get("type") == "redacted_thinking" for b in content):
                content = [
                    b for b in content
                    if not (isinstance(b, dict) and b.get("type") == "redacted_thinking")
                ]
                message = {**message, "content": content}
            if i in indexes_needing_placeholder:
                message = {
                    **message,
                    "content": [dict(_THINKING_PLACEHOLDER), *content],
                }
        messages.append(message)

    return {**body, "messages": messages}


def lower_inline_tool_additions(body: dict) -> dict:
    """Degrade inline tool_definition into top-level custom tools and tool_reference.

    DeepSeek’s `/anthropic` endpoint returns 422 `unknown variant tool_definition,
    expected tool_reference`. Anthropic beta semantics allow known tools at top level `tools`
    and references from messages. Apply this adaptation only to providers explicitly declaring no inline additions support.
    This changes the top-level tools prefix and invalidates cache, but preserves definitions and historical calls.
    """
    out = dict(body)
    tools = list(body.get("tools") or [])
    by_name = {
        t.get("name"): i for i, t in enumerate(tools)
        if isinstance(t, dict) and isinstance(t.get("name"), str)
    }
    changed = False

    def lower_blocks(content: Any) -> Any:
        nonlocal changed
        if not isinstance(content, list):
            return content
        result = []
        for block in content:
            if not isinstance(block, dict):
                result.append(block)
                continue
            if block.get("type") == "tool_addition":
                tool = block.get("tool")
                if isinstance(tool, dict) and tool.get("type") == "tool_definition":
                    definition = tool.get("definition")
                    if not isinstance(definition, dict):
                        changed = True
                        continue
                    name = definition.get("name")
                    schema = definition.get("input_schema")
                    if not isinstance(name, str) or not isinstance(schema, dict):
                        # DeepSeek does not support inline server/MCP tool definitions. Do not replay them
                        # into422 errors; retain other supported message blocks and definitions.
                        changed = True
                        continue
                    # Anthropic-compatible downstreams accept standard user-defined tool fields only.
                    # Remove Claude-only inline/cache controls while retaining strict when present.
                    normalized = {
                        key: definition[key]
                        for key in ("name", "description", "input_schema", "strict")
                        if key in definition
                    }
                    if name in by_name:
                        tools[by_name[name]] = normalized
                    else:
                        by_name[name] = len(tools)
                        tools.append(normalized)
                    ref = dict(block)
                    ref["tool"] = {"type": "tool_reference", "name": name}
                    result.append(ref)
                    changed = True
                    continue
            result.append(block)
        return result

    system = body.get("system")
    if isinstance(system, list):
        out["system"] = lower_blocks(system)
    messages = body.get("messages")
    if isinstance(messages, list):
        out["messages"] = [
            {**message, "content": lower_blocks(message.get("content"))}
            if isinstance(message, dict) else message
            for message in messages
        ]
    if changed:
        out["tools"] = tools
    return out
