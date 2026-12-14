"""Anthropic Messages codec unit tests: JSON input/output only, without network."""
from __future__ import annotations

import json

from orchestra.core.ir import (
    Collector,
    Event,
    Message,
    Part,
    Request,
    Result,
    ThinkingSpec,
    Tool,
    Usage,
)
from orchestra.core.protocols.anthropic import AnthropicCodec, AnthropicStreamRenderer


def frames(raw_frames) -> list[tuple[str | None, dict | None]]:
    """Split render_stream SSE bytes into (event name, data object)."""
    out: list[tuple[str | None, dict | None]] = []
    for raw in raw_frames:
        lines = raw.decode("utf-8").strip().split("\n")
        event = next(
            (line[len("event: "):] for line in lines if line.startswith("event: ")),
            None,
        )
        data = next(
            (line[len("data: "):] for line in lines if line.startswith("data: ")),
            None,
        )
        out.append((event, json.loads(data) if data else None))
    return out


# ---------------------------------------------------------------- read


def test_read_system_string_and_max_tokens():
    codec = AnthropicCodec()
    req = codec.read(
        {
            "system": "be nice",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128,
        }
    )
    assert [(p.kind, p.text) for p in req.system] == [("text", "be nice")]
    assert req.messages[0].role == "user"
    assert req.messages[0].parts[0].text == "hi"
    assert req.max_tokens == 128
    assert req.raw["max_tokens"] == 128


def test_read_system_text_blocks():
    codec = AnthropicCodec()
    req = codec.read(
        {
            "system": [
                {"type": "text", "text": "a"},
                {"type": "text", "text": "b", "cache_control": {"type": "ephemeral"}},
            ],
            "messages": [],
        }
    )
    assert [p.text for p in req.system] == ["a", "b"]


def test_read_text_and_image_blocks():
    codec = AnthropicCodec()
    req = codec.read(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "look"},
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": "AAAA",
                            },
                        },
                        {
                            "type": "image",
                            "source": {"type": "url", "url": "https://x/y.png"},
                        },
                    ],
                }
            ]
        }
    )
    parts = req.messages[0].parts
    assert [p.kind for p in parts] == ["text", "image", "image"]
    assert parts[0].text == "look"
    assert (parts[1].media_type, parts[1].data) == ("image/png", "AAAA")
    assert parts[2].url == "https://x/y.png"


def test_read_tool_use_and_tool_result_roundtrip():
    codec = AnthropicCodec()
    req = codec.read(
        {
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "let me check"},
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "get_weather",
                            "input": {"city": "SH"},
                        },
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_1",
                            "content": "sunny",
                            "is_error": False,
                        },
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_2",
                            "content": [
                                {"type": "text", "text": "see"},
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/jpeg",
                                        "data": "BBBB",
                                    },
                                },
                            ],
                        },
                    ],
                },
            ]
        }
    )

    call = req.messages[0].parts[1]
    assert (call.kind, call.id, call.name, call.args) == (
        "tool_call",
        "tu_1",
        "get_weather",
        {"city": "SH"},
    )

    result = req.messages[1].parts[0]
    assert (result.kind, result.call_id, result.text) == ("tool_result", "tu_1", "sunny")

    rich = req.messages[1].parts[1]
    assert rich.text == "see"
    assert (rich.media_type, rich.data) == ("image/jpeg", "BBBB")

    out = codec.build(req, "claude-x")
    assert out["messages"][0]["content"][1] == {
        "type": "tool_use",
        "id": "tu_1",
        "name": "get_weather",
        "input": {"city": "SH"},
    }
    assert out["messages"][1]["role"] == "user"
    assert out["messages"][1]["content"][0]["content"] == [
        {"type": "text", "text": "sunny"}
    ]
    assert out["messages"][1]["content"][1]["content"][1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": "BBBB"},
    }


def test_read_thinking_signature_and_redacted():
    codec = AnthropicCodec()
    req = codec.read(
        {
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "hmm", "signature": "sig-1"},
                        {"type": "redacted_thinking", "data": "opaque-1"},
                    ],
                }
            ]
        }
    )
    parts = req.messages[0].parts
    assert parts[0].kind == "thinking"
    assert (parts[0].text, parts[0].signature) == ("hmm", "sig-1")
    assert parts[1].data == "opaque-1"

    blocks = codec.build(req, "m")["messages"][0]["content"]
    assert blocks[0] == {"type": "thinking", "thinking": "hmm", "signature": "sig-1"}
    assert blocks[1] == {"type": "redacted_thinking", "data": "opaque-1"}


