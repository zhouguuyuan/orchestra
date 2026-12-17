"""Anthropic Messages API 适配器（原生 /v1/messages 直通）。"""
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
            raise RuntimeError(f"{self.spec.id}: 环境变量 {self.spec.api_key_env} 未设置")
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
        """anthropic 流：message_start 给 input，message_delta 给累计 output。"""
        if not isinstance(obj, dict):
            return
        u = obj.get("usage")
        if isinstance(u, dict):
            _merge_max(acc, "input_tokens", u.get("input_tokens"))
            _merge_max(acc, "cache_read_tokens", u.get("cache_read_input_tokens"))
            _merge_max(acc, "cache_write_tokens", u.get("cache_creation_input_tokens"))
        if obj.get("type") == "message_delta" and isinstance(u, dict):
            _merge_max(acc, "output_tokens", u.get("output_tokens"))
        # 有的网关把 usage 放在 message_start.message.usage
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
    """给「要求回传 thinking」的上游补齐历史里缺的 thinking 块。

    实测（2026-10-29，DeepSeek `POST /anthropic/v1/messages`，deepseek-flash）：

      ① thinking=enabled 且**最后一轮 assistant** 含 tool_use、content 里却没有
         thinking 块 ⇒
         400 invalid_request: The `content[].thinking` in the thinking mode
                              must be passed back to the API.
      ② 同一请求补一个空 thinking 块（`thinking:""`、`signature:""`）⇒ 200。
      ③ 把 `thinking` 改成 disabled ⇒ 也 200，但那条会话此后每一轮都拿不到推理。

    ⇒ 选②。缺块的那一轮本来**不是这条腿答的**（会话中途换过渠道），或客户端把
    签不过的 thinking 块丢了；原始推理拿不回来，也不该编 —— 占位块的 thinking
    是空串，不是伪造的推理。下一轮上游给出真 thinking 后，历史自然就补回来了。

    另外该端点认不出 `redacted_thinking`（实测 422 unknown variant），一并摘掉。
    """
    if not isinstance(body, dict):
        return body
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        return body

    # 1. 查找需要补充 thinking 占位块的非末尾 assistant 消息索引
    # （末尾 assistant 是预填充续写，不补）
    indexes_needing_placeholder = set()
    thinking = body.get("thinking")
    # 实测（2026-11-09）：**请求里没有 thinking 字段**时，含 tool_use 的历史同样
    # 被要求回传 thinking 块（400 同一句报错）；只有显式 disabled 才不要求。
    # 旧判据只认 enabled ⇒ 从别的渠道切过来、客户端没带 thinking 的会话每次 400。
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

    # 2. 检查是否有 redacted_thinking 需要剔除
    has_redacted = any(
        isinstance(m, dict)
        and isinstance(m.get("content"), list)
        and any(isinstance(b, dict) and b.get("type") == "redacted_thinking" for b in m["content"])
        for m in raw_messages
    )

    if not indexes_needing_placeholder and not has_redacted:
        return body

    # 3. 产生修改副本，不修改传入的原始结构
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
    """把 inline tool_definition 降级为顶层自定义工具 + tool_reference。

    DeepSeek 的 `/anthropic` 端点返回 422 `unknown variant tool_definition,
    expected tool_reference`。Anthropic beta 的语义允许把已知工具放到顶层 `tools`
    再从消息里引用；该降级只对显式声明不支持 inline additions 的 provider 执行。
    这会让 top-level tools 前缀改变（缓存失效），但不丢工具定义，也不删掉历史调用。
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
                        # DeepSeek 不支持 inline server/MCP tool 定义；别把它们原样
                        # 送回去触发 422，但保留其它支持的消息块与工具定义。
                        changed = True
                        continue
                    # Anthropic-compatible downstream 只收标准 user-defined tool 字段；
                    # 丢掉 Claude-only 的 inline/cache 控制字段，保留 strict（若有）。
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
