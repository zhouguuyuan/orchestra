"""OpenAI/OpenAI-compatible adapter with native /v1/chat/completions passthrough.

openai_compatible covers DeepSeek, Moonshot, self-hosted one-api/new-api and other
OpenAI-shaped channels by changing base_url rather than code.
"""
from __future__ import annotations

from typing import Any

from ..types import Usage
from .base import PROTOCOL_OPENAI, ProviderAdapter, UpstreamCall, _merge_max


class OpenAICompatAdapter(ProviderAdapter):
    protocol = PROTOCOL_OPENAI
    path = "/v1/chat/completions"

    def auth_headers(self) -> dict[str, str]:
        if not self.api_key:
            raise RuntimeError(f"{self.spec.id}: environment variable {self.spec.api_key_env} not set")
        return {"authorization": f"Bearer {self.api_key}"}

    def prepare(
        self, body: dict, model: str, stream: bool, session_id: str | None = None,
        query: str = "",
    ) -> UpstreamCall:
        payload = dict(body)
        if stream:
            # Without this flag, streamed responses omit usage and actual settlement is impossible.
            opts = dict(payload.get("stream_options") or {})
            opts.setdefault("include_usage", True)
            payload["stream_options"] = opts
        return super().prepare(payload, model, stream, session_id, query)

    def parse_usage(self, payload: Any) -> Usage | None:
        if not isinstance(payload, dict):
            return None
        u = payload.get("usage")
        if not isinstance(u, dict):
            return None
        cached = 0
        details = u.get("prompt_tokens_details")
        if isinstance(details, dict):
            cached = int(details.get("cached_tokens") or 0)
        cached = int(u.get("prompt_cache_hit_tokens") or cached)
        return Usage(
            input_tokens=int(u.get("prompt_tokens") or 0) - cached,
            output_tokens=int(u.get("completion_tokens") or 0),
            cache_read_tokens=cached,
            cache_write_tokens=0,
        )

    def merge_stream_usage(self, obj: Any, acc: dict[str, int]) -> None:
        if not isinstance(obj, dict):
            return
        u = obj.get("usage")
        if not isinstance(u, dict):
            return
        cached = 0
        details = u.get("prompt_tokens_details")
        if isinstance(details, dict):
            cached = int(details.get("cached_tokens") or 0)
        cached = int(u.get("prompt_cache_hit_tokens") or cached)
        _merge_max(acc, "input_tokens", int(u.get("prompt_tokens") or 0) - cached)
        _merge_max(acc, "output_tokens", u.get("completion_tokens"))
        _merge_max(acc, "cache_read_tokens", cached)
