"""Protocol codec registry.

`protocol` Names match existing provider-adapter protocols (`anthropic` / `openai`),
so routing can directly use `GatewayRequest.protocol` to query the registry.
"""
from __future__ import annotations

from .base import Codec
from .anthropic import AnthropicCodec
from .openai import OpenAICodec

CODECS: dict[str, Codec] = {
    "anthropic": AnthropicCodec(),
    "openai": OpenAICodec(),
}


def codec_for(protocol: str) -> Codec:
    try:
        return CODECS[protocol]
    except KeyError:
        raise ValueError(f"Unknown protocol {protocol!r}; available:{sorted(CODECS)}") from None


__all__ = ["Codec", "CODECS", "codec_for", "AnthropicCodec", "OpenAICodec"]
