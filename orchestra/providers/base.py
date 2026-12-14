"""Provider adapter base class.

This layer handles same-protocol passthrough only. Explicit cross-protocol translation belongs to gateway Core IR/codecs;
the engine passes converted requests to upstream adapters without requiring LiteLLM.

Adapters change model and authentication, then parse usage.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..types import ProviderSpec, Usage

PROTOCOL_ANTHROPIC = "anthropic"
PROTOCOL_OPENAI = "openai"
PROTOCOL_RESPONSES = "responses"

# Replace incoming authentication headers so the Agent’s local placeholder key never leaks upstream.
STRIP_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "host",
        "content-length",
        "accept-encoding",
        "connection",
    }
)


@dataclass
class UpstreamCall:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


class ProviderAdapter:
    protocol = PROTOCOL_OPENAI
    path = "/v1/chat/completions"

    def __init__(self, spec: ProviderSpec, api_key: str | None) -> None:
        self.spec = spec
        self.api_key = api_key

    # ------------------------------------------------------------------ Outbound

    def endpoint(self, query: str = "") -> str:
        """Upstream URL. `query` means the incoming request query string, passed through unchanged.

        Clients use query parameters for upstream beta features; Claude Code sends
        `POST /v1/messages?beta=true`. Constructing only `base_url + path` silently
        loses those parameters. Observed: no code read `request.url.query`, causing silent feature loss
        rather than errors. An empty query adds no `?`; a bare `?` has different semantics.
        """
        url = self.spec.base_url + self.path
        return f"{url}?{query}" if query else url

    def auth_headers(self) -> dict[str, str]:
        raise NotImplementedError

    def session_headers(self, session_id: str | None) -> dict[str, str]:
        """Apply channel-declared extra outbound headers, replacing `{session_id}` with the current session ID.

        OpenCode Go requires `x-opencode-session` for routing and prompt-cache optimization, returning400 when absent.
        Omit headers whose replacement is empty rather than sending empty strings, which falsely claim a session
        and may be rejected; omission preserves upstream’s own diagnostic error.
        """
        out: dict[str, str] = {}
        for key, value in (self.spec.headers or {}).items():
            rendered = value.replace("{session_id}", session_id or "") if isinstance(value, str) else str(value)
            if rendered:
                out[key] = rendered
        return out

    def prepare(
        self, body: dict, model: str, stream: bool, session_id: str | None = None,
        query: str = "",
    ) -> UpstreamCall:
        payload = dict(body)
        payload["model"] = model
        payload["stream"] = stream
        headers = {"content-type": "application/json"}
        headers.update(self.session_headers(session_id))
        headers.update(self.auth_headers())
        headers["accept"] = "text/event-stream" if stream else "application/json"
        return UpstreamCall(
            url=self.endpoint(query),
            headers=headers,
            body=json.dumps(payload).encode("utf-8"),
        )

    # ------------------------------------------------------------------ Inbound

    def parse_usage(self, payload: Any) -> Usage | None:
        """Extract usage from a nonstreaming response body."""
        return None

    def usage_from_stream(self, sse_bytes: bytes) -> Usage | None:
        """Extract usage from complete SSE text for existing callers/custom adapters."""
        return _scan_sse_usage(self, sse_bytes)

    def stream_usage_collector(self) -> StreamUsageAccumulator | None:
        """Use incremental settlement by default; legacy adapters overriding whole-stream parsing retain bounded compatibility."""
        if getattr(self.usage_from_stream, "__func__", None) is not ProviderAdapter.usage_from_stream:
            return None
        return StreamUsageAccumulator(self)


# --------------------------------------------------------------------------- Helpers

def iter_sse_events(raw: bytes):
    """Split SSE text into (event_name, data_str)."""

    def _gen():
        for block in raw.split(b"\n\n"):
            if not block.strip():
                continue
            name = None
            data_lines = []
            for line in block.split(b"\n"):
                if line.startswith(b"event:"):
                    name = line[6:].strip().decode("utf-8", "replace")
                elif line.startswith(b"data:"):
                    data_lines.append(line[5:].strip().decode("utf-8", "replace"))
            if data_lines:
                yield name, "\n".join(data_lines)

    return _gen()


class StreamUsageAccumulator:
    """Merge usage event by event, retaining counters only, not response text or parsed events."""

    def __init__(self, adapter: ProviderAdapter) -> None:
        self.adapter = adapter
        self.acc: dict[str, int] = {}
        self._done = False
        self._invalid_usage = False

    def add(self, data: str) -> None:
        if self._done or self._invalid_usage:
            return
        if data.strip() == "[DONE]":
            self._done = True
            return
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            return
        try:
            self.adapter.merge_stream_usage(obj, self.acc)
        except (TypeError, ValueError, OverflowError):
            # Partial merged counters are not complete measured usage; later frames cannot restore an incomplete reading.
            self.acc.clear()
            self._invalid_usage = True

    @property
    def usage(self) -> Usage | None:
        if self._invalid_usage or not self.acc:
            return None
        return Usage(
            input_tokens=self.acc.get("input_tokens", 0),
            output_tokens=self.acc.get("output_tokens", 0),
            cache_read_tokens=self.acc.get("cache_read_tokens", 0),
            cache_write_tokens=self.acc.get("cache_write_tokens", 0),
        )


def _scan_sse_usage(adapter: ProviderAdapter, raw: bytes) -> Usage | None:
    """Whole-stream compatibility and incremental paths share vendor merging rules."""
    collector = StreamUsageAccumulator(adapter)
    for _name, data in iter_sse_events(raw):
        collector.add(data)
        if collector._done:
            break
    return collector.usage


def _merge_max(acc: dict[str, int], key: str, value: Any) -> None:
    """Repeated streaming fields are cumulative; use max, with subclass-specific handling for incremental counts."""
    if value is None:
        return
    try:
        v = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Cannot parse upstream usage counters") from exc
    acc[key] = max(acc.get(key, 0), v)
