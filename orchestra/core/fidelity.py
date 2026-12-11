"""跨协议翻译的**保真度**：哪些语义在出口协议上无法表达。

magpie 的基础里，翻译不是一个「尽力而为」的黑盒：无法表达的字段必须
**被记录**，而不是静默丢掉。静默丢弃正是本仓最反对的那类失效 ——
「某个功能悄悄没了」比报错难查得多。

本模块只回答「会丢什么」，不决定怎么办：
- 引擎把具体损失写进日志；`x-gateway-reason` 只标记翻译方向；
- 路由层不因它改变候选（能力过滤仍由 `inspect` + `ModelSpec.capabilities` 负责）。
"""
from __future__ import annotations

from .ir import Request

LOSS_TEXT: dict[str, str] = {
    "thinking_budget": "推理预算（出口协议没有等价字段）",
    "top_k": "top_k（Chat Completions 不支持）",
    "cache_control": "prompt 缓存断点（跨协议不保证缓存命中）",
    "metadata": "请求 metadata（只用于归因，不影响语义）",
    "response_format": "response_format / 结构化输出约束",
    "reasoning_effort": "reasoning_effort（Anthropic 用 thinking.budget_tokens）",
    "parallel_tool_calls": "parallel_tool_calls 开关",
    "documents": "文档/文件块（IR 只表达文本与图片）",
    "tool_result_image": "工具结果里的图片（Chat 的 tool 消息只能放文本）",
    "deferred_tool_loading": "工具延迟加载（Chat 不支持；已改为全量函数定义，搜索引用保留为文本）",
}


def _features(value: object):
    """遍历结构而不复制正文/base64；文本里的字段名不算协议字段。"""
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
    """返回这次翻译会丢掉的语义键（空列表 = 无损）。"""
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
    # 两种协议都能表达 stop 序列 ⇒ 不是损失（不要误报）
    if "documents" in features:
        out.append("documents")
    return out


def describe(keys: list[str]) -> str:
    return "; ".join(LOSS_TEXT.get(k, k) for k in keys)
