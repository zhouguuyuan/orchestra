"""Foundation contracts: IR/codecs/candidates/REST/sessions/middleware/stream translation.

These tests start no HTTP processes: feed JSON directly into pure foundation functions.
For cross-protocol end-to-end behavior, see `test_gateway_translation.py`.
"""
from __future__ import annotations

import json

import pytest

from orchestra.core import sessions
from orchestra.core.candidates import outbound_for
from orchestra.core.ir import (
    Collector,
    Event,
    Part,
    Usage as IRUsage,
    parse_args,
)
from orchestra.core.middleware import Chain, Context, MaxTokensFloor
from orchestra.core.protocols import codec_for
from orchestra.core.rest import rest_for
from orchestra.core.stream import SSESplitter, StreamTranslator
from orchestra.types import ModelSpec, ProviderSpec


def _provider(**kw) -> ProviderSpec:
    base = dict(
        id="p", adapter="openai_compatible", base_url="http://up", api_key_env="K",
        cache_domain="p", models={"m": ModelSpec(name="m")},
    )
    base.update(kw)
    return ProviderSpec(**base)


# --------------------------------------------------------------------- Candidates

def test_outbound_native_when_protocol_matches():
    out = outbound_for(_provider(adapter="anthropic"), "anthropic")
    assert out is not None and out.protocol == "anthropic" and not out.translates


def test_outbound_refuses_cross_protocol_by_default():
    """Translation defaults off: upgrading must not change existing routing outcomes."""
    assert outbound_for(_provider(adapter="openai_compatible"), "anthropic") is None


def test_outbound_translates_when_enabled():
    out = outbound_for(_provider(adapter="openai_compatible", translate=True), "anthropic")
    assert out is not None and out.protocol == "openai" and out.translates


def test_outbound_honors_declared_endpoint_even_for_native_protocol():
    """Explicit protocols matching the adapter’s own protocol must be applied, not ignored."""
    out = outbound_for(
        _provider(
            adapter="openai_compatible",
            protocols={"openai": "http://declared-openai"},
        ),
        "openai",
    )
    assert out is not None and out.base_url == "http://declared-openai"


def test_outbound_uses_native_endpoint_without_translation():
    out = outbound_for(
        _provider(protocols={"anthropic": "https://api.deepseek.com/anthropic"}),
        "anthropic",
    )
    assert out is not None
    assert out.protocol == "anthropic" and not out.translates
    assert out.base_url == "https://api.deepseek.com/anthropic"


# --------------------------------------------------------------------- Sessions

def test_session_explicit_header_wins():
    body = {"metadata": {"user_id": "u1"}, "messages": []}
    assert sessions.derive(body, "anthropic", {"x-session-id": "sid"}) == "sid"


def test_session_native_header_wins_over_fingerprint():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    assert sessions.derive(body, "openai", {"x-conversation-id": "conv"}) == "conv"


def test_session_anthropic_user_id_is_stable():
    a = sessions.derive({"metadata": {"user_id": "u1"}}, "anthropic", {})
    b = sessions.derive({"metadata": {"user_id": "u1"}}, "anthropic", {})
    assert a == b and a.startswith("uid-")


def test_session_fingerprint_is_stable_and_distinct():
    a = sessions.derive(
        {"messages": [{"role": "user", "content": "one"}]}, "openai", {}
    )
    b = sessions.derive(
        {"messages": [{"role": "user", "content": "one"}]}, "openai", {}
    )
    c = sessions.derive(
        {"messages": [{"role": "user", "content": "two"}]}, "openai", {}
    )
    assert a == b and a != c


# --------------------------------------------------------------------- Rest

def test_rest_reads_retry_after_header():
    r = rest_for(429, headers={"retry-after": "120"}, text="slow down", now=1000.0)
    assert r is not None and r.until == 1120.0 and r.kind == "rate_limit"


def test_rest_reads_reset_from_body_text():
    r = rest_for(429, body=None, text="Quota will reset after 1h0m0s.", now=0.0)
    assert r is not None and r.until == 3600.0


def test_rest_reads_http_date_retry_after():
    r = rest_for(
        429,
        headers={"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"},
        text="", now=0.0,
    )
    assert r is not None and r.until > 0


def test_rest_auth_scope_is_provider():
    r = rest_for(401, text="bad key", now=10.0)
    assert r is not None and r.scope == "provider" and r.until > 10.0


def test_rest_ignores_invalid_request():
    assert rest_for(400, text="messages: field required") is None


# --------------------------------------------------------------------- Middleware