def test_read_tool_choice_inverse_mapping():
    codec = AnthropicCodec()
    assert codec.read({"messages": [], "tool_choice": {"type": "auto"}}).tool_choice == {
        "type": "auto"
    }
    assert codec.read({"messages": [], "tool_choice": {"type": "none"}}).tool_choice == {
        "type": "none"
    }
    assert codec.read({"messages": [], "tool_choice": {"type": "any"}}).tool_choice == {
        "type": "required"
    }
    assert codec.read(
        {"messages": [], "tool_choice": {"type": "tool", "name": "t"}}
    ).tool_choice == {"name": "t"}


def test_read_thinking_spec():
    codec = AnthropicCodec()
    req = codec.read(
        {
            "messages": [],
            "thinking": {"type": "enabled", "budget_tokens": 2048},
        }
    )
    assert req.thinking == ThinkingSpec(budget_tokens=2048)


# ---------------------------------------------------------------- build


def test_build_tools_tool_choice_and_max_tokens_default():
    codec = AnthropicCodec()
    req = Request(
        messages=[Message("user", [Part("text", text="hi")])],
        tools=[Tool("t", "description", {"type": "object", "properties": {}})],
    )

    out = codec.build(req, "m")
    assert out["max_tokens"] == 4096
    assert out["tools"] == [
        {
            "name": "t",
            "description": "description",
            "input_schema": {"type": "object", "properties": {}},
        }
    ]
    assert "tool_choice" not in out

    cases = [
        ({}, None),
        ({"type": "auto"}, {"type": "auto"}),
        ({"type": "none"}, {"type": "none"}),
        ({"name": "t"}, {"type": "tool", "name": "t"}),
        ({"type": "required"}, {"type": "any"}),
    ]
    for ir_choice, expected in cases:
        req.tool_choice = ir_choice
        built = codec.build(req, "m")
        if expected is None:
            assert "tool_choice" not in built
        else:
            assert built["tool_choice"] == expected


def test_build_sampling_thinking_and_metadata():
    codec = AnthropicCodec()
    req = Request(
        messages=[Message("user", [Part("text", text="hi")])],
        max_tokens=100,
        temperature=0.2,
        top_p=0.9,
        top_k=5,
        stop=["END"],
        stream=True,
        thinking=ThinkingSpec(budget_tokens=2048),
        metadata={"user_id": "u1"},
    )
    out = codec.build(req, "m")
    assert out["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert out["stream"] is True
    assert out["stop_sequences"] == ["END"]
    assert (out["temperature"], out["top_p"], out["top_k"]) == (0.2, 0.9, 5)
    assert out["metadata"] == {"user_id": "u1"}


def test_build_skips_empty_text_and_forces_tool_result_into_user():
    codec = AnthropicCodec()

    req = Request(
        messages=[
            Message("user", [Part("text", text=""), Part("text", text="ok")]),
            Message("assistant", [Part("tool_result", call_id="tu_1", text="r")]),
            Message("user", [Part("tool_result", call_id="tu_2")]),
        ]
    )
    out = codec.build(req, "m")
    # Consecutive same-role messages merge; assistant tool_result is coerced to user.
    # Anthropic treats consecutive users as one turn; separate messages only add another upstream merge.
    assert len(out["messages"]) == 1
    content = out["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "ok"}
    assert content[1] == {
        "type": "tool_result",
        "tool_use_id": "tu_1",
        "content": [{"type": "text", "text": "r"}],
        "is_error": False,
    }
    # Empty tool_result content must render as ""
    assert content[2]["content"] == ""


# ---------------------------------------------------------------- read_response


def test_read_response_text_tool_use_and_usage():
    codec = AnthropicCodec()
    result = codec.read_response(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-x",
            "content": [
                {"type": "thinking", "thinking": "plan", "signature": "sig"},
                {"type": "text", "text": "hello"},
                {"type": "tool_use", "id": "tu_9", "name": "f", "input": {"a": 1}},
            ],
            "stop_reason": "tool_use",
            "usage": {
                "input_tokens": 11,
                "output_tokens": 7,
                "cache_read_input_tokens": 3,
                "cache_creation_input_tokens": 2,
            },
        }
    )
    assert (result.id, result.model) == ("msg_1", "claude-x")
    assert (result.stop, result.stop_raw) == ("tool_use", "tool_use")
    assert (
        result.usage.input,
        result.usage.output,
        result.usage.cache_read,
        result.usage.cache_write,
    ) == (11, 7, 3, 2)
    assert [p.kind for p in result.parts] == ["thinking", "text", "tool_call"]
    assert result.parts[0].signature == "sig"
    assert result.parts[2].args == {"a": 1}


def test_read_response_redacted_thinking_keeps_ciphertext():
    codec = AnthropicCodec()
    result = codec.read_response(
        {
            "id": "msg_2",
            "content": [
                {"type": "redacted_thinking", "data": "opaque"},
                {"type": "text", "text": "done"},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }
    )
    assert result.parts[0].kind == "thinking"
    assert result.parts[0].data == "opaque"
    assert result.parts[1].text == "done"


# ---------------------------------------------------------------- decode_sse


def test_decode_sse_message_start_uses_input_usage_only():
    codec = AnthropicCodec()
    events = codec.decode_sse(
        json.dumps(
            {
                "type": "message_start",
                "message": {
                    "id": "msg_2",
                    "model": "m",
                    "usage": {
                        "input_tokens": 5,
                        "output_tokens": 1,
                        "cache_read_input_tokens": 2,
                    },
                },
            }
        )
    )
    assert len(events) == 1
    assert events[0].kind == "start"
    assert (events[0].id, events[0].model) == ("msg_2", "m")
    assert (events[0].usage.input, events[0].usage.output) == (5, 0)
    assert events[0].usage.cache_read == 2


def test_decode_sse_deltas():
    codec = AnthropicCodec()

    def one(payload):
        events = codec.decode_sse(json.dumps(payload))
        assert len(events) == 1
        return events[0]

    text = one(
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "he"},
        }
    )
    assert (text.kind, text.text) == ("text", "he")

    thinking = one(
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "pondering"},
        }
    )
    assert (thinking.kind, thinking.text) == ("thinking", "pondering")

    signature = one(
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig"},
        }
    )
    assert (signature.kind, signature.text) == ("signature", "sig")

    args = one(
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"a"'},
        }
    )
    assert (args.kind, args.text) == ("tool_args", '{"a"')


