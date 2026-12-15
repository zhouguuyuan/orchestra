"""Provider 适配器基类。

本层只做**同协议直通**；显式启用的跨协议转换由网关 Core IR／codec 承担，
引擎将转换后的请求交给相应上游适配器，不要求另接 LiteLLM。

适配器只干三件事：换 model、换鉴权、把 usage 解析出来。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..types import ProviderSpec, Usage, parse_token_count

PROTOCOL_ANTHROPIC = "anthropic"
PROTOCOL_OPENAI = "openai"
PROTOCOL_RESPONSES = "responses"

# 进来时必须被替掉的鉴权头 —— 否则 Agent 的本地假 key 会漏到上游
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

    # ------------------------------------------------------------------ 出站

    def endpoint(self, query: str = "") -> str:
        """上游 URL。`query` ＝**入站请求的 query string，原样带上**。

        ⛔ 不能不传：客户端会拿 query 开上游的 beta 功能 —— Claude Code 发的就是
        `POST /v1/messages?beta=true`。只拼 `base_url + path` 时这一截会被**静默**
        吃掉（实测：全仓没有一处读 `request.url.query`），表现是「某个功能悄悄没了」，
        而不是报错。空 query ⇒ 不加 `?`（发一个光秃秃的 `?` 是另一件事）。
        """
        url = self.spec.base_url + self.path
        return f"{url}?{query}" if query else url

    def auth_headers(self) -> dict[str, str]:
        raise NotImplementedError

    def session_headers(self, session_id: str | None) -> dict[str, str]:
        """按渠道声明的额外出站头，把 `{session_id}` 换成本次会话 id。

        OpenCode Go 靠 `x-opencode-session` 做路由与 prompt 缓存优化，缺了直接 400。
        替换后为空值的头**丢掉而不是发空串**：发空串等于声称「这是一个会话」，
        上游会当成非法值；不发则退回它自己的报错，更好查。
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
            # 只压紧传输格式，不改动字符串、工具参数或缓存前缀的字段顺序。
            body=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace"),
        )

    # ------------------------------------------------------------------ 入站

    def parse_usage(self, payload: Any) -> Usage | None:
        """从非流式响应体里取 usage。"""
        return None

    def usage_from_stream(self, sse_bytes: bytes) -> Usage | None:
        """从整段 SSE 文本里取 usage（保留给既有调用方/自定义适配器）。"""
        return _scan_sse_usage(self, sse_bytes)

    def stream_usage_collector(self) -> StreamUsageAccumulator | None:
        """默认增量结算；重写整流解析的旧适配器保留原来的有界兼容路径。"""
        if getattr(self.usage_from_stream, "__func__", None) is not ProviderAdapter.usage_from_stream:
            return None
        return StreamUsageAccumulator(self)


# --------------------------------------------------------------------------- 工具

def iter_sse_events(raw: bytes):
    """把 SSE 文本切成 (event_name, data_str)。"""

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
    """逐事件合并用量，只持有计数，不保留回复正文或已解析事件。"""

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
            # 一部分计数已合并也不能冒充完整实测；后续帧不恢复这份不完整读数。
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
    """整流兼容入口与增量路径共用同一份厂商合并规则。"""
    collector = StreamUsageAccumulator(adapter)
    for _name, data in iter_sse_events(raw):
        collector.add(data)
        if collector._done:
            break
    return collector.usage


def _merge_max(acc: dict[str, int], key: str, value: Any) -> None:
    """流式里同一个字段会反复上报 —— 累计量取 max，增量累加由子类决定。"""
    if value is None:
        return
    v = parse_token_count(value)
    acc[key] = max(acc.get(key, 0), v)