def test_middleware_floor_and_isolation():
    class Boom:
        name = "boom"

        def on_request(self, ctx, req):
            raise RuntimeError("broken hook")

        def on_result(self, ctx, res):
            return None

        def on_event(self, ctx, ev):
            return ev

    chain = Chain([Boom(), MaxTokensFloor(floor=2048)])
    req = codec_for("anthropic").read(
        {"model": "m", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
    )
    out = chain.request(Context(), req)
    assert out.max_tokens == 2048  # Skip the faulty hook; later hooks still apply.


# --------------------------------------------------------------------- SSE framing

def test_sse_splitter_handles_split_frames_and_crlf():
    s = SSESplitter()
    assert s.feed(b'data: {"a":1}\n') == []
    assert s.feed(b"\n") == ['{"a":1}']
    assert s.feed(b"event: x\r\ndata: [DONE]\r\n\r\n") == ["[DONE]"]
    assert s.feed(b"data: tail") == []
    assert s.flush() == ["tail"]


def test_sse_splitter_joins_multiline_data():
    s = SSESplitter()
    assert s.feed(b"data: a\ndata: b\n\n") == ["a\nb"]


# --------------------------------------------------------------------- Cross-protocol streaming

OPENAI_CHUNKS = [
    {"id": "c1", "object": "chat.completion.chunk", "model": "m",
     "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
    {"id": "c1", "object": "chat.completion.chunk", "model": "m",
     "choices": [{"index": 0, "delta": {"content": "Hello "}, "finish_reason": None}]},
    {"id": "c1", "object": "chat.completion.chunk", "model": "m",
     "choices": [{"index": 0, "delta": {"content": "world"}, "finish_reason": None}]},
    {"id": "c1", "object": "chat.completion.chunk", "model": "m",
     "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    {"id": "c1", "object": "chat.completion.chunk", "model": "m",
     "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3,
                              "total_tokens": 13}},
]


def test_stream_translator_openai_to_anthropic():
    tr = StreamTranslator.build(
        codec_for("openai"), codec_for("anthropic"), "m"
    )
    raw = b"".join(
        f"data: {json.dumps(c)}\n\n".encode() for c in OPENAI_CHUNKS
    ) + b"data: [DONE]\n\n"

    frames = []
    # Deliberately split into seven-byte chunks to exercise cross-frame buffering.
    for i in range(0, len(raw), 7):
        frames.extend(tr.feed(raw[i:i + 7]))
    frames.extend(tr.finish())

    # Decode rendered Anthropic frames back to IR to check semantic preservation.
    collector = Collector()
    dec = codec_for("anthropic")
    for frame in frames:
        for data in SSESplitter().feed(frame):
            for ev in dec.decode_sse(data):
                collector.add(ev)
    result = collector.finish()
    assert result.text() == "Hello world"
    assert tr.usage.input == 10 and tr.usage.output == 3


def test_stream_translator_tool_call():
    chunks = [
        {"id": "c1", "object": "chat.completion.chunk", "model": "m",
         "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "m",
         "choices": [{"index": 0, "delta": {"tool_calls": [
             {"index": 0, "id": "call_1", "type": "function",
              "function": {"name": "lookup", "arguments": ""}}]},
             "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "m",
         "choices": [{"index": 0, "delta": {"tool_calls": [
             {"index": 0, "function": {"arguments": '{"q": "x"}'}}]},
             "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "m",
         "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    raw = b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks)
    tr = StreamTranslator.build(codec_for("openai"), codec_for("anthropic"), "m")
    frames = tr.feed(raw) + tr.finish()
    dec = codec_for("anthropic")
    col = Collector()
    for frame in frames:
        for data in SSESplitter().feed(frame):
            for ev in dec.decode_sse(data):
                col.add(ev)
    res = col.finish()
    calls = res.tool_calls()
    assert len(calls) == 1
    assert calls[0].id == "call_1" and calls[0].name == "lookup"
    assert calls[0].args == {"q": "x"}


# --------------------------------------------------------------------- Request translation

def test_anthropic_request_to_openai_body_keeps_tools_and_results():
    body = {
        "model": "m",
        "max_tokens": 64,
        "system": "be terse",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "calling"},
                {"type": "tool_use", "id": "t1", "name": "lookup",
                 "input": {"q": "x"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "42"},
            ]},
        ],
        "tools": [{"name": "lookup", "description": "d",
                   "input_schema": {"type": "object", "properties": {}}}],
    }
    ireq = codec_for("anthropic").read(body)
    out = codec_for("openai").build(ireq, "real-model")

    assert out["model"] == "real-model"
    assert out["messages"][0]["role"] == "system"
    assert out["tools"][0]["function"]["name"] == "lookup"
    assistant = out["messages"][2]
    assert assistant["tool_calls"][0]["id"] == "t1"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"q": "x"}
    tool_msg = out["messages"][3]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "t1"


def test_openai_response_to_anthropic_body():
    payload = {
        "id": "chatcmpl-1", "model": "m",
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": "hello"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }
    res = codec_for("openai").read_response(payload)
    out = codec_for("anthropic").render(res, "alias-model")
    assert out["type"] == "message"
    assert out["content"][0]["text"] == "hello"
    assert out["stop_reason"] == "end_turn"
    assert out["usage"]["input_tokens"] == 5
    assert out["usage"]["output_tokens"] == 2


def test_openai_two_tool_results_merge_into_one_anthropic_turn():
    """Anthropic user/assistant alternation requires parallel tool results merged into one user message."""
    body = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "t1", "type": "function",
                 "function": {"name": "a", "arguments": "{}"}},
                {"id": "t2", "type": "function",
                 "function": {"name": "b", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "t1", "content": "one"},
            {"role": "tool", "tool_call_id": "t2", "content": "two"},
        ],
    }
    ireq = codec_for("openai").read(body)
    out = codec_for("anthropic").build(ireq, "m")
    users = [m for m in out["messages"] if m["role"] == "user"]
    # First message is the original user "go"; both tool results merge into the second user message
    assert len(users) == 2
    assert [b["tool_use_id"] for b in users[-1]["content"]] == ["t1", "t2"]


def test_stream_translator_parallel_tool_calls_keep_their_arguments():
    """Parallel tool arguments follow their index, never merge into one block: P1 regression."""
    chunks = [
        {"id": "c1", "object": "chat.completion.chunk", "model": "m",
         "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "m",
         "choices": [{"index": 0, "delta": {"tool_calls": [
             {"index": 0, "id": "a", "type": "function",
              "function": {"name": "fa", "arguments": ""}},
             {"index": 1, "id": "b", "type": "function",
              "function": {"name": "fb", "arguments": ""}},
         ]}, "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "m",
         "choices": [{"index": 0, "delta": {"tool_calls": [
             {"index": 0, "function": {"arguments": '{"x":'}},
             {"index": 1, "function": {"arguments": '{"y":'}},
         ]}, "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "m",
         "choices": [{"index": 0, "delta": {"tool_calls": [
             {"index": 0, "function": {"arguments": "1}"}},
             {"index": 1, "function": {"arguments": "2}"}},
         ]}, "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "model": "m",
         "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    raw = b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks)
    tr = StreamTranslator.build(codec_for("openai"), codec_for("anthropic"), "m")
    frames = tr.feed(raw) + tr.finish()
    dec = codec_for("anthropic")
    col = Collector()
    for frame in frames:
        for data in SSESplitter().feed(frame):
            for ev in dec.decode_sse(data):
                col.add(ev)
    calls = col.finish().tool_calls()
    assert [(c.id, c.name, c.args) for c in calls] == [
        ("a", "fa", {"x": 1}),
        ("b", "fb", {"y": 2}),
    ]


def test_openai_renderer_keeps_start_usage():
    """Anthropic upstream to OpenAI client must not lose prompt/cache counts: P2 regression."""
    from orchestra.core.protocols.openai import OpenAIStreamRenderer

    r = OpenAIStreamRenderer("m")
    r.feed(Event("start", id="x", usage=IRUsage(input=40, cache_read=60)))
    assert r.feed(Event("text", text="hi"))
    r.feed(Event("stop", stop="end_turn"))
    tail = SSESplitter()
    frames = b"".join(r.finish())
    usage_obj = None
    for payload in SSESplitter().feed(frames):
        if payload == "[DONE]":
            continue
        obj = json.loads(payload)
        if obj.get("usage"):
            usage_obj = obj["usage"]
    assert usage_obj == {
        "prompt_tokens": 100,
        "completion_tokens": 0,
        "total_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 60},
    }


def test_middleware_identity_hook_does_not_drop_events():
    """Request-only hooks must pass events through unchanged: P3 regression."""
    chain = Chain([MaxTokensFloor(floor=2048)])
    ev = Event("text", text="hi")
    assert chain.event(Context(), ev) is ev


def test_anthropic_build_keeps_tool_result_image_for_chat():
    """Never silently drop images inside tool_result: P5 regression."""
    body = {
        "model": "m",
        "max_tokens": 10,
        "messages": [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "shot", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [
                    {"type": "text", "text": "done"},
                    {"type": "image", "source": {"type": "base64",
                                                 "media_type": "image/png",
                                                 "data": "AAAA"}},
                ]}]},
        ],
    }
    ireq = codec_for("anthropic").read(body)
    out = codec_for("openai").build(ireq, "m")
    roles = [m["role"] for m in out["messages"]]
    assert roles == ["assistant", "tool", "user"]
    assert out["messages"][2]["content"][1]["type"] == "image_url"


def test_sse_splitter_mixed_line_endings_do_not_merge_frames():
    s = SSESplitter()
    assert s.feed(b'data: {"a":1}\r\n\r\ndata: {"b":2}\n\n') == ['{"a":1}', '{"b":2}']


def test_bare_stop_does_not_override_tool_use():
    from orchestra.core.protocols.anthropic import AnthropicStreamRenderer

    r = AnthropicStreamRenderer("alias")
    r.feed(Event("tool_start", id="t", name="f"))
    r.feed(Event("stop", stop="tool_use", text="tool_use"))
    r.feed(Event("stop"))  # Bare message_stop must not overwrite an existing stop_reason.
    frames = b"".join(r.finish())
    assert b'"tool_use"' in frames


def test_anthropic_stream_model_is_public_alias():
    from orchestra.core.protocols.anthropic import AnthropicStreamRenderer

    r = AnthropicStreamRenderer("public-alias")
    frames = b"".join(r.feed(Event("start", id="x", model="deepseek-reasoner")))
    assert b'"public-alias"' in frames
    assert b"deepseek-reasoner" not in frames


def test_parse_args_accepts_object():
    assert parse_args({"a": 1}) == {"a": 1}
    assert parse_args(None) == {}
    assert parse_args("[1]") == [1]


def test_fidelity_does_not_report_stop_sequences():
    from orchestra.core.fidelity import losses

    req = codec_for("openai").read(
        {"model": "m", "stop": ["END"], "messages": [{"role": "user", "content": "x"}]}
    )
    assert "stop_sequences" not in losses(req, "anthropic")


def test_ir_usage_maps_to_ledger_usage():
    from orchestra.core.usage import to_ledger

    u = to_ledger(IRUsage(input=1, output=2, cache_read=3, cache_write=4))
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens,
            u.cache_write_tokens) == (1, 2, 3, 4)


# --------------------------------------------------------------------- Fidelity

def test_fidelity_reports_thinking_and_cache_losses():
    from orchestra.core.fidelity import losses

    body = {
        "model": "m",
        "max_tokens": 64,
        "thinking": {"type": "enabled", "budget_tokens": 1024},
        "system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": "hi"}],
    }
    req = codec_for("anthropic").read(body)
    got = losses(req, "openai")
    assert "thinking_budget" in got and "cache_control" in got


def test_fidelity_is_empty_for_native_translation():
    from orchestra.core.fidelity import losses

    req = codec_for("anthropic").read(
        {"model": "m", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
    )
    assert losses(req, "openai") == []


def test_fidelity_does_not_scan_text_or_copy_image_data(monkeypatch):
    from orchestra.core.fidelity import losses
    from orchestra.core.ir import Request

    def no_serialization(*args, **kwargs):
        raise AssertionError("fidelity must not serialize the request")

    monkeypatch.setattr(json, "dumps", no_serialization)
    req = Request(raw={"messages": [{"content": "cache_control is just text"}],
                       "image": {"type": "image", "data": "A" * 100_000}})
    assert losses(req, "openai") == []
    req.raw["image"]["cache_control"] = {"type": "ephemeral"}
    assert losses(req, "openai") == ["cache_control"]


@pytest.mark.parametrize("value", ["inf", "+inf", "nan", "1e309"])
def test_nonfinite_retry_after_is_not_a_permanent_ban(value):
    rest = rest_for(429, headers={"retry-after": value}, now=1000)
    assert rest.reset_at is None
    assert rest.until == 1060


def test_stream_translator_keeps_only_accounting_state():
    tr = StreamTranslator.build(codec_for("openai"), codec_for("anthropic"), "m")
    for _ in range(100):
        tr.feed(b'data: {"choices":[{"delta":{"content":"some text"}}]}\n\n')
    assert tr.collector.parts == []
    assert tr.collector._tool_bufs == {}


def test_late_openai_usage_reaches_anthropic_client():
    tr = StreamTranslator.build(codec_for("openai"), codec_for("anthropic"), "m")
    wire = tr.feed(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
    wire += tr.feed(b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":4}}}\n\n')
    wire += tr.finish()
    collector = Collector()
    splitter = SSESplitter()
    for data in splitter.feed(b"".join(wire)):
        for ev in codec_for("anthropic").decode_sse(data):
            collector.add(ev)
    assert collector.usage.input == 6
    assert collector.usage.cache_read == 4
    assert collector.usage.output == 2