def test_decode_sse_block_starts():
    codec = AnthropicCodec()

    text = codec.decode_sse(
        json.dumps(
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
        )
    )
    assert [(e.kind, e.text) for e in text] == [("text", "")]

    thinking = codec.decode_sse(
        json.dumps(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            }
        )
    )
    assert [e.kind for e in thinking] == ["thinking_start"]

    tool = codec.decode_sse(
        json.dumps(
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "tu_1",
                    "name": "f",
                    "input": {},
                },
            }
        )
    )
    assert len(tool) == 1
    assert (tool[0].kind, tool[0].id, tool[0].name) == ("tool_start", "tu_1", "f")


def test_decode_sse_message_delta_stop_and_usage():
    codec = AnthropicCodec()
    events = codec.decode_sse(
        json.dumps(
            {
                "type": "message_delta",
                "delta": {"stop_reason": "max_tokens", "stop_sequence": None},
                "usage": {"output_tokens": 42},
            }
        )
    )
    assert [e.kind for e in events] == ["stop", "usage"]
    assert (events[0].stop, events[0].text) == ("max_tokens", "max_tokens")
    assert events[1].usage.output == 42


def test_decode_sse_error_ping_done_and_unknown():
    codec = AnthropicCodec()
    error = codec.decode_sse(
        json.dumps(
            {
                "type": "error",
                "error": {"type": "overloaded_error", "message": "busy"},
            }
        )
    )
    assert len(error) == 1
    assert (error[0].kind, error[0].code, error[0].text) == (
        "error",
        "overloaded_error",
        "busy",
    )

    assert codec.decode_sse(json.dumps({"type": "ping"}))[0].kind == "alive"
    assert codec.decode_sse(json.dumps({"type": "message_stop"}))[0].kind == "stop"
    assert codec.decode_sse("[DONE]") == []
    assert codec.decode_sse(json.dumps({"type": "something_else"})) == []
    assert codec.decode_sse("not-json") == []


# ---------------------------------------------------------------- render


def test_render_stop_mapping_and_stop_raw_preference():
    codec = AnthropicCodec()
    cases = [
        ("end_turn", "end_turn"),
        ("max_tokens", "max_tokens"),
        ("tool_use", "tool_use"),
        ("stop_sequence", "stop_sequence"),
        ("refusal", "refusal"),
        ("error", "end_turn"),
    ]
    for ir_stop, expected in cases:
        rendered = codec.render(
            Result(parts=[Part("text", text="x")], stop=ir_stop), "m"
        )
        assert rendered["stop_reason"] == expected

    # Prefer a valid upstream stop_reason.
    assert (
        codec.render(
            Result(parts=[], stop="end_turn", stop_raw="pause_turn"), "m"
        )["stop_reason"]
        == "pause_turn"
    )
    # Do not leak non-Anthropic vendor terms to clients.
    assert (
        codec.render(
            Result(parts=[], stop="end_turn", stop_raw="weird_vendor"), "m"
        )["stop_reason"]
        == "end_turn"
    )


