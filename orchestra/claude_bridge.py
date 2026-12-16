"""CliWeave model bridge adapter; Orchestra/client retain pools, costs and tool-execution authority."""
import json
import logging

from .native_plugin import INSTALL, module

log = logging.getLogger(__name__)

# The native CLI receives history as one JSON prompt. Leave room for its own
# system instructions, MCP catalog and response when importing large histories.
NATIVE_PROMPT_BUDGET = 768 * 1024
HISTORICAL_TOOL_TEXT_LIMIT = 16 * 1024
_OMITTED_TOOL_TEXT = "\n[Earlier tool output exceeded the limit; full text remains in client history. Head and tail retained here.]\n"
_OMITTED_IMAGE = "[Images from earlier tool results remain in client history; this model sees only this note.]"

try:
    _plugin = module("orchestra")
    _Base = _plugin.ClaudeBridgeSession
    _history = module("bridge").importable_history
    _coalesce = getattr(module("protocols"), "coalesce_messages", None)
except ValueError:
    _Base = object
    _history = None
    _coalesce = None


def bridge_enabled(cfg) -> bool:
    return (cfg.settings.get("native_claude_bridge") is True
            or cfg.settings.get("native_cliweave_bridge") is True)


def bridges(cfg, target) -> bool:
    if cfg.settings.get("native_cliweave_bridge") is True:
        return target.channel in {"claude-official", "codex-official"}
    return cfg.settings.get("native_claude_bridge") is True and target.channel == "claude-official"


def session_for(target, timeout=600):
    # 旧开关和旧插件仍可使用 Claude；Codex 必须由新插件显式提供工厂。
    if target.channel == "claude-official":
        return ClaudeBridgeSession(target, timeout)
    from types import SimpleNamespace
    from . import codex_session
    from .server_search import relay_tool

    factory = getattr(module("orchestra"), "session_for", None)
    if factory is None:
        raise ValueError("Codex bridging requires CliWeave >= 0.3.0; the Claude-only flag remains available")
    connection = SimpleNamespace(prepare_session=codex_session.prepare_codex_session)
    return factory(target, timeout=timeout, connection=connection,
                   tool_adapter=lambda tool: tool if tool.get("type", "custom") == "custom" else relay_tool(tool))


def importable_history(body, results):
    return _history is not None and _history(body, results)


def coalesce_history(body):
    """Validate and assemble fragmented turns for hosts that bypass the plugin HTTP server."""
    if _coalesce is None:
        return body
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or any(
        not isinstance(message, dict) or not isinstance(message.get("role"), str)
        or not isinstance(message.get("content"), (str, list))
        or isinstance(message["content"], list) and any(not isinstance(block, dict) for block in message["content"])
        for message in messages
    ):
        raise ValueError("messages must contain valid roles and text or content blocks")
    return {**body, "messages": _coalesce(messages)}


def _may_clip(text):
    # UTF-8 每个字符最多四字节；这里只排除肯定不超限的文本，实际裁剪按字节判断。
    return isinstance(text, str) and len(text) > HISTORICAL_TOOL_TEXT_LIMIT // 4


def _clip_candidate(block):
    if not isinstance(block, dict) or block.get("type") != "tool_result":
        return False
    content = block.get("content")
    if isinstance(content, list):
        return any(isinstance(part, dict) and part.get("type") == "text" and _may_clip(part.get("text"))
                   for part in content)
    return _may_clip(content)


def _clip_tool_text(text):
    if not _may_clip(text):
        return text
    encoded = text.encode("utf-8")
    if len(encoded) <= HISTORICAL_TOOL_TEXT_LIMIT:
        return text
    half = (HISTORICAL_TOOL_TEXT_LIMIT - len(_OMITTED_TOOL_TEXT.encode())) // 2
    return (encoded[:half].decode("utf-8", errors="ignore") + _OMITTED_TOOL_TEXT
            + encoded[-half:].decode("utf-8", errors="ignore"))


def _clip_tool_result(block):
    content = block.get("content")
    if isinstance(content, list):
        content = [
            {**part, "text": _clip_tool_text(part["text"])}
            if isinstance(part, dict) and part.get("type") == "text" and "text" in part else part
            for part in content
        ]
    else:
        content = _clip_tool_text(content)
    return {**block, "content": content} if content != block.get("content") else block


