"""适配器注册表。"""
from __future__ import annotations

from ..types import ProviderSpec
from .anthropic import AnthropicAdapter
from .base import (
    PROTOCOL_ANTHROPIC,
    PROTOCOL_OPENAI,
    PROTOCOL_RESPONSES,
    ProviderAdapter,
)
from .openai_compat import OpenAICompatAdapter
from .responses import ResponsesAdapter

REGISTRY: dict[str, type[ProviderAdapter]] = {
    "anthropic": AnthropicAdapter,
    "openai": OpenAICompatAdapter,
    "openai_compatible": OpenAICompatAdapter,
    "responses": ResponsesAdapter,
}


def protocol_of(adapter_name: str) -> str:
    """适配器名 → 它说哪种协议。用于路由阶段就挡掉不兼容的候选。"""
    cls = REGISTRY.get(adapter_name)
    if cls is None:
        raise ValueError(f"未知 adapter {adapter_name!r}；可用：{sorted(REGISTRY)}")
    return cls.protocol


def build(spec: ProviderSpec, api_key: str | None) -> ProviderAdapter:
    try:
        cls = REGISTRY[spec.adapter]
    except KeyError:
        raise ValueError(
            f"provider {spec.id}: 未知 adapter {spec.adapter!r}；"
            f"可用：{sorted(REGISTRY)}"
        ) from None
    return cls(spec, api_key)


__all__ = [
    "PROTOCOL_ANTHROPIC",
    "PROTOCOL_OPENAI",
    "PROTOCOL_RESPONSES",
    "REGISTRY",
    "AnthropicAdapter",
    "OpenAICompatAdapter",
    "ProviderAdapter",
    "ResponsesAdapter",
    "build",
    "protocol_of",
]
