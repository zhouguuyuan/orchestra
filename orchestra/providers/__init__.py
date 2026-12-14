"""Adapter registry."""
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
    """Map adapter names to protocols so routing rejects incompatible candidates before execution."""
    cls = REGISTRY.get(adapter_name)
    if cls is None:
        raise ValueError(f"Unknown adapter {adapter_name!r}; available:{sorted(REGISTRY)}")
    return cls.protocol


def build(spec: ProviderSpec, api_key: str | None) -> ProviderAdapter:
    try:
        cls = REGISTRY[spec.adapter]
    except KeyError:
        raise ValueError(
            f"provider {spec.id}: unknown adapter {spec.adapter!r};"
            f"Available:{sorted(REGISTRY)}"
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
