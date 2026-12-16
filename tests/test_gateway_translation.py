"""End-to-end cross-protocol contract: engine -> adapter -> upstream -> codec -> client.

Use `httpx.MockTransport` mock upstreams without processes. Verify semantics:
an Anthropic client completes a round trip through an OpenAI upstream, and the ledger settles
upstream usage. test_gateway_e2e covers real HTTP and retry behavior.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import yaml

from orchestra.config import GatewayConfig
from orchestra.engine import Gateway, GatewayError
from orchestra.router.affinity import scope_key


def _write_cfg(
    tmp_path: Path,
    *,
    translate: bool = True,
    protocols: dict | None = None,
    adapter: str = "openai_compatible",
) -> GatewayConfig:
    provider = {
        "adapter": adapter,
        "base_url": "http://up.test",
        "api_key_env": "TRANSLATE_KEY",
        "cache_domain": "ds",
        "billing": "payg",
        "tier": 1,
        "models": {"ds-chat": {}},
    }
    if translate:
        provider["translate"] = True
    if protocols:
        provider["protocols"] = protocols
    raw = {
        "providers": {"ds": provider},
        "model_aliases": {"claude-alias": ["ds/ds-chat"]},
    }
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return GatewayConfig.load(path)


def _anthropic_body(stream: bool = False) -> dict:
    return {
        "model": "claude-alias",
        "max_tokens": 32,
        "system": "be terse",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": stream,
    }


OPENAI_REPLY = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "model": "ds-chat",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hi from openai"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
}


def _gateway(tmp_path: Path, handler, **cfg_kw) -> Gateway:
    cfg = _write_cfg(tmp_path, **cfg_kw)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Gateway(cfg, tmp_path / "ledger.db", client=client)


def test_anthropic_request_translated_to_openai_and_back(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=OPENAI_REPLY)

    gw = _gateway(tmp_path, handler)

    async def go():
        return await gw.handle("anthropic", _anthropic_body(), {"x-session-id": "s1"})

    result = asyncio.run(go())
    assert seen["path"] == "/v1/chat/completions"
    assert seen["body"]["model"] == "ds-chat"
    assert seen["body"]["messages"][0] == {"role": "system", "content": "be terse"}
    assert result.provider_id == "ds"
    assert result.body["type"] == "message"
    assert result.body["content"][0]["text"] == "hi from openai"
    assert result.body["stop_reason"] == "end_turn"
    assert result.body["usage"]["input_tokens"] == 7
    assert result.body["usage"]["output_tokens"] == 3
    # Record translation in the reason header so diagnostics distinguish it from passthrough.
    assert "translate:anthropic->openai" in result.decision_reason


def test_openai_reply_stream_translated_to_anthropic_sse(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")

    chunks = [
        {"id": "c1", "object": "chat.completion.chunk", "model": "ds-chat",
         "choices": [{"index": 0, "delta": {"role": "assistant"},
                      "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "ds-chat",
         "choices": [{"index": 0, "delta": {"content": "hi"},
                      "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "ds-chat",
         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "ds-chat",
         "choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 1}},
    ]
    sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=sse.encode(), headers={"content-type": "text/event-stream"}
        )

    gw = _gateway(tmp_path, handler)

    async def go():
        result = await gw.handle(
            "anthropic", _anthropic_body(stream=True), {"x-session-id": "s2"}
        )
        out = b""
        async for piece in result.stream:
            out += piece
        return out.decode()

    text = asyncio.run(go())
    assert "event: message_start" in text
    assert "event: content_block_delta" in text
    assert '"text": "hi"' in text or '"text":"hi"' in text
    assert "event: message_stop" in text


def test_without_translate_cross_protocol_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("Must not send a cross-protocol request")

    gw = _gateway(tmp_path, handler, translate=False)

    async def go():
        await gw.handle("anthropic", _anthropic_body(), {"x-session-id": "s3"})

    with pytest.raises(GatewayError) as exc:
        asyncio.run(go())
    assert exc.value.status == 503
    assert "Protocol mismatch" in exc.value.message


def test_native_protocol_endpoint_needs_no_translation(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "msg_1", "type": "message", "role": "assistant",
                "model": "ds-chat",
                "content": [{"type": "text", "text": "native"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 2, "output_tokens": 1},
            },
        )

    gw = _gateway(
        tmp_path, handler, translate=False,
        protocols={"anthropic": "http://up.test/anthropic"},
    )

    async def go():
        return await gw.handle("anthropic", _anthropic_body(), {"x-session-id": "s4"})

    result = asyncio.run(go())
    assert seen["path"] == "/anthropic/v1/messages"
    assert seen["body"]["messages"][0]["content"] == "hello"
    assert result.body["content"][0]["text"] == "native"


def test_openai_request_translated_to_anthropic_and_back(tmp_path, monkeypatch):
    """Reverse direction: OpenAI client -> Anthropic upstream."""
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "msg_2", "type": "message", "role": "assistant",
                "model": "claude-real",
                "content": [{"type": "text", "text": "hi from anthropic"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 2},
            },
        )

    # Use the Anthropic adapter with translate so the OpenAI entry reaches an Anthropic upstream.
    gw = _gateway(
        tmp_path, handler, translate=True, adapter="anthropic",
    )
    body = {
        "model": "claude-alias",
        "max_tokens": 32,
        "messages": [
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": "hello"},
        ],
    }

    async def go():
        return await gw.handle("openai", body, {"x-session-id": "s5"})

    result = asyncio.run(go())
    assert seen["path"] == "/v1/messages"
    assert seen["body"]["system"] == "be terse"
    assert result.body["object"] == "chat.completion"
    assert result.body["choices"][0]["message"]["content"] == "hi from anthropic"
    assert "translate:openai->anthropic" in result.decision_reason


def test_bad_upstream_reply_releases_reservation(tmp_path, monkeypatch):
    """Upstream200 with non-JSON body releases reservation and switches routes or returns 502, never leaving an open reservation."""
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json at all")

    gw = _gateway(tmp_path, handler)

    async def go():
        await gw.handle("anthropic", _anthropic_body(), {"x-session-id": "s8"})

    with pytest.raises(GatewayError) as exc:
        asyncio.run(go())
    assert exc.value.status == 502
    assert gw.ledger.stats()["open_reservations"] == 0


def test_missing_upstream_usage_is_logged_as_unknown(tmp_path, monkeypatch):
    """Missing translated usage must be None, not a measured zero."""
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    reply = dict(OPENAI_REPLY)
    reply.pop("usage")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=reply)

    gw = _gateway(tmp_path, handler)
    seen: dict = {}
    original = gw._log

    def spy(req, spec, model, status, eclass, latency, usage, amount, reason):
        seen["usage"] = usage
        return original(req, spec, model, status, eclass, latency, usage, amount, reason)

    gw._log = spy

    async def go():
        return await gw.handle("anthropic", _anthropic_body(), {"x-session-id": "s9"})

    asyncio.run(go())
    assert seen["usage"] is None


def test_native_session_header_binds_affinity(tmp_path, monkeypatch):
    """Native session headers such as x-conversation-id must become actual affinity keys."""
    import time

    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=OPENAI_REPLY)

    gw = _gateway(tmp_path, handler)

    async def go():
        return await gw.handle(
            "anthropic", _anthropic_body(), {"x-conversation-id": "conv-42"}
        )

    asyncio.run(go())
    # Scope affinity by entry alias, using the configured request alias. `claude-alias`.
    binding = gw.affinity.get(scope_key("conv-42", "claude-alias"), time.time())
    assert binding is not None and binding.provider_id == "ds"


def test_translated_upstream_429_is_returned_as_429(tmp_path, monkeypatch):
    """Translated failures share native classification;429 must return to the client unchanged."""
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"type": "rate_limit_error", "message": "slow down"}},
            headers={"retry-after": "3"},
        )

    gw = _gateway(tmp_path, handler)

    async def go():
        await gw.handle("anthropic", _anthropic_body(), {"x-session-id": "s7"})

    with pytest.raises(GatewayError) as exc:
        asyncio.run(go())
    assert exc.value.status == 429


def test_native_path_does_not_touch_codecs(tmp_path, monkeypatch):
    """Same-protocol passthrough preserves every byte and invokes no codec."""
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    import orchestra.engine as engine_mod

    def boom(*a, **kw):  # pragma: no cover
        raise AssertionError("Same-protocol path must not call codec_for")

    monkeypatch.setattr(engine_mod, "codec_for", boom)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "msg_3", "type": "message", "role": "assistant",
                "model": "ds-chat", "content": [{"type": "text", "text": "plain"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    gw = _gateway(
        tmp_path, handler, translate=False,
        protocols={"anthropic": "http://up.test/anthropic"},
    )

    async def go():
        return await gw.handle("anthropic", _anthropic_body(), {"x-session-id": "s6"})

    result = asyncio.run(go())
    assert result.body["content"][0]["text"] == "plain"


@pytest.mark.parametrize("adapter", ["openai_compatible", "anthropic"])
def test_sse_error_before_first_frame_falls_back(tmp_path, monkeypatch, adapter):
    from dataclasses import replace
    from orchestra.config import AliasSpec

    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    calls = []
    error = {"error": {"type": "rate_limit_error", "message": "slow down"}, "type": "error"}
    if adapter == "anthropic":
        success = b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"backup"}}\n\ndata: {"type":"message_stop"}\n\n'
    else:
        success = b'data: {"choices":[{"delta":{"content":"backup"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

    async def handler(request):
        calls.append(request.url.host)
        data = ("data: " + json.dumps(error) + "\n\n").encode() if request.url.host == "up.test" else success
        return httpx.Response(200, content=data)

    gw = _gateway(tmp_path, handler, adapter=adapter)
    spec = replace(gw.cfg.providers["ds"], id="backup", base_url="http://backup.test")
    gw.cfg.providers["backup"] = spec
    gw.cfg.aliases["claude-alias"] = AliasSpec("claude-alias", (("ds", "ds-chat"), ("backup", "ds-chat")))
    gw.quota.register(spec)
    gw.retry_backoff_s = 0

    async def go():
        result = await gw.handle("anthropic", _anthropic_body(True))
        wire = b"".join([chunk async for chunk in result.stream])
        assert result.provider_id == "backup"
        assert b"backup" in wire
        assert gw.ledger.stats()["open_reservations"] == 0
        assert any(r.error_class == "rate_limit" and r.status == 429 for r in gw.records)

    asyncio.run(go())
    assert calls == ["up.test", "backup.test"]


@pytest.mark.parametrize("adapter", ["openai_compatible", "anthropic"])
def test_midstream_sse_error_is_not_success_or_replayed(tmp_path, monkeypatch, adapter):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    successes = []
    calls = []

    class ErrorStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if adapter == "anthropic":
                yield b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}\n\n'
            else:
                yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            yield b'data: {"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}\n\n'

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, stream=ErrorStream())

    gw = _gateway(tmp_path, handler, adapter=adapter)
    monkeypatch.setattr(gw.router, "on_success", lambda *args: successes.append(args))

    async def go():
        result = await gw.handle("anthropic", _anthropic_body(True))
        with pytest.raises(RuntimeError, match="In-stream upstream error"):
            async for _ in result.stream:
                pass
        assert gw.records[-1].status == 429
        assert gw.records[-1].error_class == "rate_limit"
        assert gw.ledger.stats()["open_reservations"] == 0

    asyncio.run(go())
    assert successes == []
    assert len(calls) == 1


@pytest.mark.parametrize("reply", [{}, {"choices": []}, {"choices": [{}]}])
def test_empty_openai_envelopes_fail_closed(tmp_path, monkeypatch, reply):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    gw = _gateway(tmp_path, lambda request: httpx.Response(200, json=reply))
    gw.max_attempts = 1
    with pytest.raises(GatewayError) as exc:
        asyncio.run(gw.handle("anthropic", _anthropic_body()))
    assert exc.value.status == 502
    assert gw.ledger.stats()["open_reservations"] == 0


@pytest.mark.parametrize("wire", [b"", b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'])
def test_translated_stream_does_not_invent_a_successful_ending(tmp_path, monkeypatch, wire):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    gw = _gateway(tmp_path, lambda request: httpx.Response(200, content=wire))
    gw.max_attempts = 1
    output = bytearray()

    async def go():
        if not wire:
            with pytest.raises(GatewayError) as exc:
                await gw.handle("anthropic", _anthropic_body(True))
            assert exc.value.status == 502
        else:
            result = await gw.handle("anthropic", _anthropic_body(True))
            with pytest.raises(RuntimeError, match="end event"):
                async for chunk in result.stream:
                    output.extend(chunk)
        assert gw.records[-1].error_class == "server_error"
        assert gw.ledger.stats()["open_reservations"] == 0

    asyncio.run(go())
    assert b"message_stop" not in output


def test_openai_reasoning_history_is_not_unsigned_anthropic_thinking(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"})

    gw = _gateway(tmp_path, handler, adapter="anthropic")
    body = {"model": "claude-alias", "messages": [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "reasoning_content": "private reasoning", "content": "answer"},
        {"role": "user", "content": "next"},
    ]}
    asyncio.run(gw.handle("openai", body))
    assert all(b["type"] != "thinking" for m in seen["messages"] for b in m["content"])
    assert gw.records[-1].usage == {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
    assert gw.ledger.request_records()[0]["payload"]["usage_known"] is False


def test_translation_bad_field_types_return_400_not_500(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    gw = _gateway(tmp_path, lambda request: pytest.fail("bad input must not reach upstream"), adapter="anthropic")
    body = {"model": "claude-alias", "messages": [3]}
    with pytest.raises(GatewayError) as exc:
        asyncio.run(gw.handle("openai", body))
    assert exc.value.status == 400
    assert gw.ledger.stats()["open_reservations"] == 0


@pytest.mark.parametrize('protocol,choice', [('anthropic', {'type': 'any'}), ('openai', 'required'), ('responses', 'required')])
def test_no_upstream_for_required_tool_without_catalog(tmp_path, monkeypatch, protocol, choice):
    monkeypatch.setenv('TRANSLATE_KEY', 'sk-test')
    gw = _gateway(tmp_path, lambda request: pytest.fail('空工具集合不应调用上游'))
    body = _anthropic_body() if protocol != 'responses' else {'model': 'claude-alias', 'input': 'test', 'store': False}
    with pytest.raises(GatewayError) as error:
        asyncio.run(gw.handle(protocol, {**body, 'tools': [], 'tool_choice': choice}))
    assert error.value.status == 400 and error.value.code == 'invalid_request'
    assert not gw.records and gw.ledger.stats()['open_reservations'] == 0


@pytest.mark.parametrize('protocol', ['anthropic', 'openai'])
def test_server_tool_activity_must_not_trigger_thinking_only_replay(tmp_path, monkeypatch, protocol):
    monkeypatch.setenv('TRANSLATE_KEY', 'sk-test')
    calls = []
    payload = {'stop_reason': 'max_tokens', 'content': [
        {'type': 'thinking', 'thinking': '...'},
        {'type': 'server_tool_use', 'name': 'web_search', 'id': 'srvtoolu_1', 'input': {'query': 'fixture'}},
        {'type': 'web_search_tool_result', 'tool_use_id': 'srvtoolu_1', 'content': []}],
        'usage': {'input_tokens': 7, 'output_tokens': 3}}

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=payload)

    gw = _gateway(tmp_path, handler, adapter='anthropic')
    result = asyncio.run(gw.handle(protocol, _anthropic_body()))
    assert len(calls) == 1
    if protocol == 'anthropic':
        assert result.body == payload
    else:
        assert result.body['choices'][0]['finish_reason'] == 'length'
    assert gw.ledger.stats() == {'charges': 1, 'open_reservations': 0}


def test_thinking_only_retries_charge_each_real_upstream_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    attempts = []

    def handler(request):
        attempts.append(json.loads(request.content)["max_tokens"])
        if len(attempts) < 3:
            return httpx.Response(200, json={
                "choices": [{"message": {"reasoning_content": "thinking"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            })
        return httpx.Response(200, json=OPENAI_REPLY)

    gw = _gateway(tmp_path, handler)
    result = asyncio.run(gw.handle("anthropic", _anthropic_body()))
    assert result.body["content"][0]["text"] == "hi from openai"
    assert len(attempts) == 3
    assert gw.ledger.stats() == {"charges": 3, "open_reservations": 0}
    assert all(record.amount > 0 for record in gw.records)


def test_admission_counts_new_output_budget_and_tool_images():
    caps, estimate = Gateway.inspect({"max_completion_tokens": 200_001}, "openai")
    assert estimate == 200_001
    assert "long_context" in caps
    caps, _ = Gateway.inspect({"messages": [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "c", "content": [{"type": "image", "source": {"type": "url", "url": "https://x/image.png"}}]}
    ]}]}, "anthropic")
    assert "vision" in caps