def _omit_tool_image(block):
    content = block.get("content")
    if block.get("type") != "tool_result" or not isinstance(content, list):
        return block
    if not any(isinstance(part, dict) and part.get("type") == "image" for part in content):
        return block
    return {**block, "content": [
        {"type": "text", "text": _OMITTED_IMAGE}
        if isinstance(part, dict) and part.get("type") == "image" else part
        for part in content
    ]}


def completed_tool_recovery(body):
    """Start a reply from caller-supplied results without offering tools."""
    messages = list(body["messages"])
    last_assistant = max(i for i, message in enumerate(messages) if message.get("role") == "assistant")
    for index in range(last_assistant + 1, len(messages)):
        message = messages[index]
        if message.get("role") == "user" and isinstance(message.get("content"), list):
            messages[index] = {**message, "content": [
                _omit_tool_image(block) if isinstance(block, dict) else block for block in message["content"]
            ]}
    return {**body, "messages": messages, "tools": [], "tool_choice": {"type": "none"}}


def completed_tool_http_prompt(body):
    from .native_messages import prompt_messages

    history = prompt_messages(_native_history(body)["messages"])
    return ("Use the completed tool results and conversation below to answer the last user request. "
            "Respond in text based on the supplied results.\n"
            + json.dumps({"messages": history}, ensure_ascii=False, separators=(",", ":")))


def _native_history(body):
    messages = []
    for message in body.get("messages", []):
        content = message.get("content")
        if message.get("role") == "assistant" and isinstance(content, list):
            # Thinking and its signatures are opaque to the new CLI session.
            content = [b for b in content if not isinstance(b, dict)
                       or b.get("type") not in {"thinking", "redacted_thinking"}]
            if not content:
                continue
            message = {**message, "content": content}
        messages.append(message)

    def size(value):
        return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))

    # Imported historical images cannot be consumed as images by the CLI's
    # JSON prompt. Avoid encoding them as a large, meaningless string.
    last_assistant = next((i for i in range(len(messages) - 1, -1, -1)
                           if messages[i].get("role") == "assistant"), 0)
    candidates = {}
    for index in range(last_assistant):
        message = messages[index]
        content = message.get("content")
        if message.get("role") != "user" or not isinstance(content, list):
            continue
        visible = [_omit_tool_image(b) if isinstance(b, dict) else b for b in content]
        if visible != content:
            messages[index] = {**message, "content": visible}
        if any(_clip_candidate(b) for b in visible):
            candidates[index] = visible

    # 没有可裁剪项就无需编码整段历史；最新交互始终按原样保留。
    if not candidates:
        return {**body, "messages": messages}
    remaining = (sum(size(m) for i, m in enumerate(messages) if i not in candidates)
                 + 2 * len(messages) + size(body.get("system", [])) + size(body.get("tools", [])))
    # 从新到旧计量。仅较新的原文就已超限时，更早的候选必定要裁剪，不编码其原文。
    sizes = {}
    for index in reversed(candidates):
        if remaining > NATIVE_PROMPT_BUDGET:
            break
        sizes[index] = size(messages[index])
        remaining += sizes[index]
    clipped = 0
    for index, content in candidates.items():
        if remaining <= NATIVE_PROMPT_BUDGET:
            break
        reduced = [_clip_tool_result(b) if _clip_candidate(b) else b for b in content]
        clipped += sum(before != after for before, after in zip(content, reduced))
        messages[index] = {**messages[index], "content": reduced}
        remaining += size(messages[index]) - sizes.get(index, 0)
    if clipped:
        log.info("Native Claude history: shortened %d historical tool results; prompt payload %d bytes",
                 clipped, remaining)
    return {**body, "messages": messages}


class ClaudeBridgeSession(_Base):
    def __init__(self, target, timeout=600):
        if _Base is object:
            raise ValueError(INSTALL)
        from . import super_session
        from .server_search import relay_tool

        super().__init__(target, timeout, connection=super_session,
            tool_adapter=lambda tool: tool if tool.get("type", "custom") == "custom" else relay_tool(tool))

    async def start(self, body):
        return await super().start(_native_history(body))