def test_render_tool_use_and_usage():
    codec = AnthropicCodec()
    rendered = codec.render(
        Result(
            parts=[
                Part("text", text=""),  # Do not emit empty text.
                Part("tool_call", id="tu_1", name="f", args={"a": 1}),
            ],
            stop="tool_use",
            usage=Usage(input=10, output=5, cache_read=2, cache_write=1),
            id="msg_9",
        ),
        "claude-x",
    )
    assert (rendered["id"], rendered["type"], rendered["role"]) == (
        "msg_9",
        "message",
        "assistant",
    )
    assert rendered["model"] == "claude-x"
    assert rendered["content"] == [
        {"type": "tool_use", "id": "tu_1", "name": "f", "input": {"a": 1}}
    ]
    assert rendered["stop_reason"] == "tool_use"
    assert rendered["stop_sequence"] is None
    assert rendered["usage"] == {
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_read_input_tokens": 2,
        "cache_creation_input_tokens": 1,
    }


def test_render_generates_id_when_missing():
    codec = AnthropicCodec()
    rendered = codec.render(Result(parts=[]), "m")
    assert rendered["id"].startswith("msg_")
    assert rendered["content"] == []


# ---------------------------------------------------------------- render_stream


def test_render_stream_text_order_and_usage():
    codec = AnthropicCodec()
    out = frames(
        codec.render_stream(
            [
                Event("start", id="msg_a", model="claude-x", usage=Usage(input=7, cache_read=1)),
                Event("text", text="Hel"),
                Event("text", text="lo"),
                Event("usage", usage=Usage(output=2)),
                Event("stop", stop="end_turn", text="end_turn"),
            ],
            "claude-x",
        )
    )
    assert [name for name, _ in out] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    assert out[0][1]["message"]["id"] == "msg_a"
    assert out[0][1]["message"]["model"] == "claude-x"
    assert out[0][1]["message"]["usage"]["input_tokens"] == 7
    assert out[1][1]["content_block"] == {"type": "text", "text": ""}
    assert [o[1]["delta"] for o in out[2:4]] == [
        {"type": "text_delta", "text": "Hel"},
        {"type": "text_delta", "text": "lo"},
    ]
    assert out[4][1] == {"type": "content_block_stop", "index": 0}
    assert out[5][1]["delta"] == {"stop_reason": "end_turn", "stop_sequence": None}
    assert out[5][1]["usage"] == {"output_tokens": 2}


def test_render_stream_tool_call_input_json_delta():
    codec = AnthropicCodec()
    out = frames(
        codec.render_stream(
            [
                Event("start", id="msg_b", model="m"),
                Event("tool_start", id="tu_1", name="get_weather"),
                Event("tool_args", text='{"city"'),
                Event("tool_args", text=':"SH"}'),
                Event("stop", stop="tool_use", text="tool_use"),
            ],
            "m",
        )
    )
    assert [name for name, _ in out] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    assert out[1][1]["content_block"] == {
        "type": "tool_use",
        "id": "tu_1",
        "name": "get_weather",
        "input": {},
    }
    assert [o[1]["delta"] for o in out[2:4]] == [
        {"type": "input_json_delta", "partial_json": '{"city"'},
        {"type": "input_json_delta", "partial_json": ':"SH"}'},
    ]
    assert out[5][1]["delta"]["stop_reason"] == "tool_use"


def test_render_stream_thinking_signature_and_empty_blocks():
    codec = AnthropicCodec()
    out = frames(
        codec.render_stream(
            [
                Event("start", model="m"),
                Event("thinking_start"),
                Event("thinking", text="think"),
                Event("signature", text="sig"),
                Event("text", text="answer"),
            ],
            "m",
        )
    )
    names = [name for name, _ in out]
    assert names[:7] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_delta",
        "content_block_stop",
        "content_block_start",
        "content_block_delta",
    ]
    assert out[1][1]["content_block"] == {
        "type": "thinking",
        "thinking": "",
        "signature": "",
    }
    assert out[2][1]["delta"] == {"type": "thinking_delta", "thinking": "think"}
    assert out[3][1]["delta"] == {"type": "signature_delta", "signature": "sig"}
    # A thinking_start-only block without content must not be emitted.
    empty = frames(
        codec.render_stream([Event("thinking_start"), Event("text", text="x")], "m")
    )
    assert [n for n, _ in empty[:3]] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
    ]
    assert empty[1][1]["content_block"]["type"] == "text"


