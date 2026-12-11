"""协议 codec 注册表。

`protocol` 名与既有 provider adapter 的协议名对齐（`anthropic` / `openai`），
因此路由层可以直接拿 `GatewayRequest.protocol` 查表。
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
        raise ValueError(f"未知协议 {protocol!r}；可用：{sorted(CODECS)}") from None


__all__ = ["Codec", "CODECS", "codec_for", "AnthropicCodec", "OpenAICodec"]