def test_render_stream_ping_and_error():
    codec = AnthropicCodec()
    ping = frames(codec.render_stream([Event("alive")], "m"))
    assert ping[0] == ("ping", {"type": "ping"})
    # A heartbeat-only stream still ends as a complete empty message, avoiding an indefinitely open client stream.
    assert [name for name, _ in ping[1:]] == [
        "message_start",
        "message_delta",
        "message_stop",
    ]

    err = frames(
        codec.render_stream(
            [
                Event("start", model="m"),
                Event("text", text="partial"),
                Event("error", status=529, code="overloaded_error", text="busy"),
                Event("text", text="ignored after error"),
            ],
            "m",
        )
    )
    names = [name for name, _ in err]
    assert names == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "error",
    ]
    assert err[-1][1] == {
        "type": "error",
        "error": {"type": "overloaded_error", "message": "busy"},
    }


def test_stream_renderer_feeds_incrementally():
    """Engine streams incrementally: content frames return before finish."""
    renderer = AnthropicStreamRenderer("claude-x")

    first = frames(
        renderer.feed(Event("start", id="msg_s", model="claude-x", usage=Usage(input=3)))
    )
    assert [name for name, _ in first] == ["message_start"]
    assert first[0][1]["message"]["id"] == "msg_s"
    assert first[0][1]["message"]["usage"]["input_tokens"] == 3

    second = frames(renderer.feed(Event("text", text="hi")))
    assert [name for name, _ in second] == [
        "content_block_start",
        "content_block_delta",
    ]
    assert second[-1][1]["delta"] == {"type": "text_delta", "text": "hi"}

    third = frames(renderer.feed(Event("text", text="!")))
    assert [name for name, _ in third] == ["content_block_delta"]

    # No closing frames have appeared yet.
    emitted = first + second + third
    assert all(
        name not in ("content_block_stop", "message_delta", "message_stop")
        for name, _ in emitted
    )

    tail = frames(renderer.finish())
    assert [name for name, _ in tail] == [
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    # Finish is idempotent: repeated calls emit no frames.
    assert renderer.finish() == []


def test_render_stream_roundtrip_reconstructs_result():
    codec = AnthropicCodec()
    events = [
        Event("start", id="msg_r", model="claude-x", usage=Usage(input=9, cache_read=4)),
        Event("thinking_start"),
        Event("thinking", text="let me think"),
        Event("signature", text="sig-abc"),
        Event("text", text="answer"),
        Event("tool_start", id="tu_2", name="lookup"),
        Event("tool_args", text='{"q":'),
        Event("tool_args", text='"x"}'),
        Event("stop", stop="tool_use", text="tool_use"),
        Event("usage", usage=Usage(input=9, output=12, cache_read=4)),
    ]

    collector = Collector()
    for _, obj in frames(codec.render_stream(events, "claude-x")):
        if obj is None:
            continue
        for event in codec.decode_sse(json.dumps(obj)):
            collector.add(event)
    result = collector.finish()

    assert (result.id, result.model) == ("msg_r", "claude-x")
    assert (result.stop, result.stop_raw) == ("tool_use", "tool_use")
    assert (
        result.usage.input,
        result.usage.output,
        result.usage.cache_read,
    ) == (9, 12, 4)
    assert [p.kind for p in result.parts] == ["thinking", "text", "tool_call"]
    assert result.parts[0].text == "let me think"
    assert result.parts[0].signature == "sig-abc"
    assert result.parts[1].text == "answer"
    assert result.parts[2].id == "tu_2"
    assert result.parts[2].name == "lookup"
    assert result.parts[2].args == {"q": "x"}


def test_missing_usage_is_not_a_measured_zero():
    codec = AnthropicCodec()
    result = codec.read_response({"content": [{"type": "text", "text": "hi"}]})
    assert result.saw_usage is False
    collector = Collector()
    for ev in codec.decode_sse(json.dumps({"type": "message_start", "message": {"id": "m"}})):
        collector.add(ev)
    assert collector.saw_usage is False
    assert codec.read_response({"content": [], "usage": {"input_tokens": 0}}).saw_usage is True
